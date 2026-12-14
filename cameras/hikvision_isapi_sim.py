"""
Hikvision Camera / NVR (ISAPI) — Simulator

Simulates a Hikvision IP camera (default) or an NVR (config ``mode: nvr``)
over ISAPI on HTTP: device information, recorder channels and their status,
PTZ (continuous, presets, home), the IR cut filter, motion / line / field
detection, privacy mask, alarm outputs, hard disks, reboot, and the
alertStream event feed.

Authentication is HTTP Digest, as on the real unit. With no ``password`` in
the simulator's config any login is accepted (the Digest exchange still
runs); with one, a wrong password is refused. The ``wrong_password`` error
mode refuses every login mid-session.

The event feed is multipart/mixed: a videoloss/inactive heartbeat every 10 s,
and while a Motion / Line Crossing / Alarm Input control is on, the matching
EventNotificationAlert repeats every second, as the real unit does.

Every reply format here follows Hikvision's ISAPI guides and has not been
compared with a capture from a real unit (UNVERIFIED).

Driver: hikvision_isapi
Transport: http
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from openavc.simulator.http_simulator import HTTPSimulator

REALM = "IP Camera(E1234)"
NS = 'xmlns="http://www.hikvision.com/ver20/XMLSchema" version="2.0"'
BOUNDARY = "boundary"
ALERT_PATH = "/ISAPI/Event/notification/alertStream"


def _xml(body: str) -> str:
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{body}'


def _status(code: int = 1, text: str = "OK", sub: str = "ok") -> str:
    return _xml(
        f"<ResponseStatus {NS}><requestURL></requestURL><statusCode>{code}</statusCode>"
        f"<statusString>{text}</statusString><subStatusCode>{sub}</subStatusCode></ResponseStatus>"
    )


def _element(doc: str, name: str) -> str:
    m = re.search(rf"<(?:\w+:)?{name}>(.*?)</(?:\w+:)?{name}>", doc, re.S)
    return m.group(1).strip() if m else ""


class HikvisionIsapiSimulator(HTTPSimulator):
    """A Hikvision camera, or an NVR with ``mode: nvr``."""

    SIMULATOR_INFO = {
        "driver_id": "hikvision_isapi",
        "name": "Hikvision Camera / NVR (ISAPI) Simulator",
        "category": "camera",
        "transport": "http",
        "default_port": 80,
        "initial_state": {
            "day_night_mode": "auto",
            "motion_detection": True,
            "line_detection": False,
            "intrusion_detection": False,
            "privacy_mask": False,
            "motion_active": False,
            "line_crossing_active": False,
            "alarm_input_active": False,
            "storage_status": "ok",
            "preset": 0,
        },
        "delays": {"command_response": 0.02},
        "error_modes": {
            "communication_timeout": {
                "description": "Unit stops answering HTTP requests",
                "behavior": "no_response",
            },
            "wrong_password": {
                "description": "Unit refuses the login (as after a password change)",
            },
        },
        "controls": [
            {"type": "toggle", "key": "motion_active", "label": "Motion (Channel 1)"},
            {"type": "toggle", "key": "line_crossing_active", "label": "Line Crossing (Channel 1)"},
            {"type": "toggle", "key": "alarm_input_active", "label": "Alarm Input 1"},
            {"type": "select", "key": "day_night_mode", "label": "Day/Night",
             "options": ["auto", "day", "night"]},
            {"type": "toggle", "key": "motion_detection", "label": "Motion Detection Enabled"},
            {"type": "select", "key": "storage_status", "label": "Hard Disk",
             "options": ["ok", "error", "unformatted"]},
            {"type": "indicator", "key": "preset", "label": "Last Preset"},
        ],
    }

    def __init__(self, device_id: str, config: dict | None = None):
        super().__init__(device_id, config)
        cfg = self.config or {}
        self._mode = str(cfg.get("mode", "camera")).lower()
        self._password = str(cfg.get("password", "") or "")
        self._nonces: set[str] = set()
        self._streams: set[asyncio.Queue] = set()
        self._ticker: asyncio.Task | None = None
        self._channels = {1: ("Front Door", True), 2: ("Garden", True), 3: ("Garage", False), 4: ("Drive", True)}
        self._outputs: dict[int, str] = {1: "low", 2: "low"}
        self._ptz_speed: dict[str, int] = {"pan": 0, "tilt": 0, "zoom": 0}
        self._presets: set[int] = {1, 2}

    @property
    def _is_nvr(self) -> bool:
        return self._mode == "nvr"

    # ── Lifecycle ──

    async def start(self, port: int) -> None:
        await super().start(port)
        self._ticker = asyncio.get_running_loop().create_task(self._tick())

    async def stop(self) -> None:
        if self._ticker is not None:
            self._ticker.cancel()
            self._ticker = None
        for queue in list(self._streams):
            queue.put_nowait(None)
        await super().stop()

    async def _tick(self) -> None:
        n = 0
        while True:
            await asyncio.sleep(1.0)
            n += 1
            if self.get_state("motion_active"):
                self._push_alert("VMD", "active", 1, "Motion alarm")
            if self.get_state("line_crossing_active"):
                self._push_alert("linedetection", "active", 1, "linedetection alarm")
            if self.get_state("alarm_input_active"):
                self._push_alert("IO", "active", 0, "IO alarm", extra="<inputIOPortID>1</inputIOPortID>")
            if n % 10 == 0:
                self._push_alert("videoloss", "inactive", 0, "videoloss alarm")

    def _push_alert(self, etype: str, estate: str, ch: int, desc: str, extra: str = "") -> None:
        if not self._streams:
            return
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        doc = _xml(
            f"<EventNotificationAlert {NS}><ipAddress>127.0.0.1</ipAddress><portNo>80</portNo>"
            f"<protocol>HTTP</protocol><channelID>{ch}</channelID><dateTime>{now}</dateTime>"
            f"<activePostCount>1</activePostCount><eventType>{etype}</eventType>"
            f"<eventState>{estate}</eventState><eventDescription>{desc}</eventDescription>"
            f"{extra}</EventNotificationAlert>"
        )
        body = doc.encode("utf-8")
        part = (
            f"--{BOUNDARY}\r\nContent-Type: application/xml; charset=\"UTF-8\"\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
        ).encode() + body + b"\r\n"
        for queue in list(self._streams):
            queue.put_nowait(part)

    # ── Authentication ──

    def _challenge(self) -> tuple[int, str, dict[str, str]]:
        nonce = secrets.token_hex(16)
        self._nonces.add(nonce)
        if len(self._nonces) > 256:
            self._nonces = set(list(self._nonces)[-128:])
        return 401, _status(4, "Invalid Operation", "unAuthorized"), {
            "WWW-Authenticate": f'Digest qop="auth", realm="{REALM}", nonce="{nonce}", stale="FALSE"',
        }

    def _authorized(self, method: str, headers: dict[str, str]) -> bool:
        if "wrong_password" in self.active_errors:
            return False
        auth = next((v for k, v in headers.items() if k.lower() == "authorization"), "")
        if not auth.startswith("Digest "):
            return False
        fields = {k.lower(): v.strip('"') for k, v in re.findall(r'(\w+)=("[^"]*"|[^,\s]+)', auth[7:])}
        nonce = fields.get("nonce", "")
        if nonce not in self._nonces:
            return False
        if not self._password:
            return True
        ha1 = hashlib.md5(f"{fields.get('username', '')}:{fields.get('realm', '')}:{self._password}".encode()).hexdigest()
        ha2 = hashlib.md5(f"{method}:{fields.get('uri', '')}".encode()).hexdigest()
        expected = hashlib.md5(
            f"{ha1}:{nonce}:{fields.get('nc', '')}:{fields.get('cnonce', '')}:{fields.get('qop', '')}:{ha2}".encode()
        ).hexdigest()
        return fields.get("response", "") == expected

    # ── The event stream (held open) ──

    async def _handle_http_request(self, request: Any) -> Any:
        from aiohttp import web

        path = "/" + request.match_info.get("path", "")
        if request.method == "GET" and path == ALERT_PATH:
            headers = dict(request.headers)
            if not self._authorized("GET", headers):
                status, body, extra = self._challenge()
                return web.Response(status=status, text=body, headers=extra, content_type="application/xml")
            if self._silenced:
                await asyncio.sleep(30)
                return web.Response(status=504, text="Gateway Timeout")
            response = web.StreamResponse(
                status=200,
                headers={"Content-Type": f"multipart/mixed; boundary={BOUNDARY}"},
            )
            await response.prepare(request)
            queue: asyncio.Queue = asyncio.Queue()
            self._streams.add(queue)
            self.log_protocol("in", f"GET {path} (event stream opened)")
            try:
                while self._running:
                    part = await queue.get()
                    if part is None:
                        break
                    await response.write(part)
            except (ConnectionResetError, ConnectionError, asyncio.CancelledError):
                pass
            finally:
                self._streams.discard(queue)
                self.log_protocol("in", f"GET {path} (event stream closed)")
            return response
        return await super()._handle_http_request(request)

    # ── HTTP dispatch ──

    def handle_request(self, method: str, path: str, headers: dict[str, str], body: str):
        route = urlsplit(path).path
        if not self._authorized(method, headers):
            return self._challenge()
        xml_headers: dict[str, str] = {}  # the base sets the content type

        def ok(doc: str) -> tuple[int, str, dict[str, str]]:
            return 200, doc, xml_headers

        def not_found() -> tuple[int, str, dict[str, str]]:
            return 404, _status(4, "Invalid Operation", "notSupport"), xml_headers

        if route == "/ISAPI/System/deviceInfo" and method == "GET":
            return ok(self._device_info())
        if route == "/ISAPI/System/reboot" and method == "PUT":
            return ok(_status(1, "OK", "ok"))

        if route == "/ISAPI/ContentMgmt/InputProxy/channels" and method == "GET":
            if not self._is_nvr:
                return not_found()
            items = "".join(
                f"<InputProxyChannel><id>{cid}</id><name>{name}</name>"
                f"<sourceInputPortDescriptor><ipAddress>192.168.1.{100 + cid}</ipAddress></sourceInputPortDescriptor>"
                f"</InputProxyChannel>"
                for cid, (name, _online) in self._channels.items()
            )
            return ok(_xml(f"<InputProxyChannelList {NS}>{items}</InputProxyChannelList>"))
        if route == "/ISAPI/ContentMgmt/InputProxy/channels/status" and method == "GET":
            if not self._is_nvr:
                return not_found()
            items = "".join(
                f"<InputProxyChannelStatus><id>{cid}</id><online>{'true' if online else 'false'}</online>"
                f"</InputProxyChannelStatus>"
                for cid, (_name, online) in self._channels.items()
            )
            return ok(_xml(f"<InputProxyChannelStatusList {NS}>{items}</InputProxyChannelStatusList>"))

        if route == "/ISAPI/ContentMgmt/Storage/hdd" and method == "GET":
            if not self._is_nvr:
                return ok(_xml(f"<hddList {NS}></hddList>"))
            status = self.get_state("storage_status", "ok")
            return ok(_xml(
                f"<hddList {NS}><hdd><id>1</id><hddName>hdd1</hddName><status>{status}</status>"
                f"<capacity>3815447</capacity><freeSpace>1203456</freeSpace></hdd></hddList>"
            ))

        m = re.fullmatch(r"/ISAPI/System/IO/outputs/(\d+)/trigger", route)
        if m and method == "PUT":
            n = int(m.group(1))
            if n not in self._outputs:
                return not_found()
            self._outputs[n] = _element(body, "outputState") or "low"
            return ok(_status())

        m = re.fullmatch(r"/ISAPI/(?:PTZCtrl|ContentMgmt/PTZCtrlProxy)/channels/(\d+)/(.+)", route)
        if m:
            return self._ptz(method, m.group(2), body, ok, not_found)

        settings = (
            (r"/ISAPI/Image/channels/(\d+)/IrcutFilter", "IrcutFilter", "IrcutFilterType", "day_night_mode"),
            (r"/ISAPI/System/Video/inputs/channels/(\d+)/motionDetection", "MotionDetection", "enabled", "motion_detection"),
            (r"/ISAPI/Smart/LineDetection/(\d+)", "LineDetection", "enabled", "line_detection"),
            (r"/ISAPI/Smart/FieldDetection/(\d+)", "FieldDetection", "enabled", "intrusion_detection"),
            (r"/ISAPI/System/Video/inputs/channels/(\d+)/privacyMask", "PrivacyMask", "enabled", "privacy_mask"),
        )
        for pattern, root, element, key in settings:
            if re.fullmatch(pattern, route):
                if method == "GET":
                    return ok(self._setting_doc(root, element, key))
                if method == "PUT":
                    value = _element(body, element)
                    if not value:
                        return 400, _status(6, "Invalid XML Content", "badXmlContent"), xml_headers
                    if element == "enabled":
                        self.set_state(key, value.lower() == "true")
                    else:
                        self.set_state(key, value.lower())
                    return ok(_status())
        return not_found()

    def _ptz(self, method: str, rest: str, body: str, ok: Any, not_found: Any):
        if rest == "continuous" and method == "PUT":
            for axis in ("pan", "tilt", "zoom"):
                try:
                    self._ptz_speed[axis] = int(_element(body, axis) or 0)
                except ValueError:
                    pass
            return ok(_status())
        if rest == "homeposition/goto" and method == "PUT":
            self.set_state("preset", 0)
            return ok(_status())
        m = re.fullmatch(r"presets/(\d+)/goto", rest)
        if m and method == "PUT":
            pid = int(m.group(1))
            if pid not in self._presets:
                return 400, _status(4, "Invalid Operation", "presetNotExist"), {}
            self.set_state("preset", pid)
            return ok(_status())
        m = re.fullmatch(r"presets/(\d+)", rest)
        if m and method == "PUT":
            self._presets.add(int(m.group(1)))
            return ok(_status())
        if rest == "presets" and method == "GET":
            items = "".join(
                f"<PTZPreset><id>{p}</id><presetName>Preset {p}</presetName><enabled>true</enabled></PTZPreset>"
                for p in sorted(self._presets)
            )
            return ok(_xml(f"<PTZPresetList {NS}>{items}</PTZPresetList>"))
        return not_found()

    def _device_info(self) -> str:
        if self._is_nvr:
            model, dtype, name = "DS-7608NXI-K2", "NVR", "Network Video Recorder"
        else:
            model, dtype, name = "DS-2CD2386G2-IU", "IPCamera", "IP CAMERA"
        return _xml(
            f"<DeviceInfo {NS}><deviceName>{name}</deviceName><deviceID>sim-0001</deviceID>"
            f"<model>{model}</model><serialNumber>{model}20240101AAWRSIM0001</serialNumber>"
            f"<macAddress>c0:56:e3:00:00:01</macAddress><firmwareVersion>V5.7.15</firmwareVersion>"
            f"<firmwareReleasedDate>build 240101</firmwareReleasedDate><deviceType>{dtype}</deviceType>"
            f"</DeviceInfo>"
        )

    def _setting_doc(self, root: str, element: str, key: str) -> str:
        value = self.get_state(key)
        text = ("true" if value else "false") if isinstance(value, bool) else str(value)
        extra = "<sensitivityLevel>50</sensitivityLevel>" if element == "enabled" else "<nightToDayFilterLevel>4</nightToDayFilterLevel>"
        return _xml(f"<{root} {NS}><id>1</id><{element}>{text}</{element}>{extra}</{root}>")

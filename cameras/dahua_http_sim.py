"""
Dahua Camera / NVR (HTTP API) — Simulator

Simulates a Dahua IP camera (default) or an NVR (config ``mode: nvr``) over
the Dahua HTTP API: magicBox device information, configManager getConfig /
setConfig (ChannelTitle, VideoInDayNight, MotionDetect, VideoAnalyseRule,
VideoWidget, AlarmOut), LogicDeviceManager camera state, ptz.cgi,
storageDevice, reboot, and the eventManager attach feed.

Authentication is HTTP Digest, as on the real unit. With no ``password`` in
the simulator's config any login is accepted (the Digest exchange still
runs); with one, a wrong password is refused. The ``wrong_password`` error
mode refuses every login mid-session.

The event feed is multipart/x-mixed-replace with ``Heartbeat`` parts every
5 s. Turning the Motion / Line Crossing / Alarm Input control on sends a
Start, turning it off sends a Stop, as the real unit does.

Every reply format here follows Dahua's HTTP API documents and has not been
compared with a capture from a real unit (UNVERIFIED).

Driver: dahua_http
Transport: http
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from openavc.simulator.http_simulator import HTTPSimulator

REALM = "Login to SIM0001"
BOUNDARY = "myboundary"
EVENT_PATH = "/cgi-bin/eventManager.cgi"

# Driver-visible event control -> (Dahua code, channel index).
EVENT_CONTROLS = {
    "motion_active": ("VideoMotion", 0),
    "line_crossing_active": ("CrossLineDetection", 0),
    "alarm_input_active": ("AlarmLocal", 0),
}
DAY_NIGHT = {"auto": "Brightness", "day": "Color", "night": "BlackWhite"}


class DahuaHttpSimulator(HTTPSimulator):
    """A Dahua camera, or an NVR with ``mode: nvr``."""

    SIMULATOR_INFO = {
        "driver_id": "dahua_http",
        "name": "Dahua Camera / NVR (HTTP API) Simulator",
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
             "options": ["ok", "error"]},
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
        self._channels = [("Front Door", True), ("Garden", True), ("Garage", False), ("Drive", True)]
        self._alarm_out = {0: "0", 1: "0"}
        self._presets: set[int] = {1, 2}
        self._ptz_moving = ""

    @property
    def _is_nvr(self) -> bool:
        return self._mode == "nvr"

    # ── Lifecycle and events ──

    async def start(self, port: int) -> None:
        await super().start(port)
        self._ticker = asyncio.get_running_loop().create_task(self._heartbeat())

    async def stop(self) -> None:
        if self._ticker is not None:
            self._ticker.cancel()
            self._ticker = None
        for queue in list(self._streams):
            queue.put_nowait(None)
        await super().stop()

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(5.0)
            self._push("Heartbeat")

    def set_state(self, key: str, value: Any) -> None:
        old = self.get_state(key)
        super().set_state(key, value)
        if key in EVENT_CONTROLS and bool(old) != bool(value):
            code, index = EVENT_CONTROLS[key]
            action = "Start" if value else "Stop"
            self._push(f"Code={code};action={action};index={index};data={{}}")

    def _push(self, text: str) -> None:
        if not getattr(self, "_streams", None):
            return
        body = (text + "\r\n").encode()
        part = (
            f"--{BOUNDARY}\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\n\r\n"
        ).encode() + body
        for queue in list(self._streams):
            queue.put_nowait(part)

    # ── Authentication ──

    def _challenge(self) -> tuple[int, str, dict[str, str]]:
        nonce = secrets.token_hex(16)
        self._nonces.add(nonce)
        if len(self._nonces) > 256:
            self._nonces = set(list(self._nonces)[-128:])
        return 401, "Error\r\nUnauthorized!\r\n", {
            "WWW-Authenticate": f'Digest realm="{REALM}", qop="auth", nonce="{nonce}", opaque="sim"',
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

    async def _handle_http_request(self, request: Any) -> Any:
        from aiohttp import web

        path = "/" + request.match_info.get("path", "")
        if request.method == "GET" and path == EVENT_PATH and request.query.get("action") == "attach":
            if not self._authorized("GET", dict(request.headers)):
                status, body, extra = self._challenge()
                return web.Response(status=status, text=body, headers=extra)
            if self._silenced:
                await asyncio.sleep(30)
                return web.Response(status=504, text="Gateway Timeout")
            response = web.StreamResponse(
                status=200,
                headers={"Content-Type": f"multipart/x-mixed-replace; boundary={BOUNDARY}"},
            )
            await response.prepare(request)
            queue: asyncio.Queue = asyncio.Queue()
            self._streams.add(queue)
            self.log_protocol("in", f"GET {path}?action=attach (event stream opened)")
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
        parts = urlsplit(path)
        route = parts.path
        q = dict(parse_qsl(parts.query, keep_blank_values=True))
        if not self._authorized(method, headers):
            return self._challenge()
        action = q.get("action", "")
        err = (400, "Error\r\nBad Request!\r\n")

        if route == "/cgi-bin/magicBox.cgi":
            if action == "getSystemInfo":
                model = "DHI-NVR5208-8P-EI" if self._is_nvr else "IPC-HDW3849H-AS-PV"
                return 200, (
                    f"deviceType={model}\r\nhardwareVersion=1.00\r\nprocessor=SSC338Q\r\n"
                    f"serialNumber=8L0SIM0001\r\nupdateSerial={model}\r\n"
                )
            if action == "getSoftwareVersion":
                return 200, "version=2.840.0000000.13.R,build:2024-01-01\r\n"
            if action == "getMachineName":
                return 200, f"name={'NVR' if self._is_nvr else 'Camera'}-SIM\r\n"
            if action == "reboot":
                return 200, "OK\r\n"
            return err

        if route == "/cgi-bin/configManager.cgi":
            if action == "getConfig":
                return self._get_config(q.get("name", ""))
            if action == "setConfig":
                return self._set_config({k: v for k, v in q.items() if k != "action"})
            return err

        if route == "/cgi-bin/LogicDeviceManager.cgi" and action == "getCameraState":
            if not self._is_nvr:
                return err
            lines = []
            for n, (_name, online) in enumerate(self._channels):
                lines.append(f"states[{n}].channel={n}")
                lines.append(f"states[{n}].connectionState={'Connected' if online else 'Unconnect'}")
            return 200, "\r\n".join(lines) + "\r\n"

        if route == "/cgi-bin/storageDevice.cgi" and action == "getDeviceAllInfo":
            state = "Success" if self.get_state("storage_status") == "ok" else "Error"
            return 200, (
                f"list.info[0].Name=/dev/sda\r\nlist.info[0].State={state}\r\n"
                f"list.info[0].Detail[0].IsError=false\r\nlist.info[0].Detail[0].TotalBytes=4000000000000\r\n"
                f"list.info[0].Detail[0].UsedBytes=1000000000000\r\n"
            )

        if route == "/cgi-bin/ptz.cgi":
            code = q.get("code", "")
            if action == "start" and code == "GotoPreset":
                pid = int(q.get("arg2", "0") or 0)
                if pid not in self._presets:
                    return 200, "Error\r\n"
                self.set_state("preset", pid)
                return 200, "OK\r\n"
            if action == "start" and code == "SetPreset":
                self._presets.add(int(q.get("arg2", "0") or 0))
                return 200, "OK\r\n"
            if action == "start" and code in ("Up", "Down", "Left", "Right", "ZoomTele", "ZoomWide", "Continuously"):
                self._ptz_moving = code
                return 200, "OK\r\n"
            if action == "stop":
                self._ptz_moving = ""
                return 200, "OK\r\n"
            return err
        return 404, "Error\r\nNot Found!\r\n"

    def _get_config(self, name: str) -> tuple[int, str]:
        count = len(self._channels) if self._is_nvr else 1
        rows: list[str] = []
        if name == "ChannelTitle":
            names = [c[0] for c in self._channels] if self._is_nvr else ["Camera-SIM"]
            rows = [f"table.ChannelTitle[{i}].Name={n}" for i, n in enumerate(names)]
        elif name == "VideoInDayNight":
            mode = DAY_NIGHT.get(self.get_state("day_night_mode", "auto"), "Brightness")
            for i in range(count):
                rows += [f"table.VideoInDayNight[{i}][0].Mode={mode}", f"table.VideoInDayNight[{i}][0].Type=Electron"]
        elif name == "MotionDetect":
            on = "true" if self.get_state("motion_detection") else "false"
            for i in range(count):
                rows += [f"table.MotionDetect[{i}].Enable={on}", f"table.MotionDetect[{i}].EventHandler.Dejitter=5"]
        elif name == "VideoAnalyseRule":
            line = "true" if self.get_state("line_detection") else "false"
            region = "true" if self.get_state("intrusion_detection") else "false"
            for i in range(count):
                rows += [
                    f"table.VideoAnalyseRule[{i}][0].Name=Tripwire1",
                    f"table.VideoAnalyseRule[{i}][0].Type=CrossLineDetection",
                    f"table.VideoAnalyseRule[{i}][0].Enable={line}",
                    f"table.VideoAnalyseRule[{i}][1].Name=Intrusion1",
                    f"table.VideoAnalyseRule[{i}][1].Type=CrossRegionDetection",
                    f"table.VideoAnalyseRule[{i}][1].Enable={region}",
                ]
        elif name == "VideoWidget":
            on = "true" if self.get_state("privacy_mask") else "false"
            for i in range(count):
                rows += [f"table.VideoWidget[{i}].Covers[0].EncodeBlend={on}",
                         f"table.VideoWidget[{i}].Covers[0].PreviewBlend={on}"]
        elif name == "AlarmOut":
            rows = [f"table.AlarmOut[{n}].Mode={m}" for n, m in self._alarm_out.items()]
        else:
            return 400, "Error\r\nBad Request!\r\n"
        return 200, "\r\n".join(rows) + "\r\n"

    def _set_config(self, values: dict[str, str]) -> tuple[int, str]:
        reverse = {v: k for k, v in DAY_NIGHT.items()}
        for key, value in values.items():
            if m := re.fullmatch(r"VideoInDayNight\[\d+\]\[0\]\.Mode", key):
                if value not in reverse:
                    return 200, "Error\r\n"
                self.set_state("day_night_mode", reverse[value])
            elif re.fullmatch(r"MotionDetect\[\d+\]\.Enable", key):
                self.set_state("motion_detection", value == "true")
            elif m := re.fullmatch(r"VideoAnalyseRule\[\d+\]\[(\d+)\]\.Enable", key):
                self.set_state("line_detection" if m.group(1) == "0" else "intrusion_detection", value == "true")
            elif re.fullmatch(r"VideoWidget\[\d+\]\.Covers\[0\]\.(Encode|Preview)Blend", key):
                self.set_state("privacy_mask", value == "true")
            elif m := re.fullmatch(r"AlarmOut\[(\d+)\]\.Mode", key):
                n = int(m.group(1))
                if n not in self._alarm_out:
                    return 200, "Error\r\n"
                self._alarm_out[n] = value
            else:
                return 200, "Error\r\n"
        return 200, "OK\r\n"

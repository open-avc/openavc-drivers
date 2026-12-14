"""
OpenAVC Hikvision camera and NVR driver (ISAPI).

Controls Hikvision IP cameras and NVR/DVR recorders over ISAPI, the HTTP/XML
API every current Hikvision unit serves on its web port.

What it does
    * Reads the device information (model, serial, firmware, device type).
    * On a recorder (NVR/DVR) lists every camera channel as a child entity,
      with its name, online status and stream addresses; a camera is one
      channel.
    * PTZ: continuous pan/tilt/zoom, stop, presets (go to / save) and home.
    * Day/night (IR cut filter), motion, line crossing, intrusion detection
      and privacy mask on/off (read-modify-write of the camera's own XML).
    * Alarm outputs (relays) on and off, and a reboot that asks first.
    * Events: the alertStream feed is kept open, so motion, line crossing,
      intrusion, tampering, video loss and alarm inputs arrive at once.
    * Storage health on recorders (hard disk status).

Protocol
    HTTP/1.1, port 80 by default, HTTP Digest (RFC 2617, MD5) authentication.
    Requests and replies are XML documents in the ISAPI namespace. Settings
    are written by reading the document, changing one element and putting
    the whole document back, so nothing else on the camera changes.
    Events: GET /ISAPI/Event/notification/alertStream is held open; the
    camera writes multipart parts, each an EventNotificationAlert XML
    document (pictures are skipped). Active events repeat about once a
    second while they last and there is no "stopped" message for most of
    them, so an event is held active until it has not repeated for the
    Event Hold Time. A videoloss/inactive part about every 10 seconds is the
    feed's heartbeat.

    Paths through a recorder use its proxy branches:
    /ISAPI/ContentMgmt/InputProxy/channels (channel list and status) and
    /ISAPI/ContentMgmt/PTZCtrlProxy/channels/{ch} (PTZ of a channel).

Not tested on hardware
    Written from Hikvision's ISAPI Core Protocol, Event and Intelligent
    guides and public integrations. No reply format has been captured from a
    real unit yet: every format is UNVERIFIED until it is. On a recorder the
    image and detection settings are sent to the recorder's own
    /ISAPI/System/Video/inputs/channels/{ch} branch, which is UNVERIFIED for
    IP channels behind it.

Never sent
    Anything that changes users, passwords, network settings or firmware, or
    a factory reset. A refused login is not retried: Hikvision locks an
    account after a few wrong tries, so it stops at once with auth_failed.

Reference
    Hikvision ISAPI Core Protocol, Event and Intelligent guides (TPP portal).
"""

from __future__ import annotations

import asyncio
import re
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import quote

import httpx

from openavc.drivers.base import BaseDriver, ConnectionFaultError

try:
    from openavc.drivers.base import CommandRefusedError
except ImportError:  # OpenAVC before 0.37.1
    CommandRefusedError = RuntimeError  # type: ignore[misc,assignment]
from openavc.utils.logger import get_logger

log = get_logger(__name__)

# ── ISAPI paths ──

P_DEVICE_INFO = "/ISAPI/System/deviceInfo"
P_REBOOT = "/ISAPI/System/reboot"
P_CHANNELS = "/ISAPI/ContentMgmt/InputProxy/channels"
P_CHANNEL_STATUS = "/ISAPI/ContentMgmt/InputProxy/channels/status"
P_HDD = "/ISAPI/ContentMgmt/Storage/hdd"
P_ALERT_STREAM = "/ISAPI/Event/notification/alertStream"
P_OUTPUT_TRIGGER = "/ISAPI/System/IO/outputs/{n}/trigger"

# Settings documents, per video channel (read-modify-write).
P_IRCUT = "/ISAPI/Image/channels/{ch}/IrcutFilter"
P_MOTION = "/ISAPI/System/Video/inputs/channels/{ch}/motionDetection"
P_LINE = "/ISAPI/Smart/LineDetection/{ch}"
P_FIELD = "/ISAPI/Smart/FieldDetection/{ch}"
P_PRIVACY = "/ISAPI/System/Video/inputs/channels/{ch}/privacyMask"

XML_HEADERS = {"Content-Type": "application/xml; charset=UTF-8"}

# Hikvision IR cut filter types (IrcutFilterType) <-> our day/night modes.
DAY_NIGHT_TO_HIK = {"auto": "auto", "day": "day", "night": "night"}

# alertStream eventType -> the child state it drives. UNVERIFIED casing:
# firmware is seen sending both "VMD" and "vmd"; matching is lower-case.
EVENT_STATE = {
    "vmd": "motion_active",
    "linedetection": "line_crossing_active",
    "fielddetection": "intrusion_active",
    "regionentrance": "intrusion_active",
    "regionexiting": "intrusion_active",
    "shelteralarm": "tamper_active",
    "tamperdetection": "tamper_active",
    "videoloss": "video_loss",
}
EVENT_LABEL = {
    "vmd": "motion",
    "linedetection": "line_crossing",
    "fielddetection": "intrusion",
    "regionentrance": "region_entrance",
    "regionexiting": "region_exiting",
    "shelteralarm": "tamper",
    "tamperdetection": "tamper",
    "videoloss": "video_loss",
    "io": "alarm_input",
}

# Recorder hard disk states that mean healthy.
HDD_HEALTHY = {"ok", "idle", "sleeping", "normal"}

EVENT_RETRY_S = 10.0
MAX_EVENT_BUFFER = 256 * 1024

_ALERT_RE = re.compile(rb"<EventNotificationAlert\b.*?</EventNotificationAlert>", re.S)


class ISAPIError(Exception):
    """An ISAPI request the device answered with an error."""

    def __init__(self, message: str, status: int = 0, sub_status: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.sub_status = sub_status

    @property
    def login_refused(self) -> bool:
        return self.status == 401

    @property
    def unsupported(self) -> bool:
        return self.status in (403, 404, 405, 501) or self.sub_status in (
            "notSupport", "invalidOperation",
        )


def _local(tag: str) -> str:
    """An element's tag without its XML namespace."""
    return tag.rsplit("}", 1)[-1]


def _parse_xml(text: str) -> ET.Element | None:
    try:
        return ET.fromstring(text.encode("utf-8") if isinstance(text, str) else text)
    except ET.ParseError:
        return None


def _find_text(root: ET.Element | None, name: str, default: str = "") -> str:
    """The text of the first descendant whose local tag is ``name``."""
    if root is None:
        return default
    for el in root.iter():
        if _local(el.tag) == name:
            return (el.text or "").strip()
    return default


def _children_named(root: ET.Element | None, name: str) -> list[ET.Element]:
    if root is None:
        return []
    return [el for el in root.iter() if _local(el.tag) == name]


def _set_element(doc: str, name: str, value: str) -> str | None:
    """``doc`` with the first <name>…</name> (any namespace prefix) set to
    ``value``; None when the document has no such element. Works on the raw
    text so the rest of the document goes back byte for byte."""
    pattern = re.compile(
        rf"(<(?:[\w.-]+:)?{re.escape(name)}(?:\s[^>]*)?>)(.*?)(</(?:[\w.-]+:)?{re.escape(name)}>)",
        re.S,
    )
    if not pattern.search(doc):
        return None
    return pattern.sub(lambda m: m.group(1) + value + m.group(3), doc, count=1)


def _bool_text(value: str) -> bool:
    return value.strip().lower() == "true"


class HikvisionISAPIDriver(BaseDriver):
    """Hikvision IP camera or NVR/DVR over ISAPI (HTTP Digest + XML)."""

    DRIVER_INFO = {
        "id": "hikvision_isapi",
        "name": "Hikvision Camera / NVR (ISAPI)",
        "manufacturer": "Hikvision",
        "category": "camera",
        "version": "0.1.1",
        "min_platform_version": "0.37.0",
        "author": "Gorse Labs",
        "description": (
            "Controls Hikvision IP cameras and NVR/DVR recorders over ISAPI: "
            "device information, recorder channels, PTZ and presets, day/night, "
            "motion, line crossing and intrusion detection, privacy mask, alarm "
            "outputs, storage health and live events from the alertStream."
        ),
        "source_url": "https://tpp.hikvision.com/",
        "tags": ["camera", "nvr", "cctv", "ptz", "isapi", "surveillance"],
        "verified": False,
        "simulated": True,
        "protocols": ["isapi", "http"],
        "ports": [80, 443, 554],
        "transport": "http",
        "compatible_models": [
            {
                "manufacturer": "Hikvision",
                "models": [
                    "DS-2CD series IP cameras",
                    "DS-2DE series PTZ cameras",
                    "DS-76xx / DS-77xx / DS-96xx NVRs",
                    "DS-7xxx DVRs",
                ],
                "confidence": "untested",
            },
        ],
        "help": {
            "overview": (
                "Controls a Hikvision IP camera or NVR/DVR over ISAPI, the "
                "web API every current Hikvision unit has. On a recorder each "
                "camera channel appears as a child with its stream addresses "
                "and online status. Motion, line crossing, intrusion, tamper, "
                "video loss and alarm inputs arrive at once from the event "
                "stream.\n\n"
                "Not yet tested on a real unit: report anything that does not "
                "match your camera."
            ),
            "setup": (
                "1. Enter the camera's or recorder's IP address.\n"
                "2. Use an account with operator or administrator rights "
                "(Configuration > System > User Management).\n"
                "3. Leave the HTTP port at 80 unless it was changed.\n"
                "4. Hikvision locks an account after a few wrong passwords; "
                "the driver stops at the first refusal, so check the password "
                "before reconnecting."
            ),
        },
        "default_config": {
            "host": "",
            "port": 80,
            "ssl": False,
            "verify_ssl": False,
            "username": "admin",
            "password": "",
            "channel": 1,
            "rtsp_port": 554,
            "events": True,
            "event_hold": 5,
            "credentials_in_stream_url": False,
            "poll_interval": 15,
        },
        "config_schema": {
            "host": {"type": "string", "required": True, "label": "IP Address"},
            "port": {
                "type": "integer",
                "required": True,
                "default": 80,
                "label": "HTTP Port",
                "help": "80 for HTTP, 443 when Use HTTPS is on.",
            },
            "username": {
                "type": "string",
                "required": True,
                "default": "admin",
                "label": "Username",
                "help": "An account with operator or administrator rights.",
            },
            "password": {"type": "string", "required": True, "label": "Password", "secret": True},
            "ssl": {
                "type": "boolean",
                "label": "Use HTTPS",
                "default": False,
                "advanced": True,
                "help": "Talk to the unit over HTTPS. Set the port to 443 as well.",
            },
            "verify_ssl": {
                "type": "boolean",
                "label": "Verify Certificate",
                "default": False,
                "advanced": True,
                "help": "Only for HTTPS. Off for the self-signed certificate the unit ships with.",
            },
            "channel": {
                "type": "integer",
                "label": "Default Channel",
                "default": 1,
                "min": 1,
                "max": 256,
                "advanced": True,
                "help": "The video channel a command uses when it names none. 1 on a camera.",
            },
            "rtsp_port": {
                "type": "integer",
                "label": "RTSP Port",
                "default": 554,
                "min": 1,
                "max": 65535,
                "advanced": True,
                "help": "The unit's RTSP port, for the published stream addresses.",
            },
            "events": {
                "type": "boolean",
                "label": "Subscribe to Events",
                "default": True,
                "advanced": True,
                "help": "Keep the unit's event stream open so motion, line crossing and alarm inputs arrive at once.",
            },
            "event_hold": {
                "type": "integer",
                "label": "Event Hold Time (s)",
                "default": 5,
                "min": 1,
                "max": 60,
                "advanced": True,
                "help": "How long an event stays active after the unit last reported it. Hikvision repeats active events about once a second and sends no end for most.",
            },
            "credentials_in_stream_url": {
                "type": "boolean",
                "label": "Login in Stream Address",
                "default": False,
                "advanced": True,
                "help": "Embed the login in the published stream and snapshot addresses, so the Video Panel can play each channel without adding the stream by hand. They are then visible in Live State. Off keeps the login out of state; add the stream under Video Streams with its login instead.",
            },
            "poll_interval": {
                "type": "integer",
                "label": "Poll Interval (s)",
                "default": 15,
                "min": 5,
                "max": 300,
                "advanced": True,
                "help": "How often settings, channel status and storage are read back. Events do not depend on it.",
            },
        },
        "state_variables": {
            "device_name": {"type": "string", "label": "Device Name"},
            "model": {"type": "string", "label": "Model"},
            "serial_number": {"type": "string", "label": "Serial Number"},
            "firmware": {"type": "string", "label": "Firmware"},
            "device_type": {"type": "string", "label": "Device Type",
                            "help": "As the unit reports it: IPCamera, IPDome, NVR, DVR and so on."},
            "mac_address": {"type": "string", "label": "MAC Address"},
            "is_recorder": {"type": "boolean", "label": "Recorder"},
            "channel_count": {"type": "integer", "label": "Channels"},
            "day_night_mode": {"type": "enum", "label": "Day/Night",
                               "values": ["auto", "day", "night", "unknown"]},
            "motion_detection": {"type": "boolean", "label": "Motion Detection"},
            "line_detection": {"type": "boolean", "label": "Line Crossing Detection"},
            "intrusion_detection": {"type": "boolean", "label": "Intrusion Detection"},
            "privacy_mask": {"type": "boolean", "label": "Privacy Mask"},
            "storage_status": {"type": "string", "label": "Storage",
                               "help": "ok, none (no disk), or the first unhealthy disk's status."},
            "motion_active": {"type": "boolean", "label": "Motion (Any Channel)"},
            "alarm_input_active": {"type": "boolean", "label": "Alarm Input Active"},
            "last_event": {"type": "string", "label": "Last Event"},
            "last_event_channel": {"type": "integer", "label": "Last Event Channel"},
            "events_active": {"type": "boolean", "label": "Event Stream Open"},
            "last_error": {"type": "string", "label": "Last Error"},
        },
        "child_entity_types": {
            "channel": {
                "label": "Channel",
                "label_plural": "Channels",
                "id_format": {"type": "integer", "min": 1, "max": 256},
                "label_field": "name",
                "summary_fields": ["name", "connected", "motion_active"],
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "connected": {"type": "boolean", "label": "Camera Online",
                                  "help": "On a recorder, whether the camera behind this channel is online."},
                    "main_stream_url": {"type": "string", "label": "Main Stream URL"},
                    "sub_stream_url": {"type": "string", "label": "Sub Stream URL"},
                    "snapshot_url": {"type": "string", "label": "Snapshot URL"},
                    "preview_url": {"type": "string", "label": "Preview Stream URL",
                                    "help": "The sub stream, which the Video Panel lists as this channel."},
                    "preview_format": {"type": "string", "label": "Preview Stream Format"},
                    "motion_active": {"type": "boolean", "label": "Motion"},
                    "line_crossing_active": {"type": "boolean", "label": "Line Crossing"},
                    "intrusion_active": {"type": "boolean", "label": "Intrusion"},
                    "tamper_active": {"type": "boolean", "label": "Tamper"},
                    "video_loss": {"type": "boolean", "label": "Video Loss"},
                },
            },
        },
        "commands": {
            "ptz_move": {
                "label": "PTZ Move",
                "params": {
                    "pan": {"type": "integer", "min": -100, "max": 100, "default": 0, "label": "Pan Speed"},
                    "tilt": {"type": "integer", "min": -100, "max": 100, "default": 0, "label": "Tilt Speed"},
                    "zoom": {"type": "integer", "min": -100, "max": 100, "default": 0, "label": "Zoom Speed"},
                    "channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"},
                },
                "help": "Move continuously at these speeds (negative = left/down/wide). Send PTZ Stop to stop.",
            },
            "pt_up": {"label": "Tilt Up", "params": {"channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"}}},
            "pt_down": {"label": "Tilt Down", "params": {"channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"}}},
            "pt_left": {"label": "Pan Left", "params": {"channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"}}},
            "pt_right": {"label": "Pan Right", "params": {"channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"}}},
            "zoom_in": {"label": "Zoom In", "params": {"channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"}}},
            "zoom_out": {"label": "Zoom Out", "params": {"channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"}}},
            "pt_stop": {"label": "PTZ Stop", "params": {"channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"}}},
            "zoom_stop": {"label": "Zoom Stop", "params": {"channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"}}, "help": "Stops pan and tilt too."},
            "preset_recall": {
                "label": "Go To Preset",
                "params": {
                    "preset": {"type": "integer", "min": 1, "max": 300, "required": True, "label": "Preset"},
                    "channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"},
                },
            },
            "preset_save": {
                "label": "Save Preset",
                "params": {
                    "preset": {"type": "integer", "min": 1, "max": 300, "required": True, "label": "Preset"},
                    "channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"},
                },
                "help": "Store the current position in this preset. Presets 33-44 and 92-105 are special functions on Hikvision PTZ and are refused.",
                "confirm": "Overwrite this preset with the current camera position?",
            },
            "pt_home": {"label": "Go To Home", "params": {"channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"}}},
            "set_day_night": {
                "label": "Set Day/Night",
                "params": {
                    "mode": {"type": "enum", "values": ["auto", "day", "night"], "required": True, "label": "Mode"},
                    "channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"},
                },
            },
            "set_motion_detection": {
                "label": "Motion Detection On/Off",
                "params": {
                    "enabled": {"type": "boolean", "required": True, "label": "Enabled"},
                    "channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"},
                },
            },
            "set_line_detection": {
                "label": "Line Crossing On/Off",
                "params": {
                    "enabled": {"type": "boolean", "required": True, "label": "Enabled"},
                    "channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"},
                },
            },
            "set_intrusion_detection": {
                "label": "Intrusion Detection On/Off",
                "params": {
                    "enabled": {"type": "boolean", "required": True, "label": "Enabled"},
                    "channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"},
                },
            },
            "set_privacy_mask": {
                "label": "Privacy Mask On/Off",
                "params": {
                    "enabled": {"type": "boolean", "required": True, "label": "Enabled"},
                    "channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"},
                },
                "help": "Turns the masks already drawn on the camera on or off.",
            },
            "set_alarm_output": {
                "label": "Alarm Output",
                "params": {
                    "output": {"type": "integer", "min": 1, "max": 32, "required": True, "label": "Output"},
                    "state": {"type": "enum", "values": ["on", "off"], "required": True, "label": "State"},
                },
                "help": "Switch an alarm output (relay). Some newer cameras refuse manual outputs.",
            },
            "refresh": {"label": "Refresh", "params": {}, "help": "Read everything again now."},
            "reboot": {
                "label": "Reboot",
                "params": {},
                "confirm": "Reboot the unit? It stops recording and is unreachable for a minute or two.",
            },
        },
        "quick_actions": ["refresh", "pt_stop"],
        "discovery": {
            "hostname": ["^HIKVISION", "^hikvision"],
            "manufacturer_alias": ["hikvision", "hik vision", "hikvision digital technology"],
        },
    }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._client: httpx.AsyncClient | None = None
        self._auth: httpx.Auth | None = None
        self._event_task: asyncio.Task | None = None
        self._channels: list[int] = []
        self._is_recorder = False
        self._holds: dict[tuple[int, str], asyncio.TimerHandle] = {}

    # ── Config ──

    @property
    def _host(self) -> str:
        return str(self.config.get("host", "") or "").strip()

    @property
    def _port(self) -> int:
        return int(self.config.get("port", 80) or 80)

    @property
    def _scheme(self) -> str:
        return "https" if self.config.get("ssl") else "http"

    @property
    def _username(self) -> str:
        return str(self.config.get("username", "") or "")

    @property
    def _password(self) -> str:
        return str(self.config.get("password", "") or "")

    def _channel(self, params: dict[str, Any]) -> int:
        ch = params.get("channel")
        if ch in (None, ""):
            ch = self.config.get("channel", 1) or 1
        return int(ch)

    def _auth_fault(self) -> ConnectionFaultError:
        if not self._username or not self._password:
            return ConnectionFaultError(
                "This unit needs a login and none is entered. Use an account "
                "with operator or administrator rights.",
                code="auth_failed",
            )
        return ConnectionFaultError(
            "The unit refused the login. Hikvision locks an account after a few "
            "wrong tries, so it is not tried again.",
            code="auth_failed",
        )

    # ── Connection lifecycle ──

    async def _create_transport(self, transport_type: str) -> None:
        if not self._host:
            raise ConnectionFaultError("No IP address configured", code="invalid_config")
        if not self._username or not self._password:
            # Never send a login that cannot succeed (account lockout).
            raise self._auth_fault()
        self._auth = httpx.DigestAuth(self._username, self._password)
        self._client = httpx.AsyncClient(
            base_url=f"{self._scheme}://{self._host}:{self._port}",
            verify=bool(self.config.get("verify_ssl", False)),
            timeout=httpx.Timeout(10.0, connect=5.0),
            headers={"Connection": "close"},
        )

    async def _post_connect(self) -> None:
        try:
            await self._read_device_info()
        except ISAPIError as exc:
            if exc.login_refused:
                raise self._auth_fault() from exc
            raise ConnectionError(f"The unit answered with an error: {exc}") from exc
        except httpx.TransportError as exc:
            raise ConnectionError(f"{self._host} is not responding: {exc}") from exc
        log.info(
            f"[{self.device_id}] Connected to Hikvision {self.get_state('model')} "
            f"({self.get_state('device_type')}) at {self._host}:{self._port}, "
            f"firmware {self.get_state('firmware')}"
        )

    async def _initial_sync(self) -> None:
        try:
            await self._read_channels()
            await self._read_settings()
            await self._read_storage()
        except ISAPIError as exc:
            if exc.login_refused:
                raise self._auth_fault() from exc
            raise ConnectionError(f"The unit answered with an error: {exc}") from exc
        except httpx.TransportError as exc:
            raise ConnectionError(f"{self._host} is not responding: {exc}") from exc
        self._start_events()

    def _link_alive(self) -> bool:
        return self._client is not None

    async def _close_session(self) -> None:
        await self._stop_events()
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    async def poll(self) -> None:
        """Read back device info, channel status, settings and storage.

        A transport error propagates so the platform takes the device
        offline; a refused login is the typed auth fault."""
        if self._client is None:
            return
        try:
            await self._read_device_info()
            if self._is_recorder:
                await self._read_channel_status()
            await self._read_settings()
            await self._read_storage()
        except httpx.TransportError as exc:
            raise ConnectionError(f"{self._host} is not responding: {exc}") from exc
        except ISAPIError as exc:
            if exc.login_refused:
                raise ConnectionFaultError(
                    "The unit stopped accepting the login.", code="auth_failed",
                ) from exc
            self.set_state("last_error", str(exc))
        if self._events_wanted() and (self._event_task is None or self._event_task.done()):
            self._start_events()

    # ── HTTP plumbing ──

    async def _request(
        self, method: str, path: str, *, body: str | None = None,
    ) -> httpx.Response:
        client = self._client
        if client is None:
            raise ConnectionError("Not connected")
        kwargs: dict[str, Any] = {"auth": self._auth}
        if body is not None:
            kwargs["content"] = body.encode("utf-8")
            kwargs["headers"] = XML_HEADERS
        resp = await client.request(method, path, **kwargs)
        if resp.status_code == 401:
            raise ISAPIError("The unit refused the login", status=401)
        if resp.status_code >= 400:
            root = _parse_xml(resp.text)
            sub = _find_text(root, "subStatusCode")
            status_string = _find_text(root, "statusString") or resp.reason_phrase
            raise ISAPIError(f"{method} {path}: {resp.status_code} {status_string} {sub}".strip(),
                             status=resp.status_code, sub_status=sub)
        # An ISAPI ResponseStatus with an error code can arrive with HTTP 200.
        if method != "GET" and "ResponseStatus" in resp.text:
            root = _parse_xml(resp.text)
            code = _find_text(root, "statusCode")
            if code and code not in ("1", "7"):  # 1 OK, 7 reboot required
                sub = _find_text(root, "subStatusCode")
                raise ISAPIError(f"{method} {path}: {_find_text(root, 'statusString')} {sub}".strip(),
                                 status=400, sub_status=sub)
        return resp

    async def _get_xml(self, path: str) -> ET.Element | None:
        resp = await self._request("GET", path)
        return _parse_xml(resp.text)

    async def _modify(self, path: str, element: str, value: str) -> None:
        """Read-modify-write one element of a settings document."""
        resp = await self._request("GET", path)
        doc = resp.text
        changed = _set_element(doc, element, value)
        if changed is None:
            raise ISAPIError(f"{path} has no <{element}> element on this unit", status=501)
        await self._request("PUT", path, body=changed)

    # ── Reads ──

    async def _read_device_info(self) -> None:
        root = await self._get_xml(P_DEVICE_INFO)
        if root is None or _local(root.tag) != "DeviceInfo":
            raise ISAPIError("Unexpected reply to deviceInfo", status=502)
        dtype = _find_text(root, "deviceType")
        self.set_state("device_name", _find_text(root, "deviceName"))
        self.set_state("model", _find_text(root, "model"))
        self.set_state("serial_number", _find_text(root, "serialNumber"))
        fw = _find_text(root, "firmwareVersion")
        build = _find_text(root, "firmwareReleasedDate")
        self.set_state("firmware", f"{fw} {build}".strip())
        self.set_state("device_type", dtype)
        self.set_state("mac_address", _find_text(root, "macAddress"))
        upper = dtype.upper()
        self._is_recorder = any(k in upper for k in ("NVR", "DVR", "HVR", "XVR"))
        self.set_state("is_recorder", self._is_recorder)

    async def _read_channels(self) -> None:
        if not self._is_recorder:
            channels = {1: self.get_state("device_name") or "Camera"}
        else:
            channels = {}
            try:
                root = await self._get_xml(P_CHANNELS)
            except ISAPIError as exc:
                if not exc.unsupported:
                    raise
                root = None
            for item in _children_named(root, "InputProxyChannel"):
                try:
                    cid = int(_find_text(item, "id"))
                except ValueError:
                    continue
                channels[cid] = _find_text(item, "name") or f"Camera {cid:02d}"
        for cid in [c for c in self._channels if c not in channels]:
            self.deregister_child("channel", cid)
        for cid, name in sorted(channels.items()):
            urls = self._urls(cid)
            if cid not in self._channels:
                self.register_child("channel", cid, initial_state={
                    "name": name, "connected": True, **urls,
                    "motion_active": False, "line_crossing_active": False,
                    "intrusion_active": False, "tamper_active": False, "video_loss": False,
                })
            else:
                self.set_child_state("channel", cid, "name", name)
                for key, value in urls.items():
                    self.set_child_state("channel", cid, key, value)
        self._channels = sorted(channels)
        self.set_state("channel_count", len(self._channels))
        if self._is_recorder:
            await self._read_channel_status()

    async def _read_channel_status(self) -> None:
        try:
            root = await self._get_xml(P_CHANNEL_STATUS)
        except ISAPIError as exc:
            if exc.unsupported:
                return
            raise
        for item in _children_named(root, "InputProxyChannelStatus"):
            try:
                cid = int(_find_text(item, "id"))
            except ValueError:
                continue
            if cid in self._channels:
                self.set_child_state("channel", cid, "connected", _bool_text(_find_text(item, "online")))

    async def _read_settings(self) -> None:
        """The default channel's image and detection settings. Each one the
        unit does not have is left as it is (a recorder, a camera without
        smart events)."""
        ch = int(self.config.get("channel", 1) or 1)

        async def optional(path: str) -> ET.Element | None:
            try:
                return await self._get_xml(path)
            except ISAPIError as exc:
                if exc.unsupported:
                    return None
                raise

        root = await optional(P_IRCUT.format(ch=ch))
        if root is not None:
            mode = _find_text(root, "IrcutFilterType").lower()
            self.set_state("day_night_mode", mode if mode in DAY_NIGHT_TO_HIK else "unknown")
        for path, key in (
            (P_MOTION, "motion_detection"),
            (P_LINE, "line_detection"),
            (P_FIELD, "intrusion_detection"),
            (P_PRIVACY, "privacy_mask"),
        ):
            root = await optional(path.format(ch=ch))
            if root is not None:
                self.set_state(key, _bool_text(_find_text(root, "enabled")))

    async def _read_storage(self) -> None:
        try:
            root = await self._get_xml(P_HDD)
        except ISAPIError as exc:
            if exc.unsupported:
                return
            raise
        disks = _children_named(root, "hdd")
        if not disks:
            self.set_state("storage_status", "none")
            return
        bad = [s for s in (_find_text(d, "status").lower() for d in disks) if s not in HDD_HEALTHY]
        self.set_state("storage_status", bad[0] if bad else "ok")

    def _urls(self, ch: int) -> dict[str, str]:
        login = ""
        if self.config.get("credentials_in_stream_url"):
            login = f"{quote(self._username, safe='')}:{quote(self._password, safe='')}@"
        rtsp = f"rtsp://{login}{self._host}:{int(self.config.get('rtsp_port', 554) or 554)}"
        web = f"{self._scheme}://{login}{self._host}:{self._port}"
        return {
            "main_stream_url": f"{rtsp}/Streaming/Channels/{ch}01",
            "sub_stream_url": f"{rtsp}/Streaming/Channels/{ch}02",
            "snapshot_url": f"{web}/ISAPI/Streaming/channels/{ch}01/picture",
            "preview_url": f"{rtsp}/Streaming/Channels/{ch}02",
            "preview_format": "rtsp",
        }

    # ── Commands ──

    def _ptz_base(self, ch: int) -> str:
        if self._is_recorder:
            return f"/ISAPI/ContentMgmt/PTZCtrlProxy/channels/{ch}"
        return f"/ISAPI/PTZCtrl/channels/{ch}"

    async def _ptz_continuous(self, ch: int, pan: int, tilt: int, zoom: int) -> None:
        clamp = lambda v: max(-100, min(100, int(v)))  # noqa: E731
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f"<PTZData><pan>{clamp(pan)}</pan><tilt>{clamp(tilt)}</tilt>"
            f"<zoom>{clamp(zoom)}</zoom></PTZData>"
        )
        await self._request("PUT", f"{self._ptz_base(ch)}/continuous", body=body)

    async def send_command(self, command: str, params: dict[str, Any] | None = None) -> Any:
        params = params or {}
        if self._client is None:
            raise ConnectionError(f"[{self.device_id}] Not connected")
        speed = 50
        directions = {
            "pt_up": (0, speed, 0), "pt_down": (0, -speed, 0),
            "pt_left": (-speed, 0, 0), "pt_right": (speed, 0, 0),
            "zoom_in": (0, 0, speed), "zoom_out": (0, 0, -speed),
            "pt_stop": (0, 0, 0), "zoom_stop": (0, 0, 0),
        }
        try:
            if command in directions:
                await self._ptz_continuous(self._channel(params), *directions[command])
                return None
            match command:
                case "ptz_move":
                    await self._ptz_continuous(
                        self._channel(params), int(params.get("pan", 0) or 0),
                        int(params.get("tilt", 0) or 0), int(params.get("zoom", 0) or 0),
                    )
                case "preset_recall":
                    preset = int(params["preset"])
                    await self._request("PUT", f"{self._ptz_base(self._channel(params))}/presets/{preset}/goto")
                case "preset_save":
                    preset = int(params["preset"])
                    if 33 <= preset <= 44 or 92 <= preset <= 105:
                        raise ValueError(f"Preset {preset} is a Hikvision special function; pick another")
                    body = (
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        f"<PTZPreset><id>{preset}</id><presetName>Preset {preset}</presetName></PTZPreset>"
                    )
                    await self._request("PUT", f"{self._ptz_base(self._channel(params))}/presets/{preset}", body=body)
                case "pt_home":
                    await self._request("PUT", f"{self._ptz_base(self._channel(params))}/homeposition/goto")
                case "set_day_night":
                    mode = str(params.get("mode", "auto")).lower()
                    if mode not in DAY_NIGHT_TO_HIK:
                        raise ValueError(f"Unknown day/night mode {mode!r}")
                    ch = self._channel(params)
                    await self._modify(P_IRCUT.format(ch=ch), "IrcutFilterType", DAY_NIGHT_TO_HIK[mode])
                    if ch == int(self.config.get("channel", 1) or 1):
                        self.set_state("day_night_mode", mode)
                case "set_motion_detection":
                    await self._set_enabled(P_MOTION, "motion_detection", params)
                case "set_line_detection":
                    await self._set_enabled(P_LINE, "line_detection", params)
                case "set_intrusion_detection":
                    await self._set_enabled(P_FIELD, "intrusion_detection", params)
                case "set_privacy_mask":
                    await self._set_enabled(P_PRIVACY, "privacy_mask", params)
                case "set_alarm_output":
                    n = int(params["output"])
                    level = "high" if str(params.get("state", "off")).lower() == "on" else "low"
                    body = (
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        f"<IOPortData><outputState>{level}</outputState></IOPortData>"
                    )
                    await self._request("PUT", P_OUTPUT_TRIGGER.format(n=n), body=body)
                case "refresh":
                    await self._read_device_info()
                    await self._read_channels()
                    await self._read_settings()
                    await self._read_storage()
                case "reboot":
                    await self._request("PUT", P_REBOOT)
                    log.info(f"[{self.device_id}] Reboot sent")
                case _:
                    log.warning(f"[{self.device_id}] Unknown command: {command}")
        except ISAPIError as exc:
            if exc.login_refused:
                raise ConnectionFaultError("The unit stopped accepting the login.", code="auth_failed") from exc
            if exc.unsupported:
                raise CommandRefusedError(f"This unit does not support that: {exc}") from exc
            raise CommandRefusedError(f"The unit refused the command: {exc}") from exc
        except httpx.TransportError as exc:
            raise ConnectionError(f"{self._host} is not responding: {exc}") from exc
        return None

    async def _set_enabled(self, path: str, state_key: str, params: dict[str, Any]) -> None:
        enabled = params.get("enabled")
        if isinstance(enabled, str):
            enabled = enabled.strip().lower() in ("true", "1", "on", "yes")
        ch = self._channel(params)
        await self._modify(path.format(ch=ch), "enabled", "true" if enabled else "false")
        if ch == int(self.config.get("channel", 1) or 1):
            self.set_state(state_key, bool(enabled))

    # ── Events ──

    def _events_wanted(self) -> bool:
        return bool(self.config.get("events", True))

    def _start_events(self) -> None:
        if not self._events_wanted():
            self.set_state("events_active", False)
            return
        if self._event_task is None or self._event_task.done():
            spawn = getattr(self, "spawn_task", None)
            if spawn is not None:
                self._event_task = spawn(self._event_loop())
            else:  # OpenAVC before 0.41.0; _stop_events cancels it
                self._event_task = asyncio.create_task(self._event_loop())

    async def _stop_events(self) -> None:
        task, self._event_task = self._event_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        for handle in self._holds.values():
            handle.cancel()
        self._holds.clear()
        self.set_state("events_active", False)

    async def _stop_push(self) -> None:
        await super()._stop_push()
        await self._stop_events()

    async def _event_loop(self) -> None:
        """Keep the alertStream open; reopen it after a drop. A refused login
        on the stream ends the loop (the poll reports the auth fault)."""
        while self._client is not None:
            try:
                await self._read_event_stream()
            except asyncio.CancelledError:
                raise
            except ISAPIError as exc:
                self.set_state("events_active", False)
                if exc.login_refused or exc.unsupported:
                    self.set_state("last_error", f"Event stream: {exc}")
                    return
            except Exception as exc:  # transport drop, read timeout
                log.debug(f"[{self.device_id}] Event stream closed: {exc}")
            self.set_state("events_active", False)
            await asyncio.sleep(EVENT_RETRY_S)

    async def _read_event_stream(self) -> None:
        client = self._client
        if client is None:
            return
        timeout = httpx.Timeout(10.0, connect=5.0, read=60.0)
        async with client.stream("GET", P_ALERT_STREAM, auth=self._auth, timeout=timeout) as resp:
            if resp.status_code == 401:
                raise ISAPIError("The unit refused the login for the event stream", status=401)
            if resp.status_code >= 400:
                raise ISAPIError(f"Event stream: HTTP {resp.status_code}", status=resp.status_code)
            self.set_state("events_active", True)
            buffer = b""
            async for chunk in resp.aiter_bytes():
                buffer += chunk
                last = 0
                for match in _ALERT_RE.finditer(buffer):
                    self._handle_alert(match.group(0))
                    last = match.end()
                if last:
                    buffer = buffer[last:]
                if len(buffer) > MAX_EVENT_BUFFER:
                    # Picture parts: keep only a tail that could hold the
                    # start of the next alert.
                    buffer = buffer[-4096:]

    def _handle_alert(self, raw: bytes) -> None:
        root = _parse_xml(raw.decode("utf-8", errors="replace"))
        if root is None:
            return
        etype = _find_text(root, "eventType").lower()
        estate = _find_text(root, "eventState").lower()
        ch_text = _find_text(root, "channelID") or _find_text(root, "dynChannelID") or "0"
        try:
            ch = int(ch_text)
        except ValueError:
            ch = 0
        active = estate == "active"
        if etype == "io":
            self.set_state("alarm_input_active", active)
            if active:
                port = _find_text(root, "inputIOPortID") or _find_text(root, "dynInputIOPortID")
                self.set_state("last_event", f"alarm_input {port}".strip())
                self.set_state("last_event_channel", 0)
                self._hold(0, "alarm_input_active")
            return
        state_key = EVENT_STATE.get(etype)
        if state_key is None:
            return
        if etype == "videoloss" and not active:
            # The feed's heartbeat (channel 0) or a channel's video back.
            if ch in self._channels:
                self.set_child_state("channel", ch, "video_loss", False)
            return
        if ch not in self._channels:
            return
        self.set_child_state("channel", ch, state_key, active)
        if active:
            self.set_state("last_event", EVENT_LABEL.get(etype, etype))
            self.set_state("last_event_channel", ch)
            if etype != "videoloss":
                self._hold(ch, state_key)
        self._update_motion_any()

    def _hold(self, ch: int, state_key: str) -> None:
        """Keep an event active until it has not repeated for event_hold."""
        key = (ch, state_key)
        old = self._holds.pop(key, None)
        if old is not None:
            old.cancel()
        hold = float(self.config.get("event_hold", 5) or 5)
        loop = asyncio.get_running_loop()
        self._holds[key] = loop.call_later(hold, self._release, ch, state_key)

    def _release(self, ch: int, state_key: str) -> None:
        self._holds.pop((ch, state_key), None)
        if ch == 0:
            self.set_state(state_key, False)
            return
        if ch in self._channels:
            self.set_child_state("channel", ch, state_key, False)
        self._update_motion_any()

    def _update_motion_any(self) -> None:
        self.set_state("motion_active", any(k[1] == "motion_active" and k[0] for k in self._holds))


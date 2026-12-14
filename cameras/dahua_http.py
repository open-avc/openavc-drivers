"""
OpenAVC Dahua camera and NVR driver (HTTP API / CGI).

Controls Dahua IP cameras and NVR/XVR recorders (and OEM units on Dahua
firmware) over the Dahua HTTP API, the CGI interface every current unit
serves on its web port.

What it does
    * Reads the device information (model, serial, firmware, name).
    * On a recorder lists every camera channel as a child entity, with its
      name, online status and stream addresses; a camera is one channel.
    * PTZ: pan/tilt/zoom moves, stop, presets (go to / save).
    * Day/night, motion detection, line crossing and intrusion rules, and
      the privacy mask on/off (configManager setConfig: only the keys given
      change).
    * Alarm outputs on and off, and a reboot that asks first.
    * Events: eventManager attach is kept open, so motion, line crossing,
      intrusion, tampering, video loss and alarm inputs arrive at once.
    * Storage health (hard disk / SD card state).

Protocol
    HTTP/1.1, port 80 by default, HTTP Digest (RFC 2617, MD5).
    Replies are plain text, one ``key=value`` per line
    (``table.MotionDetect[0].Enable=true``). A write answers ``OK``; a
    refused one answers ``Error`` (often with HTTP 200 or 400), reported as
    not supported by this unit. Config index i is the channel minus one.
    Events: GET /cgi-bin/eventManager.cgi?action=attach&codes=[All]&heartbeat=5
    is held open as multipart/x-mixed-replace; each text part is
    ``Code=<code>;action=Start|Stop|Pulse;index=<channel-1>[;data={...}]``,
    with ``Heartbeat`` every 5 seconds. Start/Stop events end on Stop (with a
    safety end after 10 minutes); Pulse events are held for Event Hold Time.

Not tested on hardware
    Written from Dahua's HTTP API for IPC & NVR documents (V1.40 to V2.95)
    and public integrations. No reply has been captured from a real unit
    yet: every format is UNVERIFIED until it is. PTZ Move uses the
    ``Continuously`` code of newer firmware (UNVERIFIED); the four direction
    commands use the long-standing Up/Down/Left/Right codes.

Never sent
    Anything that changes users, passwords, network settings or firmware, or
    a factory reset. A refused login is not retried: Dahua locks an account
    after a few wrong tries, so it stops at once with auth_failed.

Reference
    Dahua HTTP API for IPC & NVR (Dahua Technology, partner portal).
"""

from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import quote

import httpx

from openavc.drivers.base import BaseDriver, ConnectionFaultError
from openavc.utils.logger import get_logger

try:
    from openavc.drivers.base import CommandRefusedError
except ImportError:  # OpenAVC before 0.37.1
    CommandRefusedError = RuntimeError  # type: ignore[misc,assignment]

log = get_logger(__name__)

# ── CGI paths ──

CGI_MAGICBOX = "/cgi-bin/magicBox.cgi"
CGI_CONFIG = "/cgi-bin/configManager.cgi"
CGI_PTZ = "/cgi-bin/ptz.cgi"
CGI_STORAGE = "/cgi-bin/storageDevice.cgi"
CGI_CAMERA_STATE = "/cgi-bin/LogicDeviceManager.cgi"
CGI_EVENTS = "/cgi-bin/eventManager.cgi"

# Dahua VideoInDayNight Mode <-> our day/night modes.
DAY_NIGHT_TO_DAHUA = {"auto": "Brightness", "day": "Color", "night": "BlackWhite"}
DAHUA_TO_DAY_NIGHT = {v.lower(): k for k, v in DAY_NIGHT_TO_DAHUA.items()}

# eventManager Code -> the child state it drives.
EVENT_STATE = {
    "videomotion": "motion_active",
    "smartmotionhuman": "motion_active",
    "smartmotionvehicle": "motion_active",
    "crosslinedetection": "line_crossing_active",
    "crossregiondetection": "intrusion_active",
    "videoblind": "tamper_active",
    "scenechange": "tamper_active",
    "videoloss": "video_loss",
}
EVENT_LABEL = {
    "videomotion": "motion",
    "smartmotionhuman": "motion_human",
    "smartmotionvehicle": "motion_vehicle",
    "crosslinedetection": "line_crossing",
    "crossregiondetection": "intrusion",
    "videoblind": "tamper",
    "scenechange": "tamper",
    "videoloss": "video_loss",
    "alarmlocal": "alarm_input",
}

EVENT_RETRY_S = 10.0
START_SAFETY_S = 600.0
MAX_EVENT_BUFFER = 64 * 1024
_EVENT_RE = re.compile(r"Code=(\w+);action=(\w+);index=(\d+)(?=\D)")


class DahuaError(Exception):
    """A request the unit answered with an error."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status

    @property
    def login_refused(self) -> bool:
        return self.status == 401

    @property
    def unsupported(self) -> bool:
        return self.status in (400, 403, 404, 405, 501, 200)


def parse_kv(text: str) -> dict[str, str]:
    """``key=value`` lines into a dict; other lines are ignored."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if "=" in line:
            key, _, value = line.partition("=")
            out[key.strip()] = value.strip()
    return out


def _bool(value: str | None) -> bool:
    return str(value or "").strip().lower() == "true"


class DahuaHTTPDriver(BaseDriver):
    """Dahua IP camera or NVR/XVR over the HTTP API (Digest + key=value text)."""

    DRIVER_INFO = {
        "id": "dahua_http",
        "name": "Dahua Camera / NVR (HTTP API)",
        "manufacturer": "Dahua",
        "category": "camera",
        "version": "0.1.2",
        "min_platform_version": "0.37.0",
        "author": "Gorse Labs",
        "description": (
            "Controls Dahua IP cameras and NVR/XVR recorders over the Dahua HTTP "
            "API: device information, recorder channels, PTZ and presets, "
            "day/night, motion, line crossing and intrusion rules, privacy mask, "
            "alarm outputs, storage health and live events from eventManager."
        ),
        "source_url": "https://depp.dahuasecurity.com/",
        "tags": ["camera", "nvr", "cctv", "ptz", "surveillance"],
        "verified": False,
        "simulated": True,
        "protocols": ["http"],
        "ports": [80, 443, 554],
        "transport": "http",
        "compatible_models": [
            {
                "manufacturer": "Dahua",
                "models": [
                    "IPC-HDW / IPC-HFW / IPC-HDBW series IP cameras",
                    "SD series PTZ cameras",
                    "NVR / XVR series recorders",
                ],
                "confidence": "untested",
            },
        ],
        "help": {
            "overview": (
                "Controls a Dahua IP camera or NVR/XVR over the Dahua HTTP API. "
                "On a recorder each camera channel appears as a child with its "
                "stream addresses and online status. Motion, line crossing, "
                "intrusion, tamper, video loss and alarm inputs arrive at once "
                "from the event stream.\n\n"
                "Not yet tested on a real unit: report anything that does not "
                "match your camera."
            ),
            "setup": (
                "1. Enter the camera's or recorder's IP address.\n"
                "2. Use an account with operator or administrator rights "
                "(Setting > System > Account).\n"
                "3. Leave the HTTP port at 80 unless it was changed.\n"
                "4. Dahua locks an account after a few wrong passwords; the "
                "driver stops at the first refusal."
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
            "ptz_speed": 4,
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
            "ptz_speed": {
                "type": "integer",
                "label": "PTZ Speed",
                "default": 4,
                "min": 1,
                "max": 8,
                "advanced": True,
                "help": "Speed of the Pan/Tilt/Zoom direction commands, 1 (slow) to 8 (fast).",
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
                "help": "How long a one-shot (Pulse) event stays active. Events with a start and a stop follow the unit.",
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
            "is_recorder": {"type": "boolean", "label": "Recorder"},
            "channel_count": {"type": "integer", "label": "Channels"},
            "day_night_mode": {"type": "enum", "label": "Day/Night",
                               "values": ["auto", "day", "night", "unknown"]},
            "motion_detection": {"type": "boolean", "label": "Motion Detection"},
            "line_detection": {"type": "boolean", "label": "Line Crossing Rules"},
            "intrusion_detection": {"type": "boolean", "label": "Intrusion Rules"},
            "privacy_mask": {"type": "boolean", "label": "Privacy Mask"},
            "storage_status": {"type": "string", "label": "Storage",
                               "help": "ok, none (no disk), or the first unhealthy disk's state."},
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
            "pt_drive": {
                "label": "PTZ Move",
                "params": {
                    "pan": {"type": "integer", "min": -8, "max": 8, "default": 0, "label": "Pan Speed"},
                    "tilt": {"type": "integer", "min": -8, "max": 8, "default": 0, "label": "Tilt Speed"},
                    "zoom": {"type": "integer", "min": -8, "max": 8, "default": 0, "label": "Zoom Speed"},
                    "channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"},
                },
                "help": "Move continuously at these speeds (negative = left/down/wide). Send PTZ Stop to stop. Needs newer firmware.",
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
                "help": "Store the current position in this preset.",
                "confirm": "Overwrite this preset with the current camera position?",
            },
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
                "help": "Turns every line crossing (tripwire) rule on the channel on or off.",
            },
            "set_intrusion_detection": {
                "label": "Intrusion Detection On/Off",
                "params": {
                    "enabled": {"type": "boolean", "required": True, "label": "Enabled"},
                    "channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"},
                },
                "help": "Turns every intrusion (region) rule on the channel on or off.",
            },
            "set_privacy_mask": {
                "label": "Privacy Mask On/Off",
                "params": {
                    "enabled": {"type": "boolean", "required": True, "label": "Enabled"},
                    "channel": {"type": "integer", "min": 1, "max": 256, "label": "Channel"},
                },
                "help": "Turns the first privacy mask area already drawn on the camera on or off.",
            },
            "set_alarm_output": {
                "label": "Alarm Output",
                "params": {
                    "output": {"type": "integer", "min": 1, "max": 32, "required": True, "label": "Output"},
                    "state": {"type": "enum", "values": ["on", "off"], "required": True, "label": "State"},
                },
                "help": "On forces the output on; off hands it back to the unit's own alarm rules.",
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
            "manufacturer_alias": ["dahua", "dahua technology", "zhejiang dahua"],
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
        self._ptz_code: dict[int, str] = {}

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

    @property
    def _default_channel(self) -> int:
        return int(self.config.get("channel", 1) or 1)

    def _channel(self, params: dict[str, Any]) -> int:
        ch = params.get("channel")
        return self._default_channel if ch in (None, "") else int(ch)

    def _auth_fault(self) -> ConnectionFaultError:
        if not self._username or not self._password:
            return ConnectionFaultError(
                "This unit needs a login and none is entered. Use an account "
                "with operator or administrator rights.",
                code="auth_failed",
            )
        return ConnectionFaultError(
            "The unit refused the login. Dahua locks an account after a few "
            "wrong tries, so it is not tried again.",
            code="auth_failed",
        )

    # ── Connection lifecycle ──

    async def _create_transport(self, transport_type: str) -> None:
        if not self._host:
            raise ConnectionFaultError("No IP address configured", code="invalid_config")
        if not self._username or not self._password:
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
        except DahuaError as exc:
            if exc.login_refused:
                raise self._auth_fault() from exc
            raise ConnectionError(f"The unit answered with an error: {exc}") from exc
        except httpx.TransportError as exc:
            raise ConnectionError(f"{self._host} is not responding: {exc}") from exc
        log.info(
            f"[{self.device_id}] Connected to Dahua {self.get_state('model')} at "
            f"{self._host}:{self._port}, firmware {self.get_state('firmware')}"
        )

    async def _initial_sync(self) -> None:
        try:
            await self._read_channels()
            await self._read_settings()
            await self._read_storage()
        except DahuaError as exc:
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
        except DahuaError as exc:
            if exc.login_refused:
                raise ConnectionFaultError(
                    "The unit stopped accepting the login.", code="auth_failed",
                ) from exc
            self.set_state("last_error", str(exc))
        if self._events_wanted() and (self._event_task is None or self._event_task.done()):
            self._start_events()

    # ── HTTP plumbing ──

    async def _get(self, path: str, params: list[tuple[str, str]] | None = None) -> str:
        """One authenticated GET (every Dahua CGI call is a GET). Query
        values are sent as Dahua expects them: brackets unescaped."""
        client = self._client
        if client is None:
            raise ConnectionError("Not connected")
        query = "&".join(f"{k}={quote(str(v), safe='[]-_.,:')}" for k, v in (params or []))
        url = f"{path}?{query}" if query else path
        resp = await client.get(url, auth=self._auth)
        if resp.status_code == 401:
            raise DahuaError("The unit refused the login", status=401)
        text = resp.text.strip()
        if resp.status_code >= 400:
            raise DahuaError(f"{url}: HTTP {resp.status_code} {text[:80]}", status=resp.status_code)
        if text.startswith("Error"):
            raise DahuaError(f"{url}: {text[:80]}", status=200)
        return resp.text

    async def _kv(self, path: str, params: list[tuple[str, str]]) -> dict[str, str]:
        return parse_kv(await self._get(path, params))

    async def _get_config(self, name: str) -> dict[str, str] | None:
        """A configManager table, or None when the unit has no such table."""
        try:
            return await self._kv(CGI_CONFIG, [("action", "getConfig"), ("name", name)])
        except DahuaError as exc:
            if exc.unsupported:
                return None
            raise

    async def _set_config(self, values: dict[str, str]) -> None:
        params = [("action", "setConfig")] + [(k, v) for k, v in values.items()]
        await self._get(CGI_CONFIG, params)

    # ── Reads ──

    async def _read_device_info(self) -> None:
        info = await self._kv(CGI_MAGICBOX, [("action", "getSystemInfo")])
        if not info:
            raise DahuaError("Unexpected reply to getSystemInfo", status=502)
        model = info.get("deviceType", "")
        self.set_state("model", model)
        self.set_state("serial_number", info.get("serialNumber", ""))
        try:
            sw = await self._kv(CGI_MAGICBOX, [("action", "getSoftwareVersion")])
            self.set_state("firmware", sw.get("version", ""))
        except DahuaError as exc:
            if not exc.unsupported:
                raise
        try:
            name = await self._kv(CGI_MAGICBOX, [("action", "getMachineName")])
            self.set_state("device_name", name.get("name", ""))
        except DahuaError as exc:
            if not exc.unsupported:
                raise
        upper = model.upper()
        self._is_recorder = any(k in upper for k in ("NVR", "XVR", "DVR", "HCVR"))
        self.set_state("is_recorder", self._is_recorder)

    async def _read_channels(self) -> None:
        channels: dict[int, str] = {}
        titles = await self._get_config("ChannelTitle") or {}
        for key, value in titles.items():
            m = re.fullmatch(r"table\.ChannelTitle\[(\d+)\]\.Name", key)
            if m:
                channels[int(m.group(1)) + 1] = value
        if not self._is_recorder:
            channels = {1: channels.get(1) or self.get_state("device_name") or "Camera"}
        for cid in [c for c in self._channels if c not in channels]:
            self.deregister_child("channel", cid)
        for cid, name in sorted(channels.items()):
            urls = self._urls(cid)
            if cid not in self._channels:
                self.register_child("channel", cid, initial_state={
                    "name": name or f"Channel {cid}", "connected": True, **urls,
                    "motion_active": False, "line_crossing_active": False,
                    "intrusion_active": False, "tamper_active": False, "video_loss": False,
                })
            else:
                self.set_child_state("channel", cid, "name", name or f"Channel {cid}")
                for key, value in urls.items():
                    self.set_child_state("channel", cid, key, value)
        self._channels = sorted(channels)
        self.set_state("channel_count", len(self._channels))
        if self._is_recorder:
            await self._read_channel_status()

    async def _read_channel_status(self) -> None:
        try:
            states = await self._kv(CGI_CAMERA_STATE, [("action", "getCameraState"), ("uniqueChannels[0]", "-1")])
        except DahuaError as exc:
            if exc.unsupported:
                return
            raise
        index: dict[str, int] = {}
        for key, value in states.items():
            m = re.fullmatch(r"states\[(\d+)\]\.channel", key)
            if m:
                try:
                    index[m.group(1)] = int(value) + 1
                except ValueError:
                    pass
        for n, cid in index.items():
            if cid in self._channels:
                conn = states.get(f"states[{n}].connectionState", "")
                self.set_child_state("channel", cid, "connected", conn.lower() == "connected")

    async def _read_settings(self) -> None:
        i = self._default_channel - 1
        dn = await self._get_config("VideoInDayNight")
        if dn is not None:
            mode = dn.get(f"table.VideoInDayNight[{i}][0].Mode", "").lower()
            self.set_state("day_night_mode", DAHUA_TO_DAY_NIGHT.get(mode, "unknown"))
        md = await self._get_config("MotionDetect")
        if md is not None and f"table.MotionDetect[{i}].Enable" in md:
            self.set_state("motion_detection", _bool(md.get(f"table.MotionDetect[{i}].Enable")))
        rules = await self._get_config("VideoAnalyseRule")
        if rules is not None:
            for kind, key in (("CrossLineDetection", "line_detection"), ("CrossRegionDetection", "intrusion_detection")):
                found = self._rules(rules, i, kind)
                if found:
                    self.set_state(key, any(_bool(rules.get(f"table.VideoAnalyseRule[{i}][{n}].Enable")) for n in found))
        widget = await self._get_config("VideoWidget")
        if widget is not None and f"table.VideoWidget[{i}].Covers[0].EncodeBlend" in widget:
            self.set_state("privacy_mask", _bool(widget.get(f"table.VideoWidget[{i}].Covers[0].EncodeBlend")))

    @staticmethod
    def _rules(table: dict[str, str], i: int, kind: str) -> list[int]:
        """Rule numbers on config index ``i`` whose Type is ``kind``."""
        out = []
        for key, value in table.items():
            m = re.fullmatch(rf"table\.VideoAnalyseRule\[{i}\]\[(\d+)\]\.Type", key)
            if m and value == kind:
                out.append(int(m.group(1)))
        return sorted(out)

    async def _read_storage(self) -> None:
        try:
            info = await self._kv(CGI_STORAGE, [("action", "getDeviceAllInfo")])
        except DahuaError as exc:
            if exc.unsupported:
                return
            raise
        disk_states = [v for k, v in info.items() if re.fullmatch(r"list\.info\[\d+\]\.State", k)]
        if not disk_states:
            self.set_state("storage_status", "none")
            return
        errors = [k for k, v in info.items() if k.endswith(".IsError") and _bool(v)]
        bad = [s for s in disk_states if s.lower() != "success"]
        if bad:
            self.set_state("storage_status", bad[0].lower())
        elif errors:
            self.set_state("storage_status", "error")
        else:
            self.set_state("storage_status", "ok")

    def _urls(self, ch: int) -> dict[str, str]:
        login = ""
        if self.config.get("credentials_in_stream_url"):
            login = f"{quote(self._username, safe='')}:{quote(self._password, safe='')}@"
        rtsp = f"rtsp://{login}{self._host}:{int(self.config.get('rtsp_port', 554) or 554)}"
        web = f"{self._scheme}://{login}{self._host}:{self._port}"
        return {
            "main_stream_url": f"{rtsp}/cam/realmonitor?channel={ch}&subtype=0",
            "sub_stream_url": f"{rtsp}/cam/realmonitor?channel={ch}&subtype=1",
            "snapshot_url": f"{web}/cgi-bin/snapshot.cgi?channel={ch}",
            "preview_url": f"{rtsp}/cam/realmonitor?channel={ch}&subtype=1",
            "preview_format": "rtsp",
        }

    # ── Commands ──

    async def _ptz(self, action: str, ch: int, code: str, arg1: int = 0, arg2: int = 0, arg3: int = 0) -> None:
        await self._get(CGI_PTZ, [
            ("action", action), ("channel", str(ch)), ("code", code),
            ("arg1", str(arg1)), ("arg2", str(arg2)), ("arg3", str(arg3)),
        ])

    async def _ptz_stop(self, ch: int) -> None:
        code = self._ptz_code.pop(ch, "Up")
        if code == "Continuously":
            await self._ptz("start", ch, "Continuously", 0, 0, 0)
            return
        await self._ptz("stop", ch, code, 0, 0, 0)

    async def send_command(self, command: str, params: dict[str, Any] | None = None) -> Any:
        params = params or {}
        if self._client is None:
            raise ConnectionError(f"[{self.device_id}] Not connected")
        speed = max(1, min(8, int(self.config.get("ptz_speed", 4) or 4)))
        directions = {
            "pt_up": "Up", "pt_down": "Down", "pt_left": "Left", "pt_right": "Right",
            "zoom_in": "ZoomTele", "zoom_out": "ZoomWide",
        }
        try:
            if command in directions:
                ch = self._channel(params)
                code = directions[command]
                await self._ptz("start", ch, code, 0, speed, 0)
                self._ptz_code[ch] = code
                return None
            match command:
                case "pt_stop" | "zoom_stop":
                    await self._ptz_stop(self._channel(params))
                case "pt_drive":
                    ch = self._channel(params)
                    clamp = lambda v: max(-8, min(8, int(v or 0)))  # noqa: E731
                    # UNVERIFIED: the Continuously code of newer firmware.
                    await self._ptz("start", ch, "Continuously", clamp(params.get("pan")),
                                    clamp(params.get("tilt")), clamp(params.get("zoom")))
                    self._ptz_code[ch] = "Continuously"
                case "preset_recall":
                    await self._ptz("start", self._channel(params), "GotoPreset", 0, int(params["preset"]), 0)
                case "preset_save":
                    await self._ptz("start", self._channel(params), "SetPreset", 0, int(params["preset"]), 0)
                case "set_day_night":
                    mode = str(params.get("mode", "auto")).lower()
                    if mode not in DAY_NIGHT_TO_DAHUA:
                        raise ValueError(f"Unknown day/night mode {mode!r}")
                    ch = self._channel(params)
                    await self._set_config({f"VideoInDayNight[{ch - 1}][0].Mode": DAY_NIGHT_TO_DAHUA[mode]})
                    if ch == self._default_channel:
                        self.set_state("day_night_mode", mode)
                case "set_motion_detection":
                    ch, on = self._channel(params), self._enabled(params)
                    await self._set_config({f"MotionDetect[{ch - 1}].Enable": on})
                    if ch == self._default_channel:
                        self.set_state("motion_detection", on == "true")
                case "set_line_detection":
                    await self._set_rules(params, "CrossLineDetection", "line_detection")
                case "set_intrusion_detection":
                    await self._set_rules(params, "CrossRegionDetection", "intrusion_detection")
                case "set_privacy_mask":
                    ch, on = self._channel(params), self._enabled(params)
                    await self._set_config({
                        f"VideoWidget[{ch - 1}].Covers[0].EncodeBlend": on,
                        f"VideoWidget[{ch - 1}].Covers[0].PreviewBlend": on,
                    })
                    if ch == self._default_channel:
                        self.set_state("privacy_mask", on == "true")
                case "set_alarm_output":
                    n = int(params["output"])
                    mode = "1" if str(params.get("state", "off")).lower() == "on" else "0"
                    await self._set_config({f"AlarmOut[{n - 1}].Mode": mode})
                case "refresh":
                    await self._read_device_info()
                    await self._read_channels()
                    await self._read_settings()
                    await self._read_storage()
                case "reboot":
                    await self._get(CGI_MAGICBOX, [("action", "reboot")])
                    log.info(f"[{self.device_id}] Reboot sent")
                case _:
                    log.warning(f"[{self.device_id}] Unknown command: {command}")
        except DahuaError as exc:
            if exc.login_refused:
                raise ConnectionFaultError("The unit stopped accepting the login.", code="auth_failed") from exc
            raise CommandRefusedError(f"The unit refused the command (not supported by this unit?): {exc}") from exc
        except httpx.TransportError as exc:
            raise ConnectionError(f"{self._host} is not responding: {exc}") from exc
        return None

    @staticmethod
    def _enabled(params: dict[str, Any]) -> str:
        value = params.get("enabled")
        if isinstance(value, str):
            value = value.strip().lower() in ("true", "1", "on", "yes")
        return "true" if value else "false"

    async def _set_rules(self, params: dict[str, Any], kind: str, state_key: str) -> None:
        ch, on = self._channel(params), self._enabled(params)
        rules = await self._get_config("VideoAnalyseRule") or {}
        numbers = self._rules(rules, ch - 1, kind)
        if not numbers:
            raise CommandRefusedError(f"There is no {kind} rule on channel {ch}; draw one on the unit first.")
        await self._set_config({f"VideoAnalyseRule[{ch - 1}][{n}].Enable": on for n in numbers})
        if ch == self._default_channel:
            self.set_state(state_key, on == "true")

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
        while self._client is not None:
            try:
                await self._read_event_stream()
            except asyncio.CancelledError:
                raise
            except DahuaError as exc:
                self.set_state("events_active", False)
                if exc.login_refused or exc.status in (403, 404, 501):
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
        url = f"{CGI_EVENTS}?action=attach&codes=[All]&heartbeat=5"
        timeout = httpx.Timeout(10.0, connect=5.0, read=30.0)
        async with client.stream("GET", url, auth=self._auth, timeout=timeout) as resp:
            if resp.status_code == 401:
                raise DahuaError("The unit refused the login for the event stream", status=401)
            if resp.status_code >= 400:
                raise DahuaError(f"Event stream: HTTP {resp.status_code}", status=resp.status_code)
            self.set_state("events_active", True)
            buffer = ""
            async for chunk in resp.aiter_text():
                buffer += chunk
                last = 0
                for match in _EVENT_RE.finditer(buffer):
                    self._handle_event(match.group(1), match.group(2), int(match.group(3)))
                    last = match.end()
                if last:
                    buffer = buffer[last:]
                if len(buffer) > MAX_EVENT_BUFFER:
                    buffer = buffer[-1024:]

    def _handle_event(self, code: str, action: str, index: int) -> None:
        lc, act = code.lower(), action.lower()
        active = act in ("start", "pulse")
        hold = float(self.config.get("event_hold", 5) or 5) if act == "pulse" else START_SAFETY_S
        if lc == "alarmlocal":
            self.set_state("alarm_input_active", active)
            if active:
                self.set_state("last_event", f"alarm_input {index + 1}")
                self.set_state("last_event_channel", 0)
                self._hold(0, "alarm_input_active", hold)
            else:
                self._cancel_hold(0, "alarm_input_active")
            return
        state_key = EVENT_STATE.get(lc)
        ch = index + 1
        if state_key is None or ch not in self._channels:
            return
        self.set_child_state("channel", ch, state_key, active)
        if active:
            self.set_state("last_event", EVENT_LABEL.get(lc, lc))
            self.set_state("last_event_channel", ch)
            self._hold(ch, state_key, hold)
        else:
            self._cancel_hold(ch, state_key)
        self._update_motion_any()

    def _hold(self, ch: int, state_key: str, seconds: float) -> None:
        self._cancel_hold(ch, state_key)
        loop = asyncio.get_running_loop()
        self._holds[(ch, state_key)] = loop.call_later(seconds, self._release, ch, state_key)

    def _cancel_hold(self, ch: int, state_key: str) -> None:
        old = self._holds.pop((ch, state_key), None)
        if old is not None:
            old.cancel()

    def _release(self, ch: int, state_key: str) -> None:
        self._holds.pop((ch, state_key), None)
        if ch == 0:
            self.set_state(state_key, False)
            return
        if ch in self._channels:
            self.set_child_state("channel", ch, state_key, False)
        self._update_motion_any()

    def _update_motion_any(self) -> None:
        self.set_state("motion_active", any(k[1] == "motion_active" for k in self._holds))

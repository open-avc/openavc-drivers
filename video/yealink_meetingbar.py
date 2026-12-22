"""Control one Yealink MeetingBar over its LAN connection.

Python coordinates a Socket prompt or rotating HTTPS tokens, matches
replies, checks mute around a single button press and schedules independent
motion stops. Both APIs require polling. Use the bar's own readings for
call state, audio and camera position.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time

import httpx
from openavc.drivers.base import BaseDriver, ConnectionFaultError

try:
    from openavc.drivers.base import CommandRefusedError
except ImportError:  # OpenAVC before 0.37.1
    CommandRefusedError = RuntimeError


class Refused(CommandRefusedError):
    """A reply that cannot supply the requested value."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


_ERRORS = {
    10002: "This device or mode does not support the operation. For A25 and A30 use Socket on port 6024.",
    10003: "Check the parameter values for this model.",
    10004: "The device is busy. Try again after the meeting.",
    10006: "MeetingBar denied permission.",
    10012: "This operation is unavailable in the current meeting mode.",
    10010: "MeetingBar has too many requests in progress.",
}
_LOGIN_ERROR = (
    "Check the MeetingBar password. HTTPS uses the admin password. Socket uses the Central Control password."
)
_SESSION_ERRORS = (10008, 10009)
_PREFIX = "/centralcontrol/"
_AXES = {"x": "pan", "y": "tilt", "z": "zoom"}
_API = {
    "get_position": ("GET", "camera/position", "camera get position"),
    "get_mute": ("GET", "audio/mic-mute", "audio get mic-mute"),
    "mute": ("POST", "button", "button"),
    "camera_move": ("POST", "camera/move", "camera move"),
    "camera_zoom": ("POST", "camera/zoom", "camera zoom"),
    "set_position": ("POST", "camera/position", "camera set position"),
    "recall_preset": ("POST", "camera/preset/recall", "camera recall preset"),
    "save_preset": ("POST", "camera/preset", "camera set preset"),
    "set_camera_mode": ("POST", "camera/ai-mode", "camera set ai-mode"),
    "get_version": ("GET", "system/version", "system get version"),
    "get_status": ("GET", "system/status", "system get status"),
    "get_call_state": ("GET", "system/call-state", "call get state"),
    "get_devices": ("GET", "system/devices", "system get devices"),
    "get_uptime": ("GET", "system/uptime", "system get uptime"),
    "get_cpu": ("GET", "system/cpu-info", "system get cpu-info"),
    "get_memory": ("GET", "system/memory-info", "system get memory-info"),
    "get_alerts": ("GET", "diagnostics/alert", "diagnostics get alert"),
    "get_volume": ("GET", "audio/volume", "audio get volume"),
    "get_audio_sources": ("GET", "audio/source-info", "audio get source-info"),
    "get_cameras": ("GET", "camera/list", "camera get list"),
    "get_camera_info": ("GET", "camera/detail", "camera get detail"),
    "get_platform": ("GET", "meeting-platform/current-mode", "meeting-platform get current-mode"),
    "get_platforms": ("GET", "meeting-platform/mode-list", "meeting-platform get mode-list"),
    "get_apps": ("GET", "app/info", "app info"),
    "get_foreground": ("GET", "app/foreground", "app get foreground"),
    "get_interfaces": ("GET", "phiysical-interface/list", "phiysical-interface get list"),
    "set_status": ("POST", "system/status", "system set status"),
    "set_volume": ("POST", "audio/volume", "audio set volume"),
    "set_audio_input": ("POST", "audio/input-source", "audio set input-source"),
    "set_audio_output": ("POST", "audio/output-source", "audio set output-source"),
    "set_bluetooth": ("POST", "bluetooth", "bluetooth set"),
    "set_platform": ("POST", "meeting-platform", "meeting-platform set"),
    "start_app": ("POST", "app/start", "app start"),
    "set_interface": ("POST", "phiysical-interface/enable", "phiysical-interface set enable"),
}


def _text(value):
    return str(value or "").strip()


def _number(value):
    try:
        if not isinstance(value, bool) and math.isfinite(float(value)):
            return float(value)
    except (ValueError, TypeError, OverflowError):
        pass
    raise Refused("Enter a finite number.")


def _integer(value, low, high):
    number = _number(value)
    if not number.is_integer() or not low <= number <= high:
        raise Refused(f"Enter a whole number from {low} to {high}.")
    return int(number)


def _switch(value):
    word = str(value).strip().lower()
    if word in ("on", "true", "1"):
        return "on"
    if word in ("off", "false", "0"):
        return "off"
    raise Refused("Choose on or off.")


def _rejection(data, status):
    code = str(data.get("error-code", ""))
    number = int(code) if re.fullmatch(r"[0-9]{1,8}", code) else None
    reason = _ERRORS.get(number, "MeetingBar refused the request.")
    return Refused(f"{reason} (Code {number or status})", number)


def _check_api_error(body, status):
    # A permission denial must not turn into a second attempt at a write.
    for part in (body.get("data"), body):
        if isinstance(part, dict) and "error-code" in part:
            raise _rejection(part, status)


def _response_body(response):
    body = response.json_data
    if isinstance(body, dict):
        _check_api_error(body, response.status_code)
    if response.status_code == 401:
        raise Refused(_LOGIN_ERROR, 10009)
    if response.status_code == 403:
        raise Refused(_ERRORS[10006], 10006)
    if not isinstance(body, dict):
        raise Refused(
            f"Expected a MeetingBar response. Check the service port (HTTP {response.status_code})."
        )
    return body


def _payload(response):
    body = _response_body(response)
    data = body.get("data", {})
    if not isinstance(data, dict):
        raise Refused("Unexpected MeetingBar response data.")
    if not response.ok or str(body.get("status")).strip() != "200":
        raise _rejection(data, body.get("status", response.status_code))
    return data


def _bare_ack(response):
    # Some write acknowledgements contain a trailing comma. Accept only this exact shape.
    if response.status_code != 200 or response.json_data is not None:
        return False
    return re.fullmatch(r'\s*\{\s*"status"\s*:\s*200\s*,\s*\}\s*', response.text) is not None


def _connection_fault(exc):
    # A meeting or request limit can clear without editing the project.
    if exc.code in (10004, 10010):
        return ConnectionFaultError(str(exc), code="connection_refused")
    if exc.code == 10006:
        return ConnectionFaultError(str(exc), code="auth_failed")
    return ConnectionFaultError(
        f"Check the MeetingBar central control service. {exc}",
        code="invalid_config",
    )


def _confirm_write(command, sent, reply):
    # A stale move and its stop share the same verb.
    for key, expected in sent.items():
        actual = reply.get(key)
        if isinstance(expected, str):
            actual = _text(actual)
        if isinstance(actual, bool) or actual != expected:
            raise Refused(f"MeetingBar did not confirm {command} ({key}).")


def _socket_result(line, command):
    prefix, opening, payload = line.partition("{")
    if " ".join(prefix.split()) != command or not opening:
        raise Refused(f"MeetingBar did not confirm {command}.")
    try:
        data = json.loads(opening + payload)
    except ValueError as exc:
        raise Refused(f"Unreadable response to {command}.") from exc
    _check_api_error(data, "Socket")
    return data


def _password(config):
    password = config.get("password")
    if not isinstance(password, str) or not re.fullmatch(r"[^\r\n]+", password):
        raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed")
    return password


def _token_value(data):
    token = data.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token.strip()):
        raise ConnectionFaultError("MeetingBar did not return a sign-in token.", code="invalid_config")
    return token.strip()


def _choices(param):
    return [v["value"] if isinstance(v, dict) else v for v in param["values"]]


def _check_param(key, param, params):
    if key not in params:
        if not param.get("required"):
            return
        raise ValueError(f"Select {param['label']}.")
    if param["type"] == "enum" and params[key] not in _choices(param):
        raise ValueError(f"Choose a listed value for {param['label']}.")


def _named_presets(rows):
    names = {}
    for row in rows or ():
        if not isinstance(row, dict):
            raise Refused("Enter a number and name for each preset.")
        slot = _integer(row.get("preset"), 1, 99)
        name = _text(row.get("name"))
        if not name or slot in names:
            raise Refused("Give each named preset a label and a unique number from 1 to 99.")
        names[slot] = name
    return names


def _preset_choices(rows):
    names = _named_presets(rows)
    choices = [
        {"value": str(i), "label": f"{i} · {names[i]}" if i in names else f"Preset {i}"}
        for i in range(1, 100)
    ]
    return json.dumps(choices, ensure_ascii=False)


def _body(command, params):
    if command == "set_position":
        return {key: _number(params[key]) for key in _AXES}
    if command in ("recall_preset", "save_preset"):
        return {"id": _integer(params["preset"], 1, 99)}
    return {"type": params["mode"]}


_MOTION = ("camera_move", "camera_zoom")
_STOPS = {"stop_move": ("camera_move",), "stop_zoom": ("camera_zoom",), "stop_all": _MOTION}


_SOCKET_MODES = {"intellifocus": "intelli-focus"}
_BARE_ACK = {
    ("POST", path) for path in ("system/status", "audio/volume", "audio/input-source", "audio/output-source")
}
_TARGETED = {path for _, path, _ in _API.values() if path.startswith("camera/") and path != "camera/list"}
_POWER = {"sleep": "sleeping", "wake": "wake-up", "restart": "reboot"}
_CAMERA = {*_MOTION, *_STOPS, "save_preset", "recall_preset", "set_camera_mode", "set_position"}
_FAST = ("get_call_state", "get_mute", "get_volume", "get_status", "get_position")
_SLOW = ("get_platform", "get_foreground", "get_interfaces")
_CHOICES = ("get_platforms", "get_audio_sources", "get_apps", "get_cameras")
_READINGS = {
    "get_cpu": ("cpu", "cpu-usage", 0, 100),
    "get_memory": ("memory", "memory-usage", 0, 100),
    "get_uptime": ("uptime", "value", 0, 2147483647),
}
_LISTS = {
    "get_devices": ("devices", "device-list"),
    "get_alerts": ("alerts", "alert-list"),
}
_SOURCES = {
    "set_audio_input": ("get_audio_sources", "input_options", "source", "type"),
    "set_audio_output": ("get_audio_sources", "output_options", "source", "type"),
    "set_platform": ("get_platforms", "platform_options", "platform", "type"),
    "start_app": ("get_apps", "app_options", "app", "id"),
}
_A10_MODES = {"ptz", "auto-frame", "speaker-tracking", "view-cropping", "multi-screen", "pip"}
_HTTPS_MODES = {"virtual-background", "multi-stream-intelliframe"}


def _required(value):
    if not isinstance(value, str) or not value.strip():
        raise Refused("Expected a nonempty name from the MeetingBar.")
    return value.strip()


def _rows(data, key):
    rows = data.get(key)
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise Refused(f"Expected a list of records for {key}.")
    return rows


def _names(value):
    if not isinstance(value, list):
        raise Refused("Expected a list of available choices.")
    return [_required(name) for name in value]


def _options(names):
    return json.dumps([{"value": k, "label": v} for k, v in names.items()], ensure_ascii=False)


def _call_fields(data):
    value = _text(data.get("call-state", data.get("call-status"))).lower()
    if "call-status" in data and _text(data["call-status"]).lower() != value:
        raise Refused("Conflicting call readings from the MeetingBar.")
    if value not in ("idle", "incoming", "incall"):
        raise Refused("No valid call state. Check the current meeting mode.")
    app = data.get("app-info") if value != "idle" else {}
    app = app if isinstance(app, dict) else {}
    return {
        "call_state": value,
        "in_call": value == "incall",
        "call_active": value != "idle",
        "call_app": _text(app.get("name")),
        "call_app_id": _text(app.get("id")),
        "call_app_version": _text(app.get("version")),
        "call_status_available": True,
    }


def _model_code(name):
    match = re.fullmatch(r"(?:YEALINK\s*)?(?:MEETINGBAR[\s_-]*)?(A10|A25|A30|A40|A50)", name.upper())
    if not match:
        raise Refused("Expected a MeetingBar A10, A25, A30, A40 or A50. Check the address and model.")
    return match[1]


def _port(row):
    name = _required(row.get("name"))
    index = _integer(row.get("id"), 0, 2147483647)
    linked = row.get("connected", row.get("connceted"))
    if not isinstance(linked, bool):
        raise Refused("Missing port connection state.")
    return {"name": name, "id": index, "connected": linked, "status": _switch(row.get("status"))}


def _port_choices(ports):
    return {key: f"{key} · {port['status']}" for key, port in ports.items()}


def _app_choices(rows):
    return {_required(r.get("id")): _text(r.get("name")) or r["id"] for r in rows}


def _app_fields(data):
    if "name" not in data or "id" not in data:
        raise Refused("Missing foreground app information.")
    return {
        "foreground_app": _text(data["name"]),
        "foreground_id": _text(data["id"]),
        "foreground_version": _text(data.get("version")),
    }


def _volume_args(talk):
    return {"type": "talk"} if talk else None


class YealinkMeetingBarDriver(BaseDriver):
    """Direct control of one MeetingBar."""

    DRIVER_INFO = {  # noqa: RUF012 - read from the literal
        "id": "yealink_meetingbar",
        "name": "Yealink MeetingBar",
        "manufacturer": "Yealink",
        "category": "video",
        "version": "1.1.0",
        "verified": False,
        "author": "OpenAVC",
        "transport": "tcp",
        "transports": ["tcp", "http"],
        "ports": [6024, 443],
        "protocols": ["tcp", "https"],
        "discovery": {
            # Only probe on platforms that check for a login prompt first.
            "requires": "0.38.0",
            "tcp_probe": {
                "port": 6024,
                "send_ascii": "system get version\r\n",
                "expect_regex": (
                    r'(?im)^system get version\s*\{(?![^{}\r\n]*"error-code")[^{}\r\n]*"model"\s*:\s*"'
                    r'\s*(?:Yealink\s*)?(?:MeetingBar[\s_-]*)?A(?:10|25|30|40|50)\s*"[^{}\r\n]*\}'
                ),
                "extract_manufacturer": "Yealink",
                "extract": {
                    "model": {"regex": r'"model"\s*:\s*"([^"]+)"'},
                    "firmware": {"regex": r'"firmware"\s*:\s*"([^"]+)"'},
                },
                "timeout_ms": 1500,
            },
            "port_open": [6024],
            "oui": [
                "00:15:65", "24:9a:d8", "34:97:d7", "44:db:d2", "64:4f:56", "80:5e:0c",
                "80:5e:c0", "b0:61:a9", "c4:fc:22", "ec:1d:a9", "f0:16:53",
            ],
            "hostname": [r"(?:^|[-_.])(?:meeting[-_]?bar(?:[-_]?a(?:10|25|30|40|50))?|yealink[-_]a(?:10|25|30|40|50))(?:[-_.]|$)"],
            "manufacturer_alias": ["Yealink"],
        },
        "description": "Use call status to automate the room. Control microphone mute, volume, "
        "camera framing, presets, apps and room interfaces on a networked "
        "MeetingBar.",
        "source_url": "https://support.yealink.com/docs/a40/socket-api/6f03d9fd322d4d83a50dfb941d0d85bb",
        "tags": [
            "meetingbar",
            "meeting-bar",
            "a10",
            "a25",
            "a30",
            "a40",
            "a50",
            "call-state",
            "conferencing",
            "ptz",
            "presets",
            "central-control",
            "byod",
        ],
        "help": {
            "overview": "Use Call state to distinguish idle, incoming and incall. Call "
            "active includes ringing. In call starts when connected. Check Call "
            "status available before acting on the last reading. A meeting on a "
            "USB laptop may be invisible to the bar. For camera control choose "
            "Manual PTZ, then Nudge or send Move and Stop on press and release.",
            "setup": "Enable Central Control on the MeetingBar and enter its LAN address. "
            "For A10, A25, A30, A40 or A50 use Socket on TCP 6024 on a trusted "
            "network. It sends the optional control password in plain text. A10, "
            "A40 and A50 also support HTTPS. Check the HTTPS port and enter the "
            "admin password. Use Refresh to check readings without changing the "
            "room. Confirm call state with your meeting app and firmware. In some "
            "modes the bar limits control. A25-BYOM is outside this driver.",
        },
        "compatible_models": [
            {
                "manufacturer": "Yealink",
                "models": ["MeetingBar A10", "MeetingBar A40"],
                "confidence": "untested",
                "notes": "Socket or HTTPS. A10 has six camera modes. Available "
                "features depend on the installed apps and firmware.",
            },
            {
                "manufacturer": "Yealink",
                "models": ["MeetingBar A25", "MeetingBar A30"],
                "confidence": "untested",
                "notes": "Socket only for room control. Excludes A25-BYOM.",
            },
            {
                "manufacturer": "Yealink",
                "models": ["MeetingBar A50"],
                "confidence": "untested",
                "notes": "Socket or HTTPS. Use Socket for sleep, wake, restart, "
                "app listing and memory usage.",
            },
        ],
        "default_config": {
            "host": "",
            "ssl": False,
            "transport": "tcp",
            "port": 6024,
            "password": "",
            "verify_ssl": True,
            "poll_interval": 2,
            "stop_after": 5,
            "preset_names": [],
            "camera_sn": "",
        },
        "config_schema": {
            "host": {
                "type": "string",
                "label": "MeetingBar address",
                "required": True,
                "description": "IP address or host name of the bar.",
            },
            "transport": {
                "type": "enum",
                "label": "Control API",
                "values": [{"value": "tcp", "label": "Socket (TCP)"}, {"value": "http", "label": "HTTPS"}],
                "default": "tcp",
                "description": "Socket works across the family and sends "
                "passwords in plain text. Use HTTPS on "
                "A10, A40 or A50 for encryption.",
            },
            "port": {
                "type": "integer",
                "label": "Control port",
                "default": 6024,
                "min": 1,
                "max": 65535,
                "description": "Use 6024 for Socket. For HTTPS, check the service port on the bar.",
            },
            "password": {
                "type": "string",
                "label": "Control password",
                "default": "",
                "secret": True,
                "description": "Use the MeetingBar admin password for "
                "HTTPS. For Socket, enter the control "
                "password only if the bar requires one.",
            },
            "verify_ssl": {
                "type": "boolean",
                "label": "Verify HTTPS certificate",
                "default": True,
                "advanced": True,
                "description": "Check that the certificate is trusted "
                "and matches the bar address. Turn off "
                "only for a known device on a trusted "
                "network.",
            },
            "poll_interval": {
                "type": "integer",
                "label": "Poll interval (seconds)",
                "default": 2,
                "min": 1,
                "max": 3600,
                "description": "Read call state, volume, microphone, "
                "power and position this often. Check "
                "the platform, app and ports every "
                "fifth poll.",
            },
            "stop_after": {
                "type": "integer",
                "label": "Hold limit (seconds)",
                "default": 5,
                "min": 1,
                "max": 60,
                "advanced": True,
                "description": "If no release arrives, send Stop after "
                "this long. Movement and zoom have "
                "separate timers. The control connection "
                "must remain open.",
            },
            "preset_names": {
                "type": "table",
                "label": "Preset names",
                "row_label": "name",
                "description": "Optional labels for the preset "
                "picker. For example, name preset 1 "
                "Lectern. Adding a label leaves the "
                "saved camera shot unchanged.",
                "columns": {
                    "preset": {"type": "integer", "label": "Preset", "required": True, "min": 1, "max": 99},
                    "name": {"type": "string", "label": "Shot name", "required": True},
                },
            },
            "camera_sn": {
                "type": "string",
                "label": "Camera serial number",
                "default": "",
                "advanced": True,
                "description": "Leave empty for the first camera. Use "
                "List cameras to find a specific serial "
                "number for all camera controls and "
                "stops.",
            },
        },
        "state_variables": {
            "call_state": {
                "type": "enum",
                "label": "Call state",
                "values": ["idle", "incoming", "incall"],
                "cloud_priority": "high",
                "help": "Last valid reading from the bar. Check Call status available before using it.",
            },
            "call_status_available": {
                "type": "boolean",
                "label": "Call status available",
                "cloud_priority": "high",
                "help": "The last call check returned a "
                "recognized state. This cannot "
                "detect a meeting the bar cannot "
                "see.",
            },
            "call_active": {
                "type": "boolean",
                "label": "Call active",
                "cloud_priority": "high",
                "help": "True during ringing and throughout the call.",
            },
            "in_call": {
                "type": "boolean",
                "label": "In call",
                "cloud_priority": "high",
                "help": "True only while connected.",
            },
            "call_app": {"type": "string", "label": "Call app"},
            "call_app_id": {"type": "string", "label": "Call app package"},
            "call_app_version": {"type": "string", "label": "Call app version"},
            "awake": {"type": "boolean", "label": "Awake", "control": True},
            "volume": {
                "type": "integer",
                "label": "Volume",
                "control": True,
                "min": 0,
                "max": 15,
                "step": 1,
                "help": "Default volume. On HTTPS this is the ringer level in separate volume mode.",
            },
            "talk_volume": {
                "type": "integer",
                "label": "Call volume (HTTPS)",
                "control": True,
                "min": 0,
                "max": 15,
                "step": 1,
            },
            "platform": {"type": "string", "label": "Meeting platform"},
            "foreground_app": {"type": "string", "label": "Foreground app"},
            "foreground_id": {"type": "string", "label": "Foreground app package"},
            "foreground_version": {"type": "string", "label": "Foreground app version"},
            "hdmi_connected": {
                "type": "boolean",
                "label": "Any HDMI input connected",
                "help": "Reported when the bar lists HDMI_IN "
                "ports. A cable connection does not mean "
                "content is being shared.",
            },
            "model": {"type": "string", "label": "Model", "cloud_priority": "low"},
            "firmware": {"type": "string", "label": "Firmware", "cloud_priority": "low"},
            "hardware": {"type": "string", "label": "Hardware", "cloud_priority": "low"},
            "serial_number": {"type": "string", "label": "Serial number", "cloud_priority": "low"},
            "control_version": {
                "type": "string",
                "label": "Central Control version",
                "cloud_priority": "low",
            },
            "platform_options": {
                "type": "string",
                "label": "Installed meeting platforms",
                "cloud_priority": "low",
            },
            "app_options": {"type": "string", "label": "Installed apps", "cloud_priority": "low"},
            "input_options": {"type": "string", "label": "Audio inputs", "cloud_priority": "low"},
            "output_options": {"type": "string", "label": "Audio outputs", "cloud_priority": "low"},
            "camera_list": {"type": "string", "label": "Camera serial numbers", "cloud_priority": "low"},
            "camera_info": {"type": "string", "label": "Camera details", "cloud_priority": "low"},
            "port_options": {"type": "string", "label": "Room ports", "cloud_priority": "low"},
            "interfaces": {"type": "string", "label": "Port connections and status", "cloud_priority": "low"},
            "devices": {"type": "string", "label": "Attached devices", "cloud_priority": "low"},
            "alerts": {"type": "string", "label": "Recent alerts", "cloud_priority": "low"},
            "uptime": {"type": "integer", "label": "Uptime (minutes)", "cloud_priority": "low"},
            "cpu": {"type": "integer", "label": "CPU usage (%)", "cloud_priority": "low"},
            "temperature": {"type": "integer", "label": "CPU temperature (°C)", "cloud_priority": "low"},
            "memory": {"type": "integer", "label": "Memory usage (%)", "cloud_priority": "low"},
            "pan": {
                "type": "number",
                "label": "Pan (X)",
                "cloud_priority": "low",
                "help": "Camera coordinate. The range depends on the zoom.",
            },
            "tilt": {
                "type": "number",
                "label": "Tilt (Y)",
                "cloud_priority": "low",
                "help": "Camera coordinate. The range depends on the zoom.",
            },
            "zoom": {
                "type": "number",
                "label": "Zoom (Z)",
                "cloud_priority": "low",
                "help": "Use the camera’s value, including its sign, when setting a position.",
            },
            "mic_muted": {
                "type": "boolean",
                "label": "Microphone muted",
                "control": True,
                "cloud_priority": "high",
            },
            "last_error": {"type": "string", "label": "Last error"},
            "preset_options": {
                "type": "string",
                "label": "Preset choices",
                "cloud_priority": "low",
                "help": "Preset numbers with your labels. These do not indicate which slots hold shots.",
            },
        },
        "commands": {
            "refresh": {
                "label": "Refresh",
                "help": "Read room feedback and update available choices. Some "
                "modes restrict individual readings.",
            },
            "get_call_state": {
                "label": "Get call state",
                "help": "Read idle, incoming or incall and the calling "
                "app. Check this during a real meeting before "
                "relying on automation.",
                "query_for": "call_state",
            },
            "get_status": {
                "label": "Get power state",
                "help": "Check whether the bar is awake or sleeping.",
                "query_for": "awake",
            },
            "wake": {
                "label": "Wake",
                "help": "Wake the bar from sleep. A50 requires Socket for this command.",
                "sets": {"awake": True},
            },
            "sleep": {
                "label": "Sleep",
                "help": "Put the bar to sleep. A50 requires Socket for this command.",
                "sets": {"awake": False},
                "confirm": "Put the MeetingBar to sleep? This can interrupt the meeting.",
            },
            "restart": {
                "label": "Restart MeetingBar",
                "help": "Restart the bar. A50 requires Socket for this command.",
                "confirm": "Restart the MeetingBar and interrupt the room?",
                "restarts_device_for": 180,
            },
            "mute_on": {
                "label": "Mute microphone",
                "help": "Mutes the microphone and checks that it is muted.",
                "sets": {"mic_muted": True},
            },
            "mute_off": {
                "label": "Unmute microphone",
                "help": "Unmutes the microphone and checks that it is live.",
                "sets": {"mic_muted": False},
            },
            "get_mute": {
                "label": "Get microphone mute",
                "help": "Checks whether the microphone is muted.",
                "query_for": "mic_muted",
            },
            "toggle_mute": {
                "label": "Toggle microphone mute",
                "help": "Press the mute button once and check the result. "
                "For automation, use Mute or Unmute instead.",
            },
            "get_volume": {
                "label": "Get volume",
                "help": "Read the level from 0 to 15. The default level "
                "controls the ringer in separate volume mode.",
                "query_for": "volume",
            },
            "set_volume": {
                "label": "Set volume",
                "help": "Set the level from 0 to 15. The default level "
                "controls the ringer in separate volume mode.",
                "sets": {"volume": "{level}"},
                "params": {
                    "level": {"type": "integer", "label": "Level", "required": True, "min": 0, "max": 15}
                },
            },
            "get_talk_volume": {
                "label": "Get call volume",
                "help": "Read the level from 0 to 15. HTTPS only. In "
                "single volume mode this also changes the ring "
                "level.",
                "query_for": "talk_volume",
            },
            "set_talk_volume": {
                "label": "Set call volume",
                "help": "Set the level from 0 to 15. HTTPS only. In "
                "single volume mode this also changes the ring "
                "level.",
                "sets": {"talk_volume": "{level}"},
                "params": {
                    "level": {"type": "integer", "label": "Level", "required": True, "min": 0, "max": 15}
                },
            },
            "volume_up": {
                "label": "Raise volume",
                "help": "Raise the default volume by one step. Stops at the end of the range.",
            },
            "volume_down": {
                "label": "Lower volume",
                "help": "Lower the default volume by one step. Stops at the end of the range.",
            },
            "get_audio_sources": {
                "label": "List audio sources",
                "help": "Read available inputs and outputs. The lists do not identify the current selection.",
                "query_for": "input_options",
            },
            "set_audio_input": {
                "label": "Set audio input",
                "help": "Choose a source reported by List audio sources. A change can interrupt audio.",
                "params": {
                    "source": {
                        "type": "string",
                        "label": "Audio input",
                        "required": True,
                        "options_state": "input_options",
                    }
                },
            },
            "set_audio_output": {
                "label": "Set audio output",
                "help": "Choose a source reported by List audio sources. A change can interrupt audio.",
                "params": {
                    "source": {
                        "type": "string",
                        "label": "Audio output",
                        "required": True,
                        "options_state": "output_options",
                    }
                },
            },
            "get_position": {
                "label": "Get position",
                "query_for": "pan",
                "help": "Reads pan, tilt and zoom together. Use these three values to reproduce the shot.",
            },
            "nudge": {
                "label": "Nudge",
                "help": "In Manual PTZ, moves or zooms briefly and sends Stop. "
                "Use a short time for fine adjustments.",
                "params": {
                    "direction": {
                        "type": "enum",
                        "label": "Direction",
                        "required": True,
                        "values": [
                            "up",
                            "down",
                            "left",
                            "right",
                            {"value": "in", "label": "Zoom in"},
                            {"value": "out", "label": "Zoom out"},
                        ],
                    },
                    "duration_ms": {
                        "type": "integer",
                        "label": "Duration (ms)",
                        "min": 50,
                        "max": 2000,
                        "default": 250,
                        "help": "Choose 50 to 2000 milliseconds. Leave blank for a quarter second.",
                    },
                },
            },
            "camera_move": {
                "label": "Move camera",
                "help": "In Manual PTZ, moves until stopped or the hold "
                "limit expires. Send Stop pan and tilt on release.",
                "params": {
                    "direction": {
                        "type": "enum",
                        "label": "Direction",
                        "required": True,
                        "values": ["up", "down", "left", "right", "stop"],
                    }
                },
            },
            "stop_move": {"label": "Stop pan and tilt", "help": "Stops pan and tilt, leaving zoom alone."},
            "camera_zoom": {
                "label": "Zoom camera",
                "help": "In Manual PTZ, zooms until stopped or the hold "
                "limit expires. Send Stop zoom on release.",
                "params": {
                    "direction": {
                        "type": "enum",
                        "label": "Direction",
                        "required": True,
                        "values": ["in", "out", "stop"],
                    }
                },
            },
            "stop_zoom": {"label": "Stop zoom", "help": "Stops zoom, leaving pan and tilt alone."},
            "stop_all": {
                "label": "Stop all motion",
                "help": "Stops manual pan, tilt and zoom and reads the position.",
            },
            "set_position": {
                "label": "Set position",
                "help": "Moves to a shot in Manual PTZ. Enter all three "
                "coordinates from Get position, including any "
                "minus sign.",
                "params": {
                    "x": {"type": "number", "label": "Pan (X)", "required": True},
                    "y": {"type": "number", "label": "Tilt (Y)", "required": True},
                    "z": {"type": "number", "label": "Zoom (Z)", "required": True},
                },
                "sets": {"pan": "{x}", "tilt": "{y}", "zoom": "{z}"},
            },
            "recall_preset": {
                "label": "Recall preset",
                "help": "Moves the camera to a shot you saved in this slot. Start with a known preset.",
                "params": {
                    "preset": {
                        "type": "integer",
                        "label": "Preset",
                        "min": 1,
                        "max": 99,
                        "options_state": "preset_options",
                        "required": True,
                        "help": "Choose 1 to 99. Add optional names in Preset names.",
                    }
                },
            },
            "save_preset": {
                "label": "Save preset",
                "help": "Stores the current shot in this slot, replacing any previous shot.",
                "params": {
                    "preset": {
                        "type": "integer",
                        "label": "Preset",
                        "min": 1,
                        "max": 99,
                        "options_state": "preset_options",
                        "required": True,
                        "help": "Choose 1 to 99. Add optional names in Preset names.",
                    }
                },
                "confirm": "Replace the shot saved in this preset?",
            },
            "set_camera_mode": {
                "label": "Set camera mode",
                "help": "Choose Manual PTZ before steering. A10 "
                "supports the first six choices through Picture "
                "in picture. Other modes depend on the camera, "
                "app and firmware.",
                "params": {
                    "mode": {
                        "type": "enum",
                        "label": "Mode",
                        "required": True,
                        "values": [
                            {"value": "ptz", "label": "Manual PTZ"},
                            {"value": "auto-frame", "label": "Auto framing"},
                            {"value": "speaker-tracking", "label": "Speaker tracking"},
                            {"value": "view-cropping", "label": "View cropping"},
                            {"value": "multi-screen", "label": "Multi-screen"},
                            {"value": "pip", "label": "Picture in picture"},
                            {"value": "smart-gallery", "label": "Smart Gallery"},
                            {"value": "multi-pip", "label": "Multi-screen with picture in picture"},
                            {"value": "presenter-tracking", "label": "Presenter tracking"},
                            {"value": "intellifocus", "label": "IntelliFocus"},
                            {"value": "virtual-background", "label": "Virtual background (HTTPS)"},
                            {
                                "value": "multi-stream-intelliframe",
                                "label": "Multi-stream IntelliFrame (HTTPS)",
                            },
                        ],
                    }
                },
            },
            "get_cameras": {
                "label": "List cameras",
                "help": "Read camera serial numbers. The first camera is the default target.",
                "query_for": "camera_list",
            },
            "get_camera_info": {
                "label": "Get camera details",
                "help": "Read the model, name and firmware of the configured or first camera.",
                "query_for": "camera_info",
            },
            "get_platform": {
                "label": "Get meeting platform",
                "help": "Read the current platform or peripheral mode.",
                "query_for": "platform",
            },
            "get_platforms": {
                "label": "List meeting platforms",
                "help": "Read the platforms installed on this bar.",
                "query_for": "platform_options",
            },
            "set_platform": {
                "label": "Set meeting platform",
                "help": "Select an installed platform. Use byod for peripheral mode when listed.",
                "confirm": "Switch the meeting platform? This can interrupt the room.",
                "params": {
                    "platform": {
                        "type": "string",
                        "label": "Platform",
                        "required": True,
                        "options_state": "platform_options",
                    }
                },
            },
            "get_foreground": {
                "label": "Get foreground app",
                "help": "Read the app currently on screen. This can differ from the calling app.",
                "query_for": "foreground_app",
            },
            "get_apps": {
                "label": "List apps",
                "help": "Read installed apps and their package names. A50 requires Socket to list apps.",
                "query_for": "app_options",
            },
            "start_app": {
                "label": "Open app",
                "help": "Bring an installed app to the foreground. On A50 "
                "over HTTPS enter a known package name.",
                "confirm": "Open this app on the room screen?",
                "params": {
                    "app": {
                        "type": "string",
                        "label": "App package",
                        "required": True,
                        "options_state": "app_options",
                    }
                },
            },
            "set_bluetooth": {
                "label": "Set Bluetooth",
                "help": "Turn Bluetooth on or off. Switching it off may disconnect room accessories.",
                "confirm": "Change Bluetooth on the MeetingBar?",
                "params": {
                    "status": {"type": "enum", "label": "Switch", "required": True, "values": ["on", "off"]}
                },
            },
            "get_interfaces": {
                "label": "List room ports",
                "help": "Read which ports have a cable connected and which ports are enabled.",
                "query_for": "interfaces",
            },
            "set_interface": {
                "label": "Enable or disable room port",
                "help": "Select a port reported by List room ports and switch it on or off.",
                "confirm": "Change this port? This may interrupt room audio or video.",
                "params": {
                    "port": {
                        "type": "string",
                        "label": "Port",
                        "required": True,
                        "options_state": "port_options",
                    },
                    "status": {"type": "enum", "label": "Switch", "required": True, "values": ["on", "off"]},
                },
            },
            "get_version": {
                "label": "Get device information",
                "help": "Read the model, firmware, hardware and serial number.",
                "query_for": "model",
            },
            "get_devices": {
                "label": "List attached devices",
                "help": "Read the connected accessories and their firmware.",
                "query_for": "devices",
            },
            "get_uptime": {
                "label": "Get uptime",
                "help": "Read minutes since startup.",
                "query_for": "uptime",
            },
            "get_cpu": {
                "label": "Get CPU information",
                "help": "Read processor usage and temperature when available.",
                "query_for": "cpu",
            },
            "get_memory": {
                "label": "Get memory usage",
                "help": "Read memory usage as a percentage. A50 requires Socket.",
                "query_for": "memory",
            },
            "get_alerts": {
                "label": "Get recent alerts",
                "help": "Read critical alerts from the last ten minutes.",
                "query_for": "alerts",
            },
        },
        "actions": [
            {"id": "get_call_state", "kind": "command"},
            {"id": "mute_on", "kind": "command"},
            {"id": "mute_off", "kind": "command"},
            {"id": "set_volume", "kind": "command"},
            {"id": "set_camera_mode", "kind": "command"},
            {"id": "nudge", "kind": "command"},
            {"id": "stop_all", "kind": "command"},
            {"id": "recall_preset", "kind": "command"},
            {"id": "refresh", "kind": "command"},
        ],
        "min_platform_version": "0.36.0",
    }

    def __init__(self, device_id, config, state, events):
        super().__init__(device_id, config, state, events)
        self._renew_at = 0.0
        self._model = ""
        self._cycles = 0
        self._io = asyncio.Lock()
        self._stops = {}
        self._hold = 5
        self._greeting = asyncio.Event()
        self._banner = ""
        self._token = ""
        self._login_failed = False
        # Simulation checks the TLS flag before the first connection.
        self.config["ssl"] = self.config.get("transport") == "http"
        self._socket = not self.config["ssl"]

    async def _pre_connect(self):
        choice = self.config.get("transport") or self.DRIVER_INFO["transport"]
        if choice not in ("http", "tcp"):
            raise ConnectionFaultError("Choose HTTPS (http) or Socket (tcp).", code="invalid_config")
        self._socket = choice == "tcp"
        self._token = ""
        self._login_failed = False
        self._renew_at = 0
        self._greeting.clear()
        self._banner = ""
        self.config.setdefault("port", 6024 if self._socket else 443)
        self.config["ssl"] = not self._socket
        if not self._socket:
            _password(self.config)
        try:
            self._hold = _integer(self.config.get("stop_after", 5), 1, 60)
            self.set_state("preset_options", _preset_choices(self.config.get("preset_names")))
        except Refused as exc:
            raise ConnectionFaultError(
                f"Check Hold limit and Preset names. {exc}", code="invalid_config"
            ) from exc

    def _transport_kwargs(self, transport_type, kwargs):
        if transport_type == "tcp":
            kwargs.update(ssl=False, delimiter=b"\r\n")
        else:
            # Never send the token or password over plain HTTP, even on a custom port.
            kwargs["base_url"] = kwargs["base_url"].replace("http://", "https://", 1)
            kwargs["verify_ssl"] = _switch(self.config.get("verify_ssl", True)) == "on"
        return kwargs

    async def on_data_received(self, data):
        if not self._socket or self._greeting.is_set():
            return
        self._banner = data.decode("utf-8", "replace").strip()
        if self._banner:
            self._greeting.set()

    async def _post_connect(self):
        async with self._io:
            if self._socket:
                await self._socket_login()
            else:
                await self._login()
            self._cycles = 0
            self.set_state("call_status_available", False)
            try:
                await self._version()
            except Refused as exc:
                raise _connection_fault(exc) from exc

    @property
    def _sn(self):
        return _text(self.config.get("camera_sn"))

    async def _version(self):
        data = await self._request("get_version")
        model = _required(data.get("model"))
        self._model = _model_code(model)
        if self._model in ("A25", "A30") and not self._socket:
            raise Refused(f"Select Socket on port 6024 for MeetingBar {self._model}.")
        self.set_states(
            {
                "model": model,
                "firmware": _text(data.get("firmware")),
                "hardware": _text(data.get("hardware")),
                "serial_number": _text(data.get("serialnumber")),
                "control_version": _text(data.get("cc-version")),
            }
        )
        return model

    def _supports(self, op):
        if self._socket:
            return op not in ("get_talk_volume", "set_talk_volume")
        return self._model != "A50" or op not in ("set_status", "get_apps", "get_memory")

    def _check_support(self, op):
        if not self._supports(op):
            detail = (
                "Use HTTPS for separate call volume."
                if self._socket
                else "Use Socket for this operation on A50."
            )
            raise Refused(detail)

    def _mode(self, value):
        if self._model == "A10" and value not in _A10_MODES:
            raise Refused("Select an A10 mode from Manual PTZ through Picture in picture.")
        if self._socket and value in _HTTPS_MODES:
            raise Refused("This camera mode requires HTTPS.")
        return _SOCKET_MODES.get(value, value) if self._socket else value

    async def _initial_sync(self):
        await self._read_all(_FAST + _SLOW + _CHOICES)

    async def _close_session(self):
        self._token = ""
        self._greeting.set()
        self.set_state("call_status_available", False)
        for job in self._stops.values():
            if job is not asyncio.current_task():
                job.cancel()
        self._stops.clear()

    async def _socket_login(self):
        # Password authentication is optional. With it disabled there may
        # be no prompt. Never send the password to an unrecognized banner.
        try:
            await asyncio.wait_for(self._greeting.wait(), 1.5)
        except TimeoutError:
            return
        if self._banner == "Password:":
            await self._answer_prompt()

    async def _answer_prompt(self):
        answer = await self._line(_password(self.config))
        if answer.lower().replace(" ", "") != "welcomeyealinkcentralcontrol":
            raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed")

    async def _line(self, line):
        try:
            result = await self.transport.send_and_wait((line + "\r\n").encode(), timeout=5.0)
        except (TimeoutError, asyncio.CancelledError):
            # A late reply carries no request ID and could be the next
            # request's reply. Do not reuse this stream.
            self._force_disconnect()
            raise
        return result.decode("utf-8", "replace").strip()

    def _reject_login(self, exc):
        self._token = ""
        self._renew_at = 0
        self._login_failed = True
        raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed") from exc

    async def _login(self):
        if self._login_failed:
            raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed")
        response = await self.transport.request(
            "POST",
            _PREFIX + "authentication",
            json_body={"password": self.config["password"]},
        )
        try:
            token = _token_value(_payload(response))
        except Refused as exc:
            if exc.code == 10007 or exc.code in _SESSION_ERRORS:
                self._reject_login(exc)
            if exc.code == 10006:
                self._login_failed = True
                self._renew_at = 0
            raise _connection_fault(exc) from exc
        self.redact_in_log(token)
        self._token = token
        self._renew_at = time.monotonic() + 7100

    async def _https(self, method, path, body):
        response = await self.transport.request(
            method,
            _PREFIX + path,
            json_body=body,
            headers={"Authorization": "Bearer " + self._token},
        )
        if (method, path) in _BARE_ACK and _bare_ack(response):
            return {}
        # Some firmware uses a bare 500 inside HTTP 200 for an expired
        # token. Renew on a read. Never replay an ambiguous write.
        if response.status_code == 200 and response.json_data == {"status": 500}:
            self._renew_at = 0
            if method == "GET":
                raise Refused("Sign in again.", 10009)
        return _payload(response)

    async def _request(self, operation, body=None):
        if self.transport is None:
            raise ConnectionError("MeetingBar is disconnected.")
        method, path, command = _API[operation]
        self._check_support(operation)
        if self._sn and path in _TARGETED:
            body = {**(body or {}), "sn": self._sn}
        if self._socket:
            return await self._socket_command(command, body, method)
        if time.monotonic() >= self._renew_at:
            await self._login()
        return await self._with_token(method, path, body)

    async def _socket_command(self, command, body, method):
        if body:
            command_line = command + " " + json.dumps(body, separators=(",", ":"))
        else:
            command_line = command
        line = await self._line(command_line)
        if line == "Password:":
            raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed")
        response = _socket_result(line, command)
        if method == "POST":
            _confirm_write(command, body, response)
        return response

    async def _with_token(self, method, path, body):
        # Renew a rejected session once. An incorrect password is final.
        for renewed in (False, True):
            if renewed:
                await self._login()
            try:
                return await self._https(method, path, body)
            except Refused as exc:
                if exc.code == 10007:
                    self._reject_login(exc)
                if exc.code not in _SESSION_ERRORS:
                    raise
                if renewed:
                    self._reject_login(exc)

    async def _position(self):
        data = await self._request("get_position")
        axes = {key: _number(data.get(axis)) for axis, key in _AXES.items()}
        self.set_states(axes)
        return axes

    async def _read_mute(self):
        data = await self._request("get_mute")
        status = _text(data.get("status")).lower()
        if status not in ("on", "off"):
            raise Refused("The MeetingBar did not report microphone mute.")
        muted = status == "on"
        self.set_state("mic_muted", muted)
        return muted

    def _validated_params(self, command, params):
        spec = self.DRIVER_INFO["commands"].get(command)
        if not spec:
            raise ValueError(f"Unknown MeetingBar command: {command}")
        # Earlier OpenAVC versions can pass blank optional fields through.
        params = dict(params or {})
        for key, param in spec.get("params", {}).items():
            if "default" in param and params.get(key) in (None, ""):
                params[key] = param["default"]
            _check_param(key, param, params)
        return params

    async def _call_state(self):
        try:
            updates = _call_fields(await self._request("get_call_state"))
        except (Refused, OSError, httpx.HTTPError, RuntimeError):
            self.set_state("call_status_available", False)
            raise
        self.set_states(updates)
        return updates["call_state"]

    async def _status(self):
        data = await self._request("get_status")
        status = _text(data.get("status"))
        if status not in ("sleeping", "wake-up"):
            raise Refused("The MeetingBar did not report its power state.")
        self.set_state("awake", status == "wake-up")
        return status == "wake-up"

    async def _power(self, op):
        self._check_support("set_status")
        if self._stops:
            await self._stop(list(self._stops))
        await self._request("set_status", {"status": _POWER[op]})
        if op != "restart":
            return await self._status()

    async def _mute(self, op):
        before = await self._read_mute()
        target = not before if op == "toggle_mute" else op == "mute_on"
        if before == target:
            return before
        await self._request("mute", {"key": "mute"})
        # Only repeat the query. A second press would undo a delayed change.
        for delay in (0, 0.2, 0.4):
            if delay:
                await asyncio.sleep(delay)
            if await self._read_mute() == target:
                return target
        state = "muted" if before else "live"
        raise Refused(f"The MeetingBar still reports that the microphone is {state}.")

    async def _volume(self, talk=False):
        if talk:
            self._check_support("get_talk_volume")
        data = await self._request("get_volume", _volume_args(talk))
        level = _integer(data.get("value"), 0, 15)
        self.set_state("talk_volume" if talk else "volume", level)
        return level

    async def _set_volume(self, op, p):
        talk = op == "set_talk_volume"
        self._check_support(op)
        if op in ("volume_up", "volume_down"):
            old = await self._volume()
            level = max(0, min(15, old + (1 if op == "volume_up" else -1)))
            if level == old:
                return old
        else:
            level = _integer(p["level"], 0, 15)
        body = {"value": level}
        if talk:
            body["type"] = "talk"
        await self._request("set_volume", body)
        value = await self._volume(talk)
        if self._socket:
            return value
        # Single volume mode can link both readings. The companion
        # query may be unavailable even though the write succeeded.
        try:
            await self._volume(not talk)
        except Refused as exc:
            self.set_state("last_error", str(exc))
        return value

    async def _platform(self):
        name = _required((await self._request("get_platform")).get("name"))
        self.set_state("platform", name)
        return name

    async def _foreground(self):
        fields = _app_fields(await self._request("get_foreground"))
        self.set_states(fields)
        return fields["foreground_app"]

    async def _choices_for(self, op):
        data = await self._request(op)
        if op == "get_apps":
            return {"app_options": _app_choices(_rows(data, "app-list"))}
        if op == "get_platforms":
            values = _names(data.get("mode-list"))
            return {"platform_options": {v: v for v in values}}
        return {
            side + "_options": {v: v for v in _names(data.get(side + "-source"))}
            for side in ("input", "output")
        }

    async def _choices(self, op):
        groups = await self._choices_for(op)
        self.set_states({k: _options(v) for k, v in groups.items()})
        return groups

    async def _select(self, op, p):
        query, key, param, field = _SOURCES[op]
        choice = _required(p[param])
        if self._supports(query):
            groups = await self._choices(query)
            if choice not in groups[key]:
                raise Refused("Choose an item in the current list from the MeetingBar.")
        await self._request(op, {field: choice})
        if op == "set_platform":
            return await self._platform()
        if op == "start_app":
            return await self._foreground()

    async def _interfaces(self):
        data = await self._request("get_interfaces", {"type": "ALL"})
        rows = [_port(r) for r in _rows(data, "interface-list")]
        ports = {f"{r['name']}:{r['id']}": r for r in rows}
        self.set_states({"port_options": _options(_port_choices(ports)), "interfaces": json.dumps(rows)})
        inputs = [r["connected"] for r in rows if r["name"] == "HDMI_IN"]
        if inputs:
            self.set_state("hdmi_connected", any(inputs))
        return ports

    async def _accessory(self, op, p):
        if op == "set_bluetooth":
            return await self._request(op, {"status": p["status"]})
        key = _required(p["port"])
        ports = await self._interfaces()
        if key not in ports:
            raise Refused("Choose a port from List room ports.")
        port = ports[key]
        await self._request("set_interface", {"name": port["name"], "id": port["id"], "status": p["status"]})
        status = (await self._interfaces()).get(key, {}).get("status")
        if status != p["status"]:
            raise Refused("The bar did not confirm the new port status.")
        return status

    async def _cameras(self):
        values = (await self._request("get_cameras")).get("sn-list")
        if isinstance(values, str):
            values = [v.strip() for v in values.split(",") if v.strip()]
        serials = _names(values)
        self.set_state("camera_list", ", ".join(serials))
        return serials

    async def _camera_info(self):
        serials = [self._sn] if self._sn else await self._cameras()
        if not serials:
            raise Refused("The MeetingBar did not list any cameras.")
        data = await self._request("get_camera_info", {"sn": serials[0]})
        self.set_state("camera_info", json.dumps(data, ensure_ascii=False))
        return data

    async def _reading(self, op):
        data = await self._request(op)
        key, field, low, high = _READINGS[op]
        value = _integer(data.get(field), low, high)
        self.set_state(key, value)
        if op == "get_cpu" and "cpu-temp" in data:
            self.set_state("temperature", _integer(data["cpu-temp"], -10, 100))
        return value

    async def _records(self, op):
        key, field = _LISTS[op]
        params = {"severity": "critical"} if op == "get_alerts" else None
        rows = _rows(await self._request(op, params), field)
        self.set_state(key, json.dumps(rows, ensure_ascii=False))
        return rows

    async def _query(self, op):
        if op in _READINGS:
            return await self._reading(op)
        if op in _LISTS:
            return await self._records(op)
        if op in _CHOICES and op != "get_cameras":
            return await self._choices(op)
        handlers = {
            "get_call_state": self._call_state,
            "get_version": self._version,
            "get_mute": self._read_mute,
            "get_status": self._status,
            "get_position": self._position,
            "get_platform": self._platform,
            "get_volume": self._volume,
            "get_talk_volume": lambda: self._volume(True),
            "get_foreground": self._foreground,
            "get_interfaces": self._interfaces,
            "get_cameras": self._cameras,
            "get_camera_info": self._camera_info,
        }
        return await handlers[op]()

    async def _read_all(self, ops):
        errors = []
        if "get_volume" in ops and not self._socket:
            ops += ("get_talk_volume",)
        for op in ops:
            if not self._supports(op):
                continue
            async with self._io:
                try:
                    await self._query(op)
                except Refused as exc:
                    label = self.DRIVER_INFO["commands"][op]["label"]
                    errors.append(f"{label} — {exc}")
        detail = " ".join(errors)
        self.set_state("last_error", detail)
        return detail

    async def poll(self):
        self._cycles += 1
        await self._read_all(_FAST + _SLOW if self._cycles % 5 == 0 else _FAST)

    async def _liveness_probe(self):
        async with self._io:
            try:
                await self._request("get_version")
            except Refused:
                # A refusal is still a response from the device.
                return

    def _disarm(self, axis):
        job = self._stops.pop(axis, None)
        if job and job is not asyncio.current_task():
            job.cancel()

    async def _stop(self, axes):
        # Even if the camera refuses pan/tilt, still try to stop zoom.
        errors = []
        for axis in axes:
            try:
                await self._request(axis, {"direction": "stop"})
                self._disarm(axis)
            except Refused as exc:
                errors.append(str(exc))
        if errors:
            raise Refused("Stop not confirmed. " + " ".join(errors))

    async def _timed_stop(self, axis, delay):
        try:
            await asyncio.sleep(delay)
            async with self._io:
                if self._stops.get(axis) is not asyncio.current_task():
                    return None
                await self._stop([axis])
                await self._position()
        except Refused as exc:
            return self._motion_error(str(exc))
        except (OSError, ValueError, httpx.HTTPError, RuntimeError):
            return self._motion_error("Check the camera. Could not verify the end of movement.")
        finally:
            if self._stops.get(axis) is asyncio.current_task():
                self._stops.pop(axis)

    def _motion_error(self, message):
        self.set_state("last_error", message)
        return message

    async def _start_motion(self, op, direction, delay):
        await self._request(op, {"direction": direction})
        self._disarm(op)
        job = asyncio.create_task(self._timed_stop(op, delay))
        self._stops[op] = job
        return job

    async def _nudge(self, params):
        direction = params["direction"]
        axis = "camera_zoom" if direction in ("in", "out") else "camera_move"
        delay = _integer(params["duration_ms"], 50, 2000) / 1000
        async with self._io:
            job = await self._start_motion(axis, direction, delay)
        # A button release or a second move can supersede this nudge.
        # Cancelling the caller must never cancel the scheduled stop.
        try:
            failure = await asyncio.shield(job)
        except asyncio.CancelledError:
            if job.cancelled():
                return
            raise
        if failure:
            raise Refused(failure)

    async def disconnect(self):
        # A deliberate disconnect can still send Stop before the socket closes.
        try:
            if self._stops and self.connected:
                async with self._io:
                    await self._stop(list(self._stops))
        except (OSError, ValueError, httpx.HTTPError, RuntimeError):
            self.set_state(
                "last_error",
                "Check the camera. Could not stop motion before disconnecting.",
            )
        finally:
            await super().disconnect()

    async def _motion(self, op, direction):
        if direction != "stop":
            await self._start_motion(op, direction, self._hold)
            return None
        await self._stop([op])
        return await self._position()

    async def _camera(self, op, params):
        if op in _MOTION:
            return await self._motion(op, params["direction"])
        if op in _STOPS:
            await self._stop(_STOPS[op])
            return await self._position()
        body = _body(op, params)
        if op == "set_camera_mode":
            body["type"] = self._mode(body["type"])
        if self._stops:
            await self._stop(list(self._stops))
        await self._request(op, body)
        if op in ("set_position", "recall_preset"):
            return await self._position()

    async def _change(self, op, p):
        if op in _POWER:
            return await self._power(op)
        if op in _CAMERA:
            return await self._camera(op, p)
        if op in _SOURCES:
            return await self._select(op, p)
        if op in ("mute_on", "mute_off", "toggle_mute"):
            return await self._mute(op)
        if op in ("set_interface", "set_bluetooth"):
            return await self._accessory(op, p)
        if op in ("volume_up", "volume_down", "set_volume", "set_talk_volume"):
            return await self._set_volume(op, p)
        raise ValueError(f"Unhandled MeetingBar command {op}")

    async def _execute(self, op, params):
        if op == "refresh":
            detail = await self._read_all(_FAST + _SLOW + _CHOICES)
            if detail:
                raise Refused(detail)
            return None
        if op == "nudge":
            return await self._nudge(params)
        async with self._io:
            if op.startswith("get_"):
                return await self._query(op)
            return await self._change(op, params)

    async def send_command(self, command, params=None):
        params = self._validated_params(command, params)
        try:
            return await self._execute(command, params)
        except Refused as exc:
            self.set_state("last_error", str(exc))
            raise

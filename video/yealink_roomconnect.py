"""Yealink RoomConnect on a Windows room PC.

Python handles the HTTPS token exchange, the Socket password prompt and
two different command formats. Camera names come from a changing list of
serial numbers. Neither API publishes change events, so poll audio and
positions, reread changes and refresh the roster periodically.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections import Counter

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
    10002: "This device or mode does not support the operation.",
    10003: "Check the parameter values for this model.",
    10004: "The device is busy. Try again after the meeting.",
    10006: "RoomConnect denied permission.",
    10010: "RoomConnect has too many requests in progress.",
}
_LOGIN_ERROR = "Check the central control password in Yealink RoomConnect."
_PREFIX = "/centralcontrol/"
_SERIAL = re.compile(r"[A-Za-z0-9_-]{1,128}")
_AXES = {"x": "pan", "y": "tilt", "z": "zoom"}
_ROOM_MODE = {"independent": 1, "merged": 2, "master": 3}
_READ_LABELS = {"get_mute": "Microphone mute", "get_volume": "Volume", "byod": "BYOD extender"}
_BASIC = {"ptz", "auto-frame", "speaker-tracking"}
_MODES = {
    "UVC40": _BASIC,
    "UVC85": _BASIC,
    "UVC86": _BASIC | {"multi-screen", "presenter-tracking"},
    "UVC86E2": _BASIC | {"multi-screen", "presenter-tracking"},
    "SMARTVISION40": _BASIC
    | {"multi-screen", "intellifocus", "virtual-background", "multi-stream-intelliframe"},
    "SMARTVISION80": _BASIC | {"presenter-tracking", "intellifocus"},
}

# Each operation has its own HTTPS request and Socket command.
_API = {
    "devices": ("GET", "system/devices", "system get devices"),
    "cameras": ("GET", "camera/list", "camera get list"),
    "detail": ("GET", "camera/detail", "camera get detail"),
    "get_position": ("GET", "camera/position", "camera get position"),
    "get_volume": ("GET", "audio/volume", "audio get volume"),
    "get_mute": ("GET", "audio/mute", "audio get mic-mute"),
    "byod": ("GET", "byod/extender-status", "byod get extender-status"),
    "mute": ("POST", "audio/mute", "audio set mute"),
    "set_volume": ("POST", "audio/volume", "audio set volume"),
    "camera_move": ("POST", "camera/move", "camera move"),
    "camera_zoom": ("POST", "camera/zoom", "camera zoom"),
    "set_position": ("POST", "camera/position", "camera set position"),
    "recall_preset": ("POST", "camera/preset/recall", "camera recall preset"),
    "save_preset": ("POST", "camera/preset", "camera set preset"),
    "set_camera_mode": ("POST", "camera/ai-mode", "camera set ai-mode"),
    "set_keep_awake": ("POST", "camera/keep-alive/switch", "camera keep-alive set switch"),
    "set_video_fence": ("POST", "camera/video-fence/switch", "camera video-fence set switch"),
    "set_tracking": (
        "POST",
        "camera/multi-camera-tracking-function",
        "camera set multi-camera-tracking-function",
    ),
    "set_layout": ("POST", "camera-layout/type", "camera-layout set type"),
    "place_camera": ("POST", "camera-layout/position", "camera-layout set position"),
    "set_input_gain": ("POST", "audio/input/gain", "audio input set gain"),
    "set_output_gain": ("POST", "audio/output/gain", "audio output set gain"),
    "set_noise_reduction": ("POST", "audio/input/noise-reduction", "audio input set noise-reduction"),
    "set_external_noise_reduction": (
        "POST",
        "audio/external-input/noise-reduction",
        "audio external-input set noise-reduction",
    ),
    "set_echo_cancellation": ("POST", "audio/input/echo-cancellation", "audio input set echo-cancellation"),
    "set_input_equalizer": ("POST", "audio/input/equalizer", "audio input set equalizer"),
    "set_output_equalizer": ("POST", "audio/output/equalizer", "audio output set equalizer"),
    "get_system_info": ("GET", None, "system get sys-info"),
    "get_network_info": ("GET", None, "network get info"),
    "set_bluetooth": ("POST", None, "bluetooth set"),
    "set_room_mode": ("POST", "splitroom/status", "splitroom set status"),
}


def _require(valid, message):
    if not valid:
        raise Refused(message)


def _text(value):
    return str(value or "").strip()


def _sn(value):
    serial = _text(value) if isinstance(value, str) else ""
    _require(_SERIAL.fullmatch(serial), "RoomConnect returned a missing or invalid serial number.")
    return serial


def _number(value):
    try:
        if not isinstance(value, bool) and math.isfinite(float(value)):
            return float(value)
    except (ValueError, TypeError, OverflowError):
        pass
    raise Refused("Expected a finite number from the camera or audio device.")


def _integer(value, low, high):
    number = _number(value)
    _require(number.is_integer() and low <= number <= high, f"Enter a whole number from {low} to {high}.")
    return int(number)


def _switch(value):
    states = {"on": "on", "true": "on", "1": "on", "off": "off", "false": "off", "0": "off"}
    try:
        return states[str(value).strip().lower()]
    except KeyError as exc:
        raise Refused("Choose on or off.") from exc


def _rejection(data, status):
    code = str(data.get("error-code", ""))
    number = int(code) if re.fullmatch(r"[0-9]{1,8}", code) else None
    reason = _ERRORS.get(number, "RoomConnect refused the request.")
    return Refused(f"{reason} (Code {number or status})", number)


def _response_body(response):
    body = response.json_data
    if isinstance(body, dict):
        _check_api_error(body, response.status_code)
    if response.status_code == 401:
        raise Refused(_LOGIN_ERROR, 10009)
    if response.status_code == 403:
        raise Refused(_ERRORS[10006], 10006)
    _require(
        isinstance(body, dict),
        f"Expected a RoomConnect response. Check the service port (HTTP {response.status_code}).",
    )
    return body


def _check_api_error(body, status):
    # A permission denial must not turn into a second attempt at a write.
    for part in (body.get("data"), body):
        if isinstance(part, dict) and "error-code" in part:
            raise _rejection(part, status)


def _payload(response):
    body = _response_body(response)
    data = body.get("data", {})
    _require(isinstance(data, dict), "Unexpected RoomConnect response data.")
    if not response.ok or str(body.get("status")).strip() != "200":
        raise _rejection(data, response.status_code)
    return data


def _audio_ack(response):
    # Some successful audio writes have a trailing comma after the sole status field.
    # Accept only that form. Mute and PC volume still have their own readback.
    if response.status_code != 200 or response.json_data is not None:
        return False
    return re.fullmatch(r'\s*\{\s*"status"\s*:\s*200\s*,\s*\}\s*', response.text) is not None


def _connection_fault(exc):
    # A meeting or request limit can clear without editing the project.
    reasons = {10004: "connection_refused", 10010: "connection_refused", 10006: "auth_failed"}
    return ConnectionFaultError(str(exc), code=reasons.get(exc.code, "invalid_config"))


def _check_target(body, response):
    target = (body or {}).get("sn")
    if target and _sn(response.get("sn", target)) != target:
        raise Refused("RoomConnect replied for a different device.")


def _confirm_write(command, sent, reply):
    # Socket echoes a write. A matching verb alone cannot tell a move from
    # its stop, or one camera's preset from another's.
    for key, expected in sent.items():
        actual = reply.get(key)
        _require(_confirmed_value(expected, actual), f"RoomConnect did not confirm {command} ({key}).")


def _confirmed_value(expected, actual):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            _confirmed_value(value, actual.get(key)) for key, value in expected.items()
        )
    if isinstance(expected, str):
        return expected == _text(actual)
    if isinstance(expected, list):
        # EQ levels are integers. Plain list equality treats false as zero.
        return json.dumps(actual) == json.dumps(expected)
    return not isinstance(actual, bool) and actual == expected


def _socket_result(line, command):
    prefix, opening, payload = line.partition("{")
    if " ".join(prefix.split()) != command or not opening:
        raise Refused(f"RoomConnect did not confirm {command}.")
    try:
        data = json.loads(opening + payload)
    except ValueError as exc:
        raise Refused(f"Unreadable response to {command}.") from exc
    if "error-code" in data:
        raise _rejection(data, "Socket")
    return data


def _password(config):
    password = config.get("password") or ""
    if not password or re.search(r"[\r\n]", password):
        raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed")
    return password


def _token_value(data):
    token = data.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token.strip()):
        raise ConnectionFaultError("RoomConnect did not return a sign-in token.", code="invalid_config")
    return token.strip()


def _check_param(key, param, params):
    if key not in params:
        if param.get("required"):
            raise ValueError(f"Select {param['label']}.")
        return
    if param["type"] != "enum":
        return
    choices = [item["value"] if isinstance(item, dict) else item for item in param["values"]]
    if params[key] not in choices:
        raise ValueError(f"Choose a listed value for {param['label']}.")


def _audio_reading(op, data):
    if op == "get_volume":
        return "volume", _integer(data.get("value"), 0, 100)
    if op == "get_mute":
        return "mic_muted", _switch(data.get("status")) == "on"
    value = _text(data.get("status"))
    _require(value in ("available", "in_use", "disconnected", "unknown"), "Unknown BYOD extender response.")
    return "byod_status", value


def _inset_options(params):
    options = {"small-screen-position": params["corner"], "small-screen-size": params["size"]}
    for key, field in (("main_view", "main-screen-type"), ("inset_view", "second-screen-type")):
        view = params.get(key, "unchanged")
        if view != "unchanged":
            options[field] = view
    return options


def _camera_mode(model, mode):
    if model in _MODES and mode not in _MODES[model]:
        raise Refused("This camera does not support the selected mode.")
    return {"type": mode}


def _preset(model, slot):
    if model in ("UVC40", "SMARTVISION40"):
        raise Refused("This camera does not list numbered presets.")
    limit = 9 if model.startswith(("UVC", "AVHUB")) else 99
    return {"id": _integer(slot, 1, limit)}


def _rows(data, key):
    values = data.get(key)
    if not isinstance(values, list):
        raise Refused(f"RoomConnect returned an incomplete {key}.")
    return values


def _inventory(data):
    return {
        _sn(item.get("serialnumber")): item
        for item in _rows(data, "device-list")
        if isinstance(item, dict) and item.get("serialnumber")
    }


def _distinguish_cameras(cameras):
    counts = Counter(c["name"].casefold() for c in cameras.values())
    for serial, camera in cameras.items():
        if counts[camera["name"].casefold()] > 1:
            camera["name"] = f"{camera['name']} ({serial})"


def _identity(serial, device):
    return {
        "model": _text(device.get("model")),
        "firmware": _text(device.get("firmware")),
        "hardware": _text(device.get("hardware")),
        "serial_number": serial,
        "mac": _text(device.get("mac") or device.get("macaddress")),
    }


def _tracking(op, params):
    if op == "link_microphone":
        return {"type": "mic-camera-linkage", "miccamlinkage-program": params["program"]}
    if op == "set_intellifocus":
        orientation = params["orientation"]
        count = _integer(params["count"], 1, 4)
        if orientation == "horizontal" and count not in (1, 4):
            raise Refused("For two or three speakers, select Vertical. Horizontal supports one or four.")
        count_key = "hor_display_number" if orientation == "horizontal" else "ver_display_number"
        return {
            "type": "multi-camera-intellifocus",
            "multi-camera-intellifocus-info": {"layout_ornt": orientation, count_key: count},
        }
    return {"type": params["mode"]}


_AUDIO_FIELDS = {
    "gain": "gain-value",
    "attenuation": "attenuation-value",
    "rca": "rca-value",
    "line": "line-value",
    "level": "level",
    "delay_ms": "delay-value",
}
_INTENSITY = {"low": 0, "medium": 1, "high": 2}
_AUDIO_COMMANDS = (
    "set_input_gain",
    "set_output_gain",
    "set_noise_reduction",
    "set_external_noise_reduction",
    "set_echo_cancellation",
    "set_input_equalizer",
    "set_output_equalizer",
)


_AUDIO_WRITES = {_API[op][:2] for op in (*_AUDIO_COMMANDS, "mute", "set_volume")}


def _audio_numbers(spec, params):
    body = {}
    for key, field in _AUDIO_FIELDS.items():
        if key in spec and params.get(key) not in (None, ""):
            bounds = spec[key]
            body[field] = _integer(params[key], bounds["min"], bounds["max"])
    return body


def _equalizer(op, params):
    mode = params["mode"]
    bands = _text(params.get("bands"))
    body = {"mode": mode}
    if not bands:
        return body
    _require(mode == "custom", "Choose Custom before entering individual EQ levels.")
    values = bands.split(",")
    # Preserve the supplied band count. Never move a value to a different frequency.
    counts = {"set_input_equalizer": (9, 10, 11), "set_output_equalizer": (10, 11)}[op]
    if len(values) not in counts:
        choices = ", ".join(map(str, counts))
        raise Refused(f"Enter EQ levels separated by commas. Allowed counts are {choices}.")
    body["frequency-range-list"] = [_integer(value.strip(), -12, 12) for value in values]
    return body


def _echo_settings(params):
    options = {}
    for key, field in (("suppression", "suppress-level"), ("reverb", "reverb-level")):
        value = params.get(key, "unchanged")
        if value != "unchanged":
            options[field] = _INTENSITY[value]
    manual = params.get("manual_delay", "unchanged")
    if manual == "off" and params.get("delay_ms") not in (None, ""):
        raise Refused("Clear the delay value or enable manual delay.")
    if manual != "unchanged":
        # This spelling is shared by both control APIs.
        options["manual-dalay"] = manual
    return options


def _noise_settings(params, body):
    ai = params.get("ai_mode", "unchanged")
    if ai != "unchanged":
        body["ai-mode"] = ai
    _require(body, "Choose AI noise reduction, a suppression level or both.")
    return body


def _audio_body(op, spec, params):
    body = _audio_numbers(spec, params)
    if op == "set_noise_reduction":
        return _noise_settings(params, body)
    enabled = _switch(params["enabled"])
    if op == "set_external_noise_reduction":
        return {"level": int(enabled == "on")}
    body["status"] = enabled
    if op == "set_echo_cancellation":
        body.update(_echo_settings(params))
    elif op in ("set_input_equalizer", "set_output_equalizer"):
        body.update(_equalizer(op, params))
    return body


def _model_key(model):
    return re.sub("[^A-Z0-9]", "", _text(model).upper())


def _system_readings(reply):
    fields = {
        "system_model": "model",
        "system_hardware": "hardware",
        "system_firmware": "firmware",
        "system_serial": "serialnumber",
        "system_mac": "macaddress",
        "control_version": "cc-version",
        "system_vendor": "vendor",
    }
    values = {key: _text(reply.get(field)) for key, field in fields.items()}
    _require(any(values.values()), "RoomConnect returned no system information.")
    return values


def _interface(row):
    _require(isinstance(row, dict), "RoomConnect returned an incomplete network interface.")
    port = _integer(row.get("port-type"), 0, 4)
    mode = _integer(row.get("mode"), 0, 2)
    port_name = ("Wired 1", "Wired 2", "Wireless", "Access point", "LAN")[port]
    ip_version = ("IPv4", "IPv6", "IPv4 and IPv6")[mode]
    return f"{port}-{mode}", {
        "name": f"{port_name} ({ip_version})",
        "ip_version": ip_version,
        "addressing": ("Dynamic", "Static")[_integer(row.get("type"), 0, 1)],
        "address": _text(row.get("ip")),
        "mask": _text(row.get("mask")),
        "gateway": _text(row.get("gateway")),
        "primary_dns": _text(row.get("primary-dns")),
        "secondary_dns": _text(row.get("second-dns")),
    }


def _interfaces(reply):
    rows = _rows(reply, "network-list")
    interfaces = dict(map(_interface, rows))
    _require(len(interfaces) == len(rows), "RoomConnect returned duplicate network interfaces.")
    return interfaces


class YealinkRoomConnectDriver(BaseDriver):
    """Control one RoomConnect instance and its attached equipment."""

    DRIVER_INFO = {  # noqa: RUF012 - the catalog reads this literal
        "id": "yealink_roomconnect",
        "name": "Yealink RoomConnect",
        "manufacturer": "Yealink",
        "category": "video",
        "version": "1.3.0",
        "verified": False,
        "author": "OpenAVC",
        "transport": "tcp",
        "transports": ["tcp", "http"],
        "ports": [6024, 443],
        "protocols": ["tcp", "https"],
        "discovery": {
            # Only probe on platforms that check for a login prompt first.
            "requires": "0.38.0",
            # AVHub and MeetingBar also list cameras. Only the room PC
            # supports both this list and the system hardware query.
            "tcp_probe": {
                "port": 6024,
                "send_ascii": "camera get list\r\n",
                "expect_regex": r'(?im)^camera get list\s*\{\s*"sn-list"\s*:\s*\[[^\[\]{}\r\n]*\]\s*\}',
                "then": {
                    "send_ascii": "system get sys-info\r\n",
                    "expect_regex": (
                        r'(?im)^system get sys-info\s*\{(?![^{}\r\n]*"error-code")'
                        r'(?=[^{}\r\n]*"vendor"\s*:\s*"Yealink")[^{}\r\n]*"model"\s*:\s*"[^"]+"[^{}\r\n]*\}'
                    ),
                    "timeout_ms": 1500,
                },
                "extract_manufacturer": "Yealink",
                "extract": {
                    "model": {"regex": r'"model"\s*:\s*"([^"]+)"'},
                    "firmware": {"regex": r'"firmware"\s*:\s*"([^"]+)"'},
                },
                "timeout_ms": 1500,
            },
            "port_open": [6024],
            "hostname": [r"(?:^|[-_.])(?:room[-_]?connect)(?:[-_.]|$)"],
            "manufacturer_alias": ["Yealink"],
        },
        "web_ui": False,
        "description": "Controls the cameras and audio devices attached to a Windows PC running Yealink "
        "RoomConnect for Microsoft Teams Rooms or Zoom Rooms. Select cameras by name, "
        "recall presets, arrange IntelliFocus speakers, tune audio and check BYOD extender status.",
        "source_url": "https://support.yealink.com/docs/yealink-roomconnect/socket-api/39e11bf463fe43ae9804e8e61c5e4e6d",
        "tags": [
            "roomconnect",
            "mvc",
            "zvc",
            "mcore",
            "teams-rooms",
            "zoom-rooms",
            "ptz",
            "byod",
            "intellifocus",
            "equalizer",
            "audio",
        ],
        "help": {
            "overview": "Select a camera by name for pan, tilt, zoom, framing and presets. The "
            "microphone and volume controls apply to the input and output selected on the "
            "PC. Choose the attached device for audio tuning. Available controls depend on "
            "the model. Camera modes, layouts, audio tuning and room combining have no "
            "status readback. System information, network interfaces and Bluetooth require Socket.",
            "setup": "On the Windows room PC, enable Central Control and Socket API in RoomConnect. "
            "Enter the PC address in OpenAVC and leave Socket (TCP) on port 6024. "
            "Enter the Socket password if required. Use Socket on a trusted network because "
            "it sends the password in plain text. For HTTPS, enable HTTPS API in RoomConnect, "
            "choose HTTPS in OpenAVC, change the port to 443 or the configured HTTPS port "
            "and enter the HTTPS password. Use Refresh devices after changing equipment. "
            "Check the serial number if two camera names match. Use one control path per camera. "
            "If RoomConnect controls the camera, leave its direct and AVHub controls unused.",
        },
        "compatible_models": [
            {
                "manufacturer": "Yealink",
                "models": ["RoomConnect"],
                "confidence": "untested",
                "notes": "Windows room PC running Yealink RoomConnect. Connect to the PC "
                "for attached peripherals.",
            }
        ],
        "default_config": {
            "host": "",
            "ssl": False,
            "transport": "tcp",
            "port": 6024,
            "password": "",
            "verify_ssl": True,
            "byod_sn": "",
            "room_sn": "",
            "poll_interval": 5,
        },
        "config_schema": {
            "host": {
                "type": "string",
                "label": "Room PC address",
                "required": True,
                "description": "IP address or host name of the Windows PC running Yealink RoomConnect.",
            },
            "transport": {
                "type": "enum",
                "label": "Control API",
                "values": [{"value": "tcp", "label": "Socket (TCP)"}, {"value": "http", "label": "HTTPS"}],
                "default": "tcp",
                "description": "Enable the matching API under Central Control in RoomConnect. "
                "Socket sends unencrypted commands and passwords. HTTPS uses an encrypted connection.",
            },
            "port": {
                "type": "integer",
                "label": "Control port",
                "default": 6024,
                "min": 1,
                "max": 65535,
                "description": "Use 6024 for Socket. For HTTPS, enter 443 or the HTTPS port set on the PC.",
            },
            "password": {
                "type": "string",
                "label": "Control password",
                "default": "",
                "secret": True,
                "description": "Use the password for the selected API. Leave blank if Socket "
                "password authentication is off.",
            },
            "verify_ssl": {
                "type": "boolean",
                "label": "Verify HTTPS certificate",
                "default": True,
                "advanced": True,
                "description": "Check that the certificate is trusted and matches "
                "the room PC. Turn off only for a known device on "
                "a trusted network.",
            },
            "byod_sn": {
                "type": "string",
                "label": "BYOD extender serial number",
                "default": "",
                "advanced": True,
                "description": "Leave blank to follow the single MVC-BYOD-Extender "
                "in the device list. Enter its serial number if there "
                "are several or it is missing from the list.",
            },
            "room_sn": {
                "type": "string",
                "label": "Room partition requester ID",
                "default": "",
                "advanced": True,
                "description": "Requester serial number for an existing divisible "
                "room setup. Leave blank to prevent room changes.",
            },
            "poll_interval": {
                "type": "integer",
                "label": "Poll interval (seconds)",
                "default": 5,
                "min": 1,
                "max": 3600,
                "description": "Read PC audio, camera positions and BYOD "
                "status at this interval. Recheck the roster on "
                "the first poll after 30 seconds.",
            },
        },
        "state_variables": {
            "mic_muted": {
                "type": "boolean",
                "label": "Microphone muted",
                "control": True,
                "cloud_priority": "high",
            },
            "volume": {
                "type": "integer",
                "label": "Volume",
                "control": True,
                "cloud_priority": "high",
                "min": 0,
                "max": 100,
                "step": 1,
            },
            "camera_count": {"type": "integer", "label": "Cameras"},
            "device_count": {"type": "integer", "label": "Connected peripherals"},
            "byod_status": {
                "type": "enum",
                "label": "BYOD extender",
                "values": ["available", "in_use", "disconnected", "unknown"],
                "help": "Use in_use to detect a laptop session. Unknown means the current "
                "status is unavailable. Check the extender and the connection to the PC.",
            },
            "system_vendor": {"type": "string", "label": "System vendor", "cloud_priority": "low"},
            "system_model": {"type": "string", "label": "System model", "cloud_priority": "low"},
            "system_firmware": {"type": "string", "label": "System firmware", "cloud_priority": "low"},
            "system_hardware": {"type": "string", "label": "System hardware", "cloud_priority": "low"},
            "system_serial": {"type": "string", "label": "System serial number", "cloud_priority": "low"},
            "system_mac": {"type": "string", "label": "System MAC address", "cloud_priority": "low"},
            "control_version": {
                "type": "string",
                "label": "Central Control version",
                "cloud_priority": "low",
            },
            "audio_device_options": {
                "type": "string",
                "label": "Audio device choices",
                "help": "Models and serial numbers from the RoomConnect device and camera lists.",
            },
            "interface_count": {"type": "integer", "label": "Network interfaces"},
            "last_error": {"type": "string", "label": "Last error"},
        },
        "child_entity_types": {
            "camera": {
                "label": "Camera",
                "label_plural": "Cameras",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["model", "pan", "tilt", "zoom"],
                "state_variables": {
                    "name": {"type": "string", "label": "Camera name"},
                    "model": {"type": "string", "label": "Model"},
                    "firmware": {"type": "string", "label": "Firmware", "cloud_priority": "low"},
                    "hardware": {"type": "string", "label": "Hardware"},
                    "mac": {"type": "string", "label": "MAC address"},
                    "serial_number": {"type": "string", "label": "Serial number"},
                    "address": {"type": "string", "label": "IP address"},
                    "pan": {
                        "type": "number",
                        "label": "Pan",
                        "cloud_priority": "low",
                        "help": "Coordinate reported by the camera. Limits vary by model and zoom.",
                    },
                    "tilt": {
                        "type": "number",
                        "label": "Tilt",
                        "cloud_priority": "low",
                        "help": "Coordinate reported by the camera. Limits vary by model and zoom.",
                    },
                    "zoom": {
                        "type": "number",
                        "label": "Zoom",
                        "cloud_priority": "low",
                        "help": "Coordinate reported by the camera. Limits vary by model and zoom.",
                    },
                },
            },
            "interface": {
                "label": "Network interface",
                "label_plural": "Network interfaces",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["address", "gateway", "addressing"],
                "state_variables": {
                    "name": {"type": "string", "label": "Interface", "cloud_priority": "low"},
                    "addressing": {"type": "string", "label": "Address assignment", "cloud_priority": "low"},
                    "ip_version": {"type": "string", "label": "IP version", "cloud_priority": "low"},
                    "address": {"type": "string", "label": "IP address", "cloud_priority": "low"},
                    "mask": {"type": "string", "label": "Subnet mask", "cloud_priority": "low"},
                    "gateway": {"type": "string", "label": "Gateway", "cloud_priority": "low"},
                    "primary_dns": {"type": "string", "label": "Primary DNS", "cloud_priority": "low"},
                    "secondary_dns": {"type": "string", "label": "Secondary DNS", "cloud_priority": "low"},
                },
            },
            "peripheral": {
                "label": "Peripheral",
                "label_plural": "Other peripherals",
                "id_format": {"type": "string"},
                "label_field": "model",
                "summary_fields": ["serial_number", "firmware"],
                "state_variables": {
                    "model": {"type": "string", "label": "Model"},
                    "firmware": {"type": "string", "label": "Firmware", "cloud_priority": "low"},
                    "hardware": {"type": "string", "label": "Hardware"},
                    "mac": {"type": "string", "label": "MAC address"},
                    "serial_number": {"type": "string", "label": "Serial number"},
                },
            },
        },
        "commands": {
            "refresh": {
                "label": "Refresh devices",
                "help": "Reloads devices, audio, positions and BYOD status. A partial refresh "
                "keeps valid readings and reports the failure. Use Stop on Error in a macro "
                "that depends on these readings.",
            },
            "mute_on": {
                "label": "Mute microphone",
                "help": "Mutes the input selected on the room PC.",
                "sets": {"mic_muted": True},
            },
            "mute_off": {
                "label": "Unmute microphone",
                "help": "Unmutes the input selected on the room PC.",
                "sets": {"mic_muted": False},
            },
            "set_volume": {
                "label": "Set volume",
                "help": "Changes the volume of the output selected on the room PC.",
                "params": {
                    "volume": {"type": "integer", "label": "Volume", "min": 0, "max": 100, "required": True}
                },
                "sets": {"volume": "{volume}"},
            },
            "get_volume": {
                "label": "Get volume",
                "help": "Reads the volume of the output selected on the room PC.",
                "query_for": "volume",
            },
            "get_mute": {
                "label": "Get microphone mute",
                "help": "Checks whether the selected microphone is muted.",
                "query_for": "mic_muted",
            },
            "camera_move": {
                "label": "Move camera",
                "help": "Pans or tilts the selected camera. Send Stop on release.",
                "params": {
                    "camera": {
                        "type": "child_id",
                        "label": "Camera",
                        "child_type": "camera",
                        "required": True,
                    },
                    "direction": {
                        "type": "enum",
                        "label": "Direction",
                        "values": ["up", "down", "left", "right", "stop"],
                        "required": True,
                    },
                },
            },
            "camera_zoom": {
                "label": "Zoom camera",
                "help": "Zooms in or out. Send Stop on release.",
                "params": {
                    "camera": {
                        "type": "child_id",
                        "label": "Camera",
                        "child_type": "camera",
                        "required": True,
                    },
                    "direction": {
                        "type": "enum",
                        "label": "Direction",
                        "values": ["in", "out", "stop"],
                        "required": True,
                    },
                },
            },
            "get_position": {
                "label": "Get camera position",
                "help": "Reads the current pan, tilt and zoom coordinates of the selected camera.",
                "params": {
                    "camera": {
                        "type": "child_id",
                        "label": "Camera",
                        "child_type": "camera",
                        "required": True,
                    }
                },
            },
            "set_position": {
                "label": "Set camera position",
                "help": "Moves the camera to the supplied coordinates. Use values "
                "previously read from that camera.",
                "params": {
                    "camera": {
                        "type": "child_id",
                        "label": "Camera",
                        "child_type": "camera",
                        "required": True,
                    },
                    "x": {"type": "number", "label": "Pan (X)", "required": True},
                    "y": {"type": "number", "label": "Tilt (Y)", "required": True},
                    "z": {"type": "number", "label": "Zoom (Z)", "required": True},
                },
            },
            "recall_preset": {
                "label": "Recall camera preset",
                "help": "Moves the selected camera to its saved shot.",
                "params": {
                    "camera": {
                        "type": "child_id",
                        "label": "Camera",
                        "child_type": "camera",
                        "required": True,
                    },
                    "preset": {
                        "type": "integer",
                        "label": "Preset",
                        "min": 1,
                        "max": 99,
                        "help": "Use 1 to 9 on UVC cameras. Other models can use up to 99.",
                        "required": True,
                    },
                },
            },
            "save_preset": {
                "label": "Save camera preset",
                "help": "Saves the current shot in the selected camera's preset slot.",
                "params": {
                    "camera": {
                        "type": "child_id",
                        "label": "Camera",
                        "child_type": "camera",
                        "required": True,
                    },
                    "preset": {
                        "type": "integer",
                        "label": "Preset",
                        "min": 1,
                        "max": 99,
                        "help": "Use 1 to 9 on UVC cameras. Other models can use up to 99.",
                        "required": True,
                    },
                },
                "confirm": "Replace the shot saved in this preset?",
            },
            "set_camera_mode": {
                "label": "Set camera mode",
                "help": "Changes camera framing or tracking. Choose Manual PTZ "
                "for manual movement. Available modes depend on the "
                "camera.",
                "params": {
                    "camera": {
                        "type": "child_id",
                        "label": "Camera",
                        "child_type": "camera",
                        "required": True,
                    },
                    "mode": {
                        "type": "enum",
                        "label": "Mode",
                        "values": [
                            {"value": "ptz", "label": "Manual PTZ"},
                            {"value": "auto-frame", "label": "Auto framing"},
                            {"value": "speaker-tracking", "label": "Speaker tracking"},
                            {"value": "presenter-tracking", "label": "Presenter tracking"},
                            {"value": "intellifocus", "label": "IntelliFocus"},
                            {"value": "multi-screen", "label": "Multi-screen"},
                            {"value": "multi-stream-intelliframe", "label": "Multi-stream IntelliFrame"},
                            {"value": "virtual-background", "label": "Virtual background"},
                            {"value": "view-cropping", "label": "View cropping"},
                            {"value": "smart-gallery", "label": "Smart gallery"},
                            {"value": "pip", "label": "Picture in picture"},
                            {"value": "multi-pip", "label": "Multi-picture in picture"},
                        ],
                        "required": True,
                    },
                },
            },
            "set_keep_awake": {
                "label": "Keep camera awake",
                "help": "Prevents the camera from sleeping while enabled.",
                "params": {
                    "camera": {
                        "type": "child_id",
                        "label": "Camera",
                        "child_type": "camera",
                        "required": True,
                    },
                    "enabled": {"type": "boolean", "label": "Enabled", "required": True},
                },
            },
            "set_video_fence": {
                "label": "Enable video fence",
                "help": "Turns the camera’s configured tracking boundary on or off.",
                "params": {
                    "camera": {
                        "type": "child_id",
                        "label": "Camera",
                        "child_type": "camera",
                        "required": True,
                    },
                    "enabled": {"type": "boolean", "label": "Enabled", "required": True},
                },
            },
            "set_tracking": {
                "label": "Set multi-camera tracking",
                "help": "Changes how cameras track speakers across the space.",
                "params": {
                    "mode": {
                        "type": "enum",
                        "label": "Tracking",
                        "values": [
                            {"value": "close", "label": "Off"},
                            {"value": "multi-camera-intellifocus", "label": "Multi-camera IntelliFocus"},
                            {"value": "multi-stream-intelliframe", "label": "Multi-stream IntelliFrame"},
                            {
                                "value": "multi-camera-speaker-tracking",
                                "label": "Multi-camera speaker tracking",
                            },
                        ],
                        "required": True,
                    }
                },
            },
            "link_microphone": {
                "label": "Link microphone to cameras",
                "help": "Select a program already configured in the space. For CM50 Preset Recall, "
                "set up pickup areas, camera presets and the default view in Room Designer first. "
                "This AV ONE 1.0 mode excludes divisible rooms and sound reinforcement.",
                "params": {
                    "program": {
                        "type": "enum",
                        "label": "Program",
                        "values": [
                            "Shure MXA920",
                            "YAMAHA RM-CG",
                            "Sennheiser TCC2",
                            "Yealink Microphone",
                            "Yealink CM50 Preset Recall",
                        ],
                        "required": True,
                    }
                },
            },
            "set_layout": {
                "label": "Set camera layout",
                "help": "Shows the chosen camera in the first position. Use Place "
                "camera to fill the other positions.",
                "params": {
                    "camera": {
                        "type": "child_id",
                        "label": "Camera",
                        "child_type": "camera",
                        "required": True,
                    },
                    "layout": {
                        "type": "enum",
                        "label": "Layout",
                        "values": [
                            {"value": "fullscreen", "label": "Full screen"},
                            {"value": "div2", "label": "2 equal views"},
                            {"value": "div3", "label": "3 equal views"},
                            {"value": "div4", "label": "4 equal views"},
                            {"value": "div5", "label": "5 equal views"},
                            {"value": "div6", "label": "6 equal views"},
                            {"value": "div7", "label": "7 equal views"},
                            {"value": "div8", "label": "8 equal views"},
                            {"value": "div9", "label": "9 equal views"},
                            {"value": "1x1", "label": "1 large + 1 small"},
                            {"value": "1x2", "label": "1 large + 2 small"},
                            {"value": "1x3", "label": "1 large + 3 small"},
                            {"value": "1x4", "label": "1 large + 4 small"},
                            {"value": "1x5", "label": "1 large + 5 small"},
                            {"value": "1x6", "label": "1 large + 6 small"},
                            {"value": "1x7", "label": "1 large + 7 small"},
                            {"value": "1x8", "label": "1 large + 8 small"},
                        ],
                        "required": True,
                    },
                },
            },
            "place_camera": {
                "label": "Place camera",
                "help": "Places a camera in the current layout, starting at position 0.",
                "params": {
                    "camera": {
                        "type": "child_id",
                        "label": "Camera",
                        "child_type": "camera",
                        "required": True,
                    },
                    "position": {
                        "type": "integer",
                        "label": "Position",
                        "min": 0,
                        "max": 8,
                        "help": "Start at 0 for the first camera. Count from left to right.",
                        "required": True,
                    },
                },
            },
            "picture_in_picture": {
                "label": "Picture in picture",
                "help": "Shows the second camera in a corner of the main view.",
                "params": {
                    "main": {
                        "type": "child_id",
                        "label": "Main camera",
                        "child_type": "camera",
                        "required": True,
                    },
                    "inset": {
                        "type": "child_id",
                        "label": "Inset camera",
                        "child_type": "camera",
                        "required": True,
                    },
                    "corner": {
                        "type": "enum",
                        "label": "Corner",
                        "values": ["top-left", "top-right", "bottom-left", "bottom-right"],
                        "required": True,
                    },
                    "size": {
                        "type": "enum",
                        "label": "Inset size",
                        "values": [
                            {"value": "one-fourth", "label": "One quarter"},
                            {"value": "one-ninth", "label": "One ninth"},
                        ],
                        "required": True,
                    },
                    "main_view": {
                        "type": "enum",
                        "label": "Main view",
                        "default": "unchanged",
                        "values": [
                            {"value": "unchanged", "label": "Use camera settings"},
                            {"value": "panorama", "label": "Panorama"},
                            {"value": "close-up", "label": "Close-up"},
                        ],
                    },
                    "inset_view": {
                        "type": "enum",
                        "label": "Inset view",
                        "default": "unchanged",
                        "values": [
                            {"value": "unchanged", "label": "Use camera settings"},
                            {"value": "panorama", "label": "Panorama"},
                            {"value": "auto-frame", "label": "Auto framing"},
                        ],
                    },
                },
            },
            "set_intellifocus": {
                "label": "Arrange IntelliFocus speakers",
                "help": "Enables multi-camera IntelliFocus on a compatible "
                "calibrated system. For two or three speakers choose "
                "Vertical.",
                "params": {
                    "orientation": {
                        "type": "enum",
                        "label": "Orientation",
                        "values": [
                            {"value": "horizontal", "label": "Horizontal (1 or 4)"},
                            {"value": "vertical", "label": "Vertical (1 to 4)"},
                        ],
                        "required": True,
                    },
                    "count": {"type": "integer", "label": "Speakers", "min": 1, "max": 4, "required": True},
                },
            },
            "set_volume_type": {
                "label": "Set ring or talk volume",
                "help": "Targets ringing or call audio. The PC volume reading does "
                "not report separate levels for these two choices.",
                "params": {
                    "channel": {
                        "type": "enum",
                        "label": "Volume type",
                        "values": [{"value": "idle", "label": "Ring"}, {"value": "talk", "label": "Talk"}],
                        "required": True,
                    },
                    "volume": {"type": "integer", "label": "Volume", "min": 0, "max": 100, "required": True},
                },
            },
            "set_input_gain": {
                "label": "Set input gain",
                "help": "Controls input gain on the selected device. RCA and line "
                "input values apply to AVHub. Leave unused values blank.",
                "params": {
                    "device": {
                        "type": "string",
                        "label": "Audio device",
                        "required": True,
                        "options_state": "audio_device_options",
                        "help": "Choose a connected device that supports "
                        "this control. Check the model and "
                        "serial number.",
                    },
                    "enabled": {"type": "boolean", "label": "Enabled", "required": True},
                    "gain": {"type": "integer", "label": "Gain", "min": -30, "max": 30},
                    "attenuation": {"type": "integer", "label": "Attenuation", "min": -30, "max": 30},
                    "rca": {"type": "integer", "label": "AVHub RCA input", "min": -12, "max": 40},
                    "line": {"type": "integer", "label": "AVHub line input", "min": -12, "max": 40},
                },
            },
            "set_output_gain": {
                "label": "Set output gain",
                "help": "Controls output gain on the selected device. Leave unused values blank.",
                "params": {
                    "device": {
                        "type": "string",
                        "label": "Audio device",
                        "required": True,
                        "options_state": "audio_device_options",
                        "help": "Choose a connected device that "
                        "supports this control. Check the model "
                        "and serial number.",
                    },
                    "enabled": {"type": "boolean", "label": "Enabled", "required": True},
                    "gain": {"type": "integer", "label": "Gain", "min": -30, "max": 30},
                    "attenuation": {"type": "integer", "label": "Attenuation", "min": -30, "max": 30},
                    "line": {"type": "integer", "label": "Line output", "min": -50, "max": 30},
                },
            },
            "set_noise_reduction": {
                "label": "Set input noise reduction",
                "help": "Choose AI noise reduction, a suppression level or both. "
                "Four-level devices use 0 for off and 1 to 3 for weak to "
                "strong. Three-level devices use 0 to 2 for weak to "
                "strong.",
                "params": {
                    "device": {
                        "type": "string",
                        "label": "Audio device",
                        "required": True,
                        "options_state": "audio_device_options",
                        "help": "Choose a connected device that "
                        "supports this control. Check the "
                        "model and serial number.",
                    },
                    "ai_mode": {
                        "type": "enum",
                        "label": "AI noise reduction",
                        "values": [
                            {"value": "unchanged", "label": "Leave unchanged"},
                            {"value": "on", "label": "On"},
                            {"value": "off", "label": "Off"},
                        ],
                        "default": "unchanged",
                    },
                    "level": {"type": "integer", "label": "Suppression level", "min": 0, "max": 3},
                },
            },
            "set_external_noise_reduction": {
                "label": "Set external input noise reduction",
                "help": "Enables or disables noise reduction on the external audio input.",
                "params": {
                    "device": {
                        "type": "string",
                        "label": "Audio device",
                        "required": True,
                        "options_state": "audio_device_options",
                        "help": "Choose a connected device "
                        "that supports this "
                        "control. Check the model "
                        "and serial number.",
                    },
                    "enabled": {"type": "boolean", "label": "Enabled", "required": True},
                },
            },
            "set_echo_cancellation": {
                "label": "Set echo cancellation",
                "help": "Sets echo cancellation on the selected device. "
                "Optional controls adjust suppression, room reverb and "
                "manual delay.",
                "params": {
                    "device": {
                        "type": "string",
                        "label": "Audio device",
                        "required": True,
                        "options_state": "audio_device_options",
                        "help": "Choose a connected device that "
                        "supports this control. Check the "
                        "model and serial number.",
                    },
                    "enabled": {"type": "boolean", "label": "Enabled", "required": True},
                    "suppression": {
                        "type": "enum",
                        "label": "Suppression",
                        "values": [
                            {"value": "unchanged", "label": "Leave unchanged"},
                            {"value": "low", "label": "Low"},
                            {"value": "medium", "label": "Medium"},
                            {"value": "high", "label": "High"},
                        ],
                        "default": "unchanged",
                    },
                    "reverb": {
                        "type": "enum",
                        "label": "Room reverb",
                        "values": [
                            {"value": "unchanged", "label": "Leave unchanged"},
                            {"value": "low", "label": "Low"},
                            {"value": "medium", "label": "Medium"},
                            {"value": "high", "label": "High"},
                        ],
                        "default": "unchanged",
                    },
                    "manual_delay": {
                        "type": "enum",
                        "label": "Manual delay",
                        "values": [
                            {"value": "unchanged", "label": "Leave unchanged"},
                            {"value": "on", "label": "On"},
                            {"value": "off", "label": "Off"},
                        ],
                        "default": "unchanged",
                    },
                    "delay_ms": {"type": "integer", "label": "Delay (ms)", "min": -100, "max": 500},
                },
            },
            "set_input_equalizer": {
                "label": "Set input equalizer",
                "help": "Select a preset or Custom. Use ten levels for the listed "
                "bands. Only use nine or eleven levels if the device "
                "expects that count.",
                "params": {
                    "device": {
                        "type": "string",
                        "label": "Audio device",
                        "required": True,
                        "options_state": "audio_device_options",
                        "help": "Choose a connected device that "
                        "supports this control. Check the "
                        "model and serial number.",
                    },
                    "enabled": {"type": "boolean", "label": "Enabled", "required": True},
                    "mode": {
                        "type": "enum",
                        "label": "EQ mode",
                        "values": [
                            {"value": "bass-boost", "label": "Bass boost"},
                            {"value": "treble-boost", "label": "Treble boost"},
                            {"value": "vocal-boost", "label": "Vocal boost"},
                            {"value": "custom", "label": "Custom"},
                        ],
                        "required": True,
                    },
                    "bands": {
                        "type": "string",
                        "label": "Custom levels",
                        "help": "For Custom, enter integers from -12 "
                        "to 12 separated by commas. Band "
                        "order in Hz is 20, 63, 125, 250, "
                        "500, 1000, 2000, 4000, 8000, 20000. "
                        "Check the device’s band count. "
                        "Values are sent in order.",
                    },
                },
            },
            "set_output_equalizer": {
                "label": "Set output equalizer",
                "help": "Select a preset or Custom. Use ten levels for the "
                "listed bands. Only use eleven levels if the device "
                "expects that count.",
                "params": {
                    "device": {
                        "type": "string",
                        "label": "Audio device",
                        "required": True,
                        "options_state": "audio_device_options",
                        "help": "Choose a connected device that "
                        "supports this control. Check the "
                        "model and serial number.",
                    },
                    "enabled": {"type": "boolean", "label": "Enabled", "required": True},
                    "mode": {
                        "type": "enum",
                        "label": "EQ mode",
                        "values": [
                            {"value": "bass-boost", "label": "Bass boost"},
                            {"value": "treble-boost", "label": "Treble boost"},
                            {"value": "vocal-boost", "label": "Vocal boost"},
                            {"value": "custom", "label": "Custom"},
                        ],
                        "required": True,
                    },
                    "bands": {
                        "type": "string",
                        "label": "Custom levels",
                        "help": "For Custom, enter integers from "
                        "-12 to 12 separated by commas. "
                        "Band order in Hz is 20, 63, 125, "
                        "250, 500, 1000, 2000, 4000, 8000, "
                        "20000. Check the device’s band "
                        "count. Values are sent in "
                        "order.",
                    },
                },
            },
            "get_system_info": {
                "label": "Get system information (Socket)",
                "help": "Reads model, software, hardware, serial, MAC address, vendor "
                "and Central Control version on request. Requires Socket.",
            },
            "get_network_info": {
                "label": "Get network interfaces (Socket)",
                "help": "Refreshes the list of network interfaces, addresses, "
                "gateways and DNS servers on request. Requires Socket.",
            },
            "set_bluetooth": {
                "label": "Set Bluetooth (Socket)",
                "help": "Enables or disables Bluetooth. Disabling it may disconnect "
                "paired devices. Requires Socket.",
                "params": {"enabled": {"type": "boolean", "label": "Enabled", "required": True}},
            },
            "set_room_mode": {
                "label": "Set room mode",
                "help": "Use the configured requester ID to split or combine rooms. Check the "
                "camera list after the change. For separate AP08 audio, use Set layout and "
                "recall preset on the SkySound device.",
                "params": {
                    "mode": {
                        "type": "enum",
                        "label": "Room mode",
                        "values": ["independent", "merged", "master"],
                        "required": True,
                    }
                },
                "confirm": "Change how the rooms are combined? This can interrupt meetings.",
            },
        },
        "quick_actions": ["mute_on", "mute_off", "set_volume", "recall_preset"],
        "min_platform_version": "0.36.0",
    }

    def __init__(self, device_id, config, state, events):
        super().__init__(device_id, config, state, events)
        self._io = asyncio.Lock()
        self._sync = asyncio.Lock()
        self._devices = {}
        self._initial_inventory = None
        self._greeting = asyncio.Event()
        self._banner = ""
        self._token = ""
        self._login_failed = False
        # Simulation checks the TLS flag before the first connection.
        self.config["ssl"] = self.config.get("transport") == "http"
        self._socket = not self.config["ssl"]
        self._models = {}
        self._audio_devices = {}
        self._byod = ""
        self._refresh_at = 0.0

    async def _pre_connect(self):
        choice = self.config.get("transport") or self.DRIVER_INFO["transport"]
        if choice not in ("http", "tcp"):
            raise ConnectionFaultError("Choose HTTPS (http) or Socket (tcp).", code="invalid_config")
        self._socket = choice == "tcp"
        self._token = ""
        self._login_failed = False
        self._greeting.clear()
        self._banner = ""
        self._refresh_at = 0.0
        self.config.setdefault("port", 6024 if self._socket else 443)
        if not self._socket and not self.config.get("password"):
            raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed")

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
            try:
                inventory = _inventory(await self._request("devices"))
            except Refused as exc:
                raise _connection_fault(exc) from exc
            self._initial_inventory = inventory

    async def _initial_sync(self):
        await self.poll()

    async def _close_session(self):
        self._initial_inventory = None
        self._audio_devices = {}
        self.set_state("byod_status", "unknown")
        self._token = ""
        self._greeting.set()

    async def _socket_login(self):
        # Password authentication is optional. With it disabled there may
        # be no prompt. Never send the password to an unrecognized banner.
        try:
            await asyncio.wait_for(self._greeting.wait(), 1.5)
        except TimeoutError:
            return
        if self._banner != "Password:":
            return
        answer = await self._line(_password(self.config))
        if not answer.lower().replace(" ", "").startswith("welcomeyealinkcentralcontrol"):
            raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed")

    async def _line(self, line):
        try:
            result = await self.transport.send_and_wait((line + "\r\n").encode(), timeout=5.0)
        except (TimeoutError, asyncio.CancelledError):
            # A late reply carries no request ID and could be the next
            # camera's position. Do not reuse this stream.
            self._force_disconnect()
            raise
        return result.decode("utf-8", "replace").strip()

    async def _login(self):
        if self._login_failed:
            raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed")
        response = await self.transport.request(
            "POST", _PREFIX + "authentication", json_body={"password": self.config["password"]}
        )
        try:
            token = _token_value(_payload(response))
        except Refused as exc:
            if exc.code in (10007, 10008, 10009):
                self._login_failed = True
                raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed") from exc
            if exc.code == 10006:
                self._login_failed = True
            raise _connection_fault(exc) from exc
        self.redact_in_log(token)
        self._token = token

    async def _https(self, method, path, body):
        if self._login_failed:
            raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed")
        # Camera queries carry their serial number in a JSON GET body.
        response = await self.transport.request(
            method,
            _PREFIX + path,
            json_body=body,
            headers={"Authorization": "Bearer " + self._token},
        )
        if (method, path) in _AUDIO_WRITES and _audio_ack(response):
            return {}
        return _payload(response)

    async def _request(self, operation, body=None):
        if self.transport is None:
            raise ConnectionError("RoomConnect is disconnected.")
        method, path, command = _API[operation]
        if self._socket:
            response = await self._socket_command(command, body, method)
        elif path is None:
            raise Refused("This RoomConnect command requires Socket. The control API is set to HTTPS.")
        else:
            response = await self._with_token(method, path, body)
        _check_target(body, response)
        return response

    async def _socket_command(self, command, body, method):
        if body:
            command_line = command + " " + json.dumps(body, separators=(",", ":"))
        else:
            command_line = command
        response = _socket_result(await self._line(command_line), command)
        if method == "POST":
            _confirm_write(command, body, response)
        return response

    async def _with_token(self, method, path, body):
        # RoomConnect also uses 10007 for a rejected token on a business request.
        for renewed in (False, True):
            if renewed:
                await self._login()
            try:
                return await self._https(method, path, body)
            except Refused as exc:
                if exc.code not in (10007, 10008, 10009):
                    raise
                if renewed:
                    self._login_failed = True
                    raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed") from exc

    def _set_inventory(self, inventory):
        self._devices = inventory
        extenders = [sn for sn, d in inventory.items() if "BYODEXTENDER" in _model_key(d.get("model"))]
        default = extenders[0] if len(extenders) == 1 else ""
        self._byod = _text(self.config.get("byod_sn")) or default
        self._audio_devices = {
            sn: _text(info.get("model")) for sn, info in inventory.items() if sn not in extenders
        }
        self.set_state("device_count", len(inventory))

    def _roster(self, kind, records):
        for serial in set(self.list_children(kind)) - records.keys():
            self.deregister_child(kind, serial)
        for serial, values in records.items():
            if kind != "interface":
                values["online"] = True
            if self.is_child_registered(kind, serial):
                self.set_child_state_batch(kind, serial, values)
            else:
                self.register_child(kind, serial, initial_state=values)

    async def _camera_info(self, serial, notes):
        info = dict(self._devices.get(serial, {}))
        try:
            details = await self._request("detail", {"sn": serial})
            if _sn(details.get("sn")) != serial:
                raise Refused("Camera details returned a different serial number.")
            info.update(details)
        except Refused as exc:
            notes.append(f"Camera {serial}: {exc}")
        values = _identity(serial, info)
        values["address"] = _text(info.get("ip"))
        values["name"] = _text(info.get("name")) or f"{values['model'] or 'Camera'} {serial}"
        return values

    async def _refresh(self, notes):
        async with self._io:
            inventory, self._initial_inventory = self._initial_inventory, None
            if inventory is None:
                inventory = _inventory(await self._request("devices"))
            serials = dict.fromkeys(map(_sn, _rows(await self._request("cameras"), "sn-list")))
            self._set_inventory(inventory)
        cameras = {}
        for sn in serials:
            async with self._io:
                cameras[sn] = await self._camera_info(sn, notes)
        others = {sn: _identity(sn, d) for sn, d in self._devices.items() if sn not in cameras}
        _distinguish_cameras(cameras)
        self._roster("camera", cameras)
        self._roster("peripheral", others)
        self._audio_devices.update({sn: cam["model"] for sn, cam in cameras.items()})
        choices = [
            {"value": sn, "label": f"{model or 'Device'} ({sn})"} for sn, model in self._audio_devices.items()
        ]
        self.set_state("audio_device_options", json.dumps(choices))
        self._models = {sn: c["model"].upper().replace(" ", "") for sn, c in cameras.items()}
        self.set_state("camera_count", len(cameras))
        self._refresh_at = time.monotonic() + 30

    async def refresh_children(self):
        notes = []
        async with self._sync:
            await self._refresh(notes)
        self.set_state("last_error", " ".join(notes))
        return {"cameras": len(self._models), "peripherals": len(self.list_children("peripheral"))}

    async def _position(self, serial):
        data = await self._request("get_position", {"sn": serial})
        axes = {key: _number(data.get(axis)) for axis, key in _AXES.items()}
        self.set_child_state_batch("camera", serial, axes)
        return axes

    async def _read(self, op, serial=""):
        if op == "get_position":
            return await self._position(serial)
        if op == "byod" and not self._byod:
            self.set_state("byod_status", "unknown")
            return "unknown"
        body = {"sn": self._byod} if op == "byod" else None
        data = await self._request(op, body)
        key, value = _audio_reading(op, data)
        self.set_state(key, value)
        return value

    async def _poll_read(self, op, sn, notes):
        async with self._io:
            try:
                await self._read(op, sn)
            except Refused as exc:
                if op == "byod":
                    self.set_state("byod_status", "unknown")
                label = sn or _READ_LABELS[op]
                notes.append(f"{label}: {exc}")

    async def poll(self):
        await self._read_all(manual=False)

    async def _read_all(self, *, manual):
        async with self._sync:
            notes = []
            if manual:
                self._refresh_at = 0.0
                await self._refresh(notes)
            elif time.monotonic() >= self._refresh_at:
                try:
                    await self._refresh(notes)
                except Refused as exc:
                    notes.append(str(exc))
            for op in _READ_LABELS:
                await self._poll_read(op, "", notes)
            for sn in self._models:
                await self._poll_read("get_position", sn, notes)
            detail = " ".join(notes)
            self.set_state("last_error", detail)
            return detail

    async def _liveness_probe(self):
        async with self._io:
            try:
                await self._request("devices")
            except Refused:
                # A refusal is still a reply from the room PC.
                return

    def _camera(self, params, field="camera"):
        serial = _text(params.get(field))
        _require(
            serial in self._models, "Select a connected camera. Refresh devices if the list has changed."
        )
        return serial

    def _validated_params(self, command, params):
        spec = self.DRIVER_INFO["commands"].get(command)
        if not spec:
            raise ValueError(f"Unknown RoomConnect command: {command}")
        # Earlier OpenAVC versions can pass blank optional fields through.
        params = dict(params or {})
        for key, param in spec.get("params", {}).items():
            if "default" in param and params.get(key) in (None, ""):
                params[key] = param["default"]
            _check_param(key, param, params)
        return params

    def _camera_body(self, op, sn, params):
        model = self._models[sn]
        if op in ("camera_move", "camera_zoom"):
            return {"direction": params["direction"]}
        if op in ("save_preset", "recall_preset"):
            return _preset(model, params["preset"])
        if op == "set_position":
            return {axis: _number(params[axis]) for axis in _AXES}
        if op == "set_camera_mode":
            return _camera_mode(model, params["mode"])
        if op == "place_camera":
            return {"position": _integer(params["position"], 0, 8)}
        return {"status": _switch(params["enabled"])}

    async def _layout(self, op, params):
        if op == "set_layout":
            main = self._camera(params)
            layout = {"type": params["layout"]}
        else:
            main = self._camera(params, "main")
            inset = self._camera(params, "inset")
            _require(main != inset, "Select two different cameras for picture in picture.")
            layout = {
                "type": "pip",
                "sn": inset,
                "pip-param": _inset_options(params),
            }
        await self._request("set_layout", layout)
        await self._request("place_camera", {"sn": main, "position": 0})

    async def _set_mute(self, muted):
        await self._request("mute", {"status": "on" if muted else "off"})
        if await self._read("get_mute") == muted:
            return muted
        # Allow a delayed change to settle. Only repeat the query, never the write.
        await asyncio.sleep(0.2)
        actual = await self._read("get_mute")
        if actual != muted:
            status = "muted" if actual else "unmuted"
            raise Refused(f"RoomConnect still reports the microphone is {status}.")
        return actual

    async def _tune_audio(self, op, params):
        serial = _text(params["device"])
        _require(
            serial in self._audio_devices,
            "Choose a connected audio device. Use Refresh devices after changing equipment.",
        )
        spec = self.DRIVER_INFO["commands"][op]["params"]
        body = _audio_body(op, spec, params)
        if op == "set_input_gain" and {"rca-value", "line-value"}.intersection(body):
            model = _model_key(self._audio_devices[serial])
            if model and "AVHUB" not in model:
                raise Refused("Select an AVHub to adjust RCA or line input gain.")
        await self._request(op, {"sn": serial, **body})

    async def _pc_audio(self, op, params):
        if op in ("get_volume", "get_mute"):
            return await self._read(op)
        if op in ("mute_on", "mute_off"):
            return await self._set_mute(op == "mute_on")
        body = {"value": _integer(params["volume"], 0, 100)}
        if op == "set_volume_type":
            body["type"] = params["channel"]
        await self._request("set_volume", body)
        if op == "set_volume":
            return await self._read("get_volume")

    async def _diagnostics(self, op):
        reply = await self._request(op)
        if op == "get_network_info":
            interfaces = _interfaces(reply)
            self._roster("interface", interfaces)
            self.set_state("interface_count", len(interfaces))
            return interfaces
        readings = _system_readings(reply)
        for key, value in readings.items():
            self.set_state(key, value)
        return readings

    async def _execute(self, op, p):
        if op in _AUDIO_COMMANDS:
            return await self._tune_audio(op, p)
        if op in ("mute_on", "mute_off", "get_mute", "get_volume", "set_volume", "set_volume_type"):
            return await self._pc_audio(op, p)
        if op in ("get_system_info", "get_network_info"):
            return await self._diagnostics(op)
        if op == "set_room_mode":
            requester = _text(self.config.get("room_sn"))
            _require(requester, "Set the room partition requester ID before changing room mode.")
            await self._request(op, {"sn": requester, "value": _ROOM_MODE[p["mode"]]})
            return None
        if op == "set_bluetooth":
            await self._request(op, {"status": _switch(p["enabled"])})
            return None
        return await self._video_command(op, p)

    async def _video_command(self, op, p):
        if op in ("set_layout", "picture_in_picture"):
            return await self._layout(op, p)
        if op in ("set_tracking", "set_intellifocus", "link_microphone"):
            return await self._request("set_tracking", _tracking(op, p))
        return await self._camera_command(op, p)

    async def _camera_command(self, op, params):
        serial = self._camera(params)
        if op == "get_position":
            return await self._position(serial)
        body = self._camera_body(op, serial, params)
        await self._request(op, {"sn": serial, **body})
        if op in ("set_position", "recall_preset") or body.get("direction") == "stop":
            return await self._position(serial)

    async def send_command(self, command, params=None):
        params = self._validated_params(command, params)
        try:
            if command == "refresh":
                detail = await self._read_all(manual=True)
                _require(not detail, detail)
                return None
            async with self._io:
                return await self._execute(command, params)
        except Refused as exc:
            self.set_state("last_error", str(exc))
            raise

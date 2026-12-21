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
    "set_room_mode": ("POST", "splitroom/status", "splitroom set status"),
}


def _text(value):
    return str(value or "").strip()


def _sn(value):
    serial = _text(value)
    if not _SERIAL.fullmatch(serial):
        raise Refused("RoomConnect returned a missing or invalid serial number.")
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
    reason = _ERRORS.get(number, "RoomConnect refused the request.")
    return Refused(f"{reason} (Code {number or status})", number)


def _response_body(response):
    body = response.json_data
    if response.status_code in (401, 403):
        raise Refused(_LOGIN_ERROR, 10009)
    if not isinstance(body, dict):
        raise Refused(
            f"Expected a RoomConnect response. Check the service port (HTTP {response.status_code})."
        )
    return body


def _payload(response):
    body = _response_body(response)
    data = body.get("data", {})
    if not isinstance(data, dict):
        raise Refused("Unexpected RoomConnect response data.")
    if not response.ok or str(body.get("status")).strip() != "200":
        raise _rejection(data, response.status_code)
    if "error-code" in data:
        raise _rejection(data, response.status_code)
    return data


def _check_target(body, response):
    target = (body or {}).get("sn")
    if target and _sn(response.get("sn", target)) != target:
        raise Refused("RoomConnect replied for a different device.")


def _confirm_write(command, sent, reply):
    # Socket echoes a write. A matching verb alone cannot tell a move from
    # its stop, or one camera's preset from another's.
    for key, expected in sent.items():
        actual = reply.get(key)
        if not _confirmed_value(expected, actual):
            raise Refused(f"RoomConnect did not confirm {command} ({key}).")


def _confirmed_value(expected, actual):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            _confirmed_value(value, actual.get(key)) for key, value in expected.items()
        )
    if isinstance(expected, str):
        return expected == _text(actual)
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


def _choices(param):
    return [v["value"] if isinstance(v, dict) else v for v in param["values"]]


def _check_param(key, param, params):
    if key not in params:
        if not param.get("required"):
            return
        raise ValueError(f"Select {param['label']}.")
    if param["type"] == "enum" and params[key] not in _choices(param):
        raise ValueError(f"Choose a listed value for {param['label']}.")


def _audio_reading(op, data):
    if op == "get_volume":
        return "volume", _integer(data.get("value"), 0, 100)
    if op == "get_mute":
        return "mic_muted", _switch(data.get("status")) == "on"
    value = _text(data.get("status"))
    if value not in ("available", "in_use", "disconnected", "unknown"):
        raise Refused("Unknown BYOD extender response.")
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


def _serials(data):
    values = data.get("sn-list")
    if not isinstance(values, list):
        raise Refused("RoomConnect returned an incomplete camera list.")
    return list(dict.fromkeys(_sn(sn) for sn in values))


def _inventory(data):
    devices = data.get("device-list")
    if not isinstance(devices, list):
        raise Refused("RoomConnect returned an incomplete device list.")
    return {_sn(d.get("serialnumber")): d for d in devices if isinstance(d, dict) and d.get("serialnumber")}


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


def _extender(inventory):
    matches = [
        sn
        for sn, d in inventory.items()
        if "BYODEXTENDER" in re.sub("[^A-Z0-9]", "", _text(d.get("model")).upper())
    ]
    return matches[0] if len(matches) == 1 else ""


class YealinkRoomConnectDriver(BaseDriver):
    """Control one RoomConnect instance and its attached equipment."""

    DRIVER_INFO = {  # noqa: RUF012 - the catalog reads this literal
        "id": "yealink_roomconnect",
        "name": "Yealink RoomConnect",
        "manufacturer": "Yealink",
        "category": "video",
        "version": "1.1.0",
        "author": "OpenAVC",
        "transport": "tcp",
        "transports": ["tcp", "http"],
        "ports": [6024, 443],
        "protocols": ["tcp", "https"],
        "web_ui": False,
        "description": "Controls the cameras and audio devices attached to a Windows PC running Yealink "
        "RoomConnect for Microsoft Teams Rooms or Zoom Rooms. Select cameras by name, "
        "recall presets, change layouts and check BYOD extender status.",
        "source_url": "https://support.yealink.com/docs/yealink-roomconnect/socket-api/39e11bf463fe43ae9804e8e61c5e4e6d",
        "tags": ["roomconnect", "mvc", "zvc", "mcore", "teams-rooms", "zoom-rooms", "ptz", "byod"],
        "help": {
            "overview": "Select a camera by name for pan, tilt, zoom, framing and presets. The "
            "microphone and volume controls apply to the input and output selected on the "
            "PC. Camera modes, layouts and room combining depend on the equipment and "
            "setup. They have no status readback.",
            "setup": "On the Windows room PC, enable Central Control and Socket API in RoomConnect. "
            "Enter the PC address in OpenAVC and leave Socket (TCP) on port 6024. "
            "Enter the Socket password if required. Use Socket on a trusted network because "
            "it sends the password in plain text. For HTTPS, enable HTTPS API in RoomConnect, "
            "choose HTTPS in OpenAVC, change the port to 443 or the configured HTTPS port "
            "and enter the HTTPS password. Use Refresh devices after changing cameras. "
            "Check the serial number if two camera names match.",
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
            },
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
                "help": "Lists the connected peripherals and cameras and reads the "
                "current audio, camera positions and BYOD status.",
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
                "help": "Switches to a microphone tracking program already configured in the space.",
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
            "set_room_mode": {
                "label": "Set room mode",
                "help": "Splits or combines an existing divisible room setup using "
                "the configured requester ID.",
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
        if self._socket and not self._greeting.is_set():
            self._banner = data.decode("utf-8", "replace").strip()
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
                raise ConnectionFaultError(
                    f"Check the RoomConnect central control service. {exc}", code="invalid_config"
                ) from exc
            self._initial_inventory = inventory

    async def _initial_sync(self):
        await self.poll()

    async def _close_session(self):
        self._initial_inventory = None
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
            raise ConnectionFaultError(str(exc), code="invalid_config") from exc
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
        return _payload(response)

    async def _request(self, operation, body=None):
        if self.transport is None:
            raise ConnectionError("RoomConnect is disconnected.")
        method, path, command = _API[operation]
        if self._socket:
            response = await self._socket_command(command, body, method)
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
        try:
            return await self._https(method, path, body)
        except Refused as exc:
            if exc.code not in (10007, 10008, 10009):
                raise
        # Only a rejected session is retried, never an ambiguous write.
        await self._login()
        try:
            return await self._https(method, path, body)
        except Refused as exc:
            if exc.code not in (10007, 10008, 10009):
                raise
            self._login_failed = True
            raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed") from exc

    def _set_inventory(self, inventory):
        self._devices = inventory
        self._byod = _text(self.config.get("byod_sn")) or _extender(inventory)
        self.set_state("device_count", len(inventory))

    def _roster(self, kind, records):
        for serial in set(self.list_children(kind)) - records.keys():
            self.deregister_child(kind, serial)
        for serial, values in records.items():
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
            serials = _serials(await self._request("cameras"))
            self._set_inventory(inventory)
        cameras = {}
        for sn in serials:
            async with self._io:
                cameras[sn] = await self._camera_info(sn, notes)
        others = {sn: _identity(sn, d) for sn, d in self._devices.items() if sn not in cameras}
        _distinguish_cameras(cameras)
        self._roster("camera", cameras)
        self._roster("peripheral", others)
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
                notes.append(f"{sn or op}: {exc}")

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
            for op in ("get_mute", "get_volume", "byod"):
                await self._poll_read(op, "", notes)
            for sn in self._models:
                await self._poll_read("get_position", sn, notes)
            self.set_state("last_error", " ".join(notes))

    async def _liveness_probe(self):
        async with self._io:
            try:
                await self._request("devices")
            except Refused:
                # A refusal is still a reply from the room PC.
                return

    def _camera(self, params, field="camera"):
        serial = _text(params.get(field))
        if serial not in self._models:
            raise Refused("Select a connected camera. Refresh devices if the list has changed.")
        return serial

    def _validate(self, command, params):
        spec = self.DRIVER_INFO["commands"].get(command)
        if not spec:
            raise ValueError(f"Unknown RoomConnect command: {command}")
        for key, param in spec.get("params", {}).items():
            _check_param(key, param, params)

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
            if main == inset:
                raise Refused("Select two different cameras for picture in picture.")
            layout = {
                "type": "pip",
                "sn": inset,
                "pip-param": _inset_options(params),
            }
        await self._request("set_layout", layout)
        await self._request("place_camera", {"sn": main, "position": 0})

    async def _room(self, mode):
        requester = _text(self.config.get("room_sn"))
        if not requester:
            raise Refused("Set the room partition requester ID before changing room mode.")
        await self._request("set_room_mode", {"sn": requester, "value": _ROOM_MODE[mode]})

    async def _execute(self, op, p):
        if op in ("get_volume", "get_mute"):
            return await self._read(op)
        if op in ("mute_on", "mute_off"):
            await self._request("mute", {"status": "on" if op == "mute_on" else "off"})
            return await self._read("get_mute")
        if op == "set_volume":
            await self._request(op, {"value": _integer(p["volume"], 0, 100)})
            return await self._read("get_volume")
        if op in ("set_layout", "picture_in_picture"):
            return await self._layout(op, p)
        if op == "set_room_mode":
            return await self._room(p["mode"])
        if op == "set_tracking":
            return await self._request(op, {"type": p["mode"]})
        if op == "link_microphone":
            return await self._request(
                "set_tracking", {"type": "mic-camera-linkage", "miccamlinkage-program": p["program"]}
            )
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
        params = params or {}
        self._validate(command, params)
        try:
            if command == "refresh":
                return await self._read_all(manual=True)
            async with self._io:
                return await self._execute(command, params)
        except Refused as exc:
            self.set_state("last_error", str(exc))
            raise

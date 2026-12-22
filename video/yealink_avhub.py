"""Direct control of the Yealink AVHub.

Python handles the Socket prompt, HTTPS tokens, serial-number targeting
and the single request that places all cameras on a canvas. Neither API
publishes changes. Poll mute and positions, recheck the camera list
periodically and read back changes that have a corresponding query.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time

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
    10006: "AVHub denied permission.",
    10010: "AVHub has too many requests in progress.",
}
_LOGIN_ERROR = "Check the central control password in Yealink AVHub."
_SESSION_ERRORS = (10008, 10009)
_PREFIX = "/centralcontrol/"
_SERIAL = re.compile(r"[A-Za-z0-9_-]{1,128}")
_AXES = {"x": "pan", "y": "tilt", "z": "zoom"}
_API = {
    "cameras": ("GET", "camera/list", "camera get list"),
    "get_position": ("GET", "camera/position", "camera get position"),
    "get_mute": ("GET", "audio/mute", "audio get mic-mute"),
    "mute": ("POST", "audio/mute", "audio set mute"),
    "camera_move": ("POST", "camera/move", "camera move"),
    "camera_zoom": ("POST", "camera/zoom", "camera zoom"),
    "set_position": ("POST", "camera/position", "camera set position"),
    "recall_preset": ("POST", "camera/preset/recall", "camera recall preset"),
    "save_preset": ("POST", "camera/preset", "camera set preset"),
    "set_camera_mode": ("POST", "camera/ai-mode", "camera set ai-mode"),
    "set_tracking": (
        "POST",
        "camera/multi-camera-tracking-function",
        "camera set multi-camera-tracking-function",
    ),
    "set_active_camera": ("POST", "camera/active", "camera set active"),
    "layout": ("POST", "camera-layout/position", "camera-layout set position"),
}


def _text(value):
    return str(value or "").strip()


def _sn(value):
    serial = _text(value) if isinstance(value, str) else ""
    if not _SERIAL.fullmatch(serial):
        raise Refused("AVHub returned a missing or invalid serial number.")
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
    reason = _ERRORS.get(number, "AVHub refused the request.")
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
        raise Refused(f"Expected an AVHub response. Check the service port (HTTP {response.status_code}).")
    return body


def _payload(response):
    body = _response_body(response)
    data = body.get("data", {})
    if not isinstance(data, dict):
        raise Refused("Unexpected AVHub response data.")
    if not response.ok or str(body.get("status")).strip() != "200":
        raise _rejection(data, response.status_code)
    return data


def _mute_ack(response):
    # Allow the bare status with a trailing comma only for mute. The
    # following status query must still confirm the requested state.
    if response.status_code != 200 or response.json_data is not None:
        return False
    return re.fullmatch(r'\s*\{\s*"status"\s*:\s*200\s*,\s*\}\s*', response.text) is not None


def _connection_fault(exc):
    # A meeting or request limit can clear without editing the project.
    if exc.code in (10004, 10010):
        return ConnectionFaultError(str(exc), code="connection_refused")
    if exc.code == 10006:
        return ConnectionFaultError(str(exc), code="auth_failed")
    return ConnectionFaultError(f"Check the AVHub central control service. {exc}", code="invalid_config")


def _check_target(body, response):
    target = (body or {}).get("sn")
    if target and _sn(response.get("sn", target)) != target:
        raise Refused("AVHub replied for a different device.")


def _confirm_write(command, sent, reply):
    # Socket echoes a write. A matching verb alone cannot tell a move from
    # its stop, or one camera's preset from another's.
    for key, expected in sent.items():
        actual = reply.get(key)
        if not _confirmed_value(expected, actual):
            raise Refused(f"AVHub did not confirm {command} ({key}).")


def _confirmed_value(expected, actual):
    if isinstance(expected, list):
        return _confirmed_list(expected, actual)
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            _confirmed_value(value, actual.get(key)) for key, value in expected.items()
        )
    if isinstance(expected, str):
        return expected == _text(actual)
    return not isinstance(actual, bool) and actual == expected


def _confirmed_list(expected, actual):
    # Each camera rectangle must match. Plain list equality treats false as zero.
    if not isinstance(actual, list) or len(expected) != len(actual):
        return False
    return all(_confirmed_value(item, echo) for item, echo in zip(expected, actual, strict=True))


def _socket_result(line, command):
    prefix, opening, payload = line.partition("{")
    if " ".join(prefix.split()) != command or not opening:
        raise Refused(f"AVHub did not confirm {command}.")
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
        raise ConnectionFaultError("AVHub did not return a sign-in token.", code="invalid_config")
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


def _serials(data):
    values = data.get("sn-list")
    if not isinstance(values, list):
        raise Refused("AVHub returned an incomplete camera list.")
    return list(dict.fromkeys(_sn(sn) for sn in values))


_CANVASES = {"1080p": (1920, 1080), "4k": (3840, 2160)}
_PAIRS = {"side_by_side": (960, 270), "large_left": (1440, 134), "large_right": (480, 134)}


def _canvas(config):
    size = _CANVASES.get(config.get("layout_canvas"))
    if not size:
        raise Refused("Choose Layout canvas in the AVHub settings. Use 4K from firmware 153.440.0.15 onward.")
    return size


def _rectangle(serial, origin, size):
    left, top = origin
    width, height = size
    return {"sn": serial, "left": left, "top": top, "width": width, "height": height}


def _pair(params, size):
    width, _ = size
    split, top = _PAIRS[params["style"]]
    scale = width // 1920
    x = split * scale
    y = top * scale
    return [
        _rectangle(_text(params["left"]), (0, y), (x, x * 9 // 16)),
        _rectangle(_text(params["right"]), (x, y), (width - x, (width - x) * 9 // 16)),
    ]


def _grid(cameras, size):
    if not cameras:
        raise Refused("Connect at least one camera before showing the grid.")
    wide, high = size
    columns = math.ceil(math.sqrt(len(cameras)))
    rows = math.ceil(len(cameras) / columns)
    width, height = wide // columns, high // columns
    positions = []
    for index, serial in enumerate(sorted(cameras)):
        row, col = divmod(index, columns)
        count = min(columns, len(cameras) - row * columns)
        left = (wide - count * width) // 2 + col * width
        top = (high - rows * height) // 2 + row * height
        positions.append(_rectangle(serial, (left, top), (width, height)))
    return positions


def _named_layouts(config):
    layouts = {}
    for row in config.get("layouts") or []:
        if isinstance(row, dict) and (name := _text(row.get("layout"))):
            layouts.setdefault(name, []).append(row)
    return layouts


def _custom(rows, size):
    if not rows:
        raise Refused("Choose a layout from Custom layouts in the AVHub settings.")
    width, height = size
    return [
        _rectangle(
            _text(row.get("camera")),
            (_integer(row.get("left"), 0, width), _integer(row.get("top"), 0, height)),
            (_integer(row.get("width"), 1, width), _integer(row.get("height"), 1, height)),
        )
        for row in rows
    ]


def _check_layout(positions, cameras, size):
    targets = {rect["sn"] for rect in positions}
    if not targets.issubset(cameras):
        raise Refused("A layout camera is missing. Refresh cameras and check the serial numbers.")
    if len(targets) != len(positions):
        raise Refused("Use each camera only once in a layout.")
    _check_bounds(positions, size)


def _check_bounds(positions, size):
    width, height = size
    for rect in positions:
        sn = rect["sn"]
        if rect["left"] + rect["width"] > width or rect["top"] + rect["height"] > height:
            raise Refused(f"Camera {sn} extends outside the {width} × {height} canvas.")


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


def _camera_body(op, params):
    if op in ("camera_move", "camera_zoom"):
        return {"direction": params["direction"]}
    if op in ("save_preset", "recall_preset"):
        return {"id": _integer(params["preset"], 1, 9)}
    if op == "set_position":
        return {axis: _number(params[axis]) for axis in _AXES}
    if op == "set_camera_mode":
        return {"type": params["mode"]}
    return {}


class YealinkAVHubDriver(BaseDriver):
    """Select and arrange cameras by their persistent serial numbers."""

    DRIVER_INFO = {  # noqa: RUF012 - the catalog reads this literal
        "id": "yealink_avhub",
        "name": "Yealink AVHub",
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
            "port_open": [6024],
            "oui": [
                "00:15:65", "24:9a:d8", "34:97:d7", "44:db:d2", "64:4f:56", "80:5e:0c",
                "80:5e:c0", "b0:61:a9", "c4:fc:22", "ec:1d:a9", "f0:16:53",
            ],
            "hostname": [r"(?:^|[-_.])(?:av[-_]?hub)(?:[-_.]|$)"],
            "manufacturer_alias": ["Yealink"],
        },
        "web_ui": False,
        "description": "Controls a Yealink AVHub directly over the network. Switch cameras, recall "
        "shots, arrange a split screen or grid, track speakers and mute microphones.",
        "source_url": "https://support.yealink.com/docs/avhub/socket-api/00e7df4d024f4cbf94d1228dac68474a",
        "tags": ["avhub", "mvc", "multi-camera", "ptz", "intellifocus", "intelliframe", "speaker-tracking"],
        "help": {
            "overview": "Choose a camera for movement, zoom, presets and framing. Set the active "
            "camera or show several together. OpenAVC reads the camera list, "
            "positions and microphone mute. The control API has no status query for the "
            "active view, framing mode or tracking settings. Available modes depend on the "
            "attached cameras.",
            "setup": "Enable Central Control on the AVHub and enter the hub address. Use Socket "
            "on port 6024 on a trusted network. It sends passwords in plain text. Enter "
            "the password if required. For HTTPS, enable that API, choose HTTPS and "
            "enter the hub’s HTTPS port and admin password. Check the port on the hub before "
            "using 443. In Cameras, use Edit label to give each serial number a room "
            "name. For layouts, choose the canvas that matches the hub firmware.",
        },
        "compatible_models": [
            {
                "manufacturer": "Yealink",
                "models": ["AVHub"],
                "confidence": "untested",
                "notes": "Connect to the hub directly. Use Yealink RoomConnect for "
                "control through a Windows room PC.",
            }
        ],
        "default_config": {
            "host": "",
            "ssl": False,
            "transport": "tcp",
            "port": 6024,
            "password": "",
            "verify_ssl": True,
            "poll_interval": 5,
            "layout_canvas": "unconfirmed",
            "layouts": [],
        },
        "config_schema": {
            "host": {
                "type": "string",
                "label": "AVHub address",
                "required": True,
                "description": "IP address or host name of the hub.",
            },
            "transport": {
                "type": "enum",
                "label": "Control API",
                "values": [{"value": "tcp", "label": "Socket (TCP)"}, {"value": "http", "label": "HTTPS"}],
                "default": "tcp",
                "description": "Enable the matching API on the AVHub. Socket "
                "sends commands and passwords in plain text. "
                "HTTPS encrypts the connection.",
            },
            "port": {
                "type": "integer",
                "label": "Control port",
                "default": 6024,
                "min": 1,
                "max": 65535,
                "description": "Use 6024 for Socket. For HTTPS, check the service port on the AVHub.",
            },
            "password": {
                "type": "string",
                "label": "Control password",
                "default": "",
                "secret": True,
                "description": "Use the AVHub admin password for HTTPS. For Socket, enter "
                "the control password only if the hub requires one.",
            },
            "verify_ssl": {
                "type": "boolean",
                "label": "Verify HTTPS certificate",
                "default": True,
                "advanced": True,
                "description": "Check that the certificate is trusted and "
                "matches the hub address. Turn off only for a "
                "known device on a trusted network.",
            },
            "poll_interval": {
                "type": "integer",
                "label": "Poll interval (seconds)",
                "default": 5,
                "min": 1,
                "max": 3600,
                "description": "Read microphone mute and camera positions "
                "at this interval. Check the camera list "
                "on the first poll after 30 seconds.",
            },
            "layout_canvas": {
                "type": "enum",
                "label": "Layout canvas",
                "default": "unconfirmed",
                "values": [
                    {"value": "unconfirmed", "label": "Choose before using layouts"},
                    {"value": "1080p", "label": "1920 × 1080 (before 153.440.0.15)"},
                    {"value": "4k", "label": "3840 × 2160 (153.440.0.15 or later)"},
                ],
                "description": "Check the AVHub firmware before selecting "
                "a size. Only camera layouts need this "
                "setting.",
            },
            "layouts": {
                "type": "table",
                "label": "Custom layouts",
                "advanced": True,
                "row_label": "camera",
                "columns": {
                    "layout": {"type": "string", "label": "Layout name", "required": True},
                    "camera": {"type": "string", "label": "Camera serial number", "required": True},
                    "left": {"type": "integer", "label": "Left", "min": 0, "max": 3840, "required": True},
                    "top": {"type": "integer", "label": "Top", "min": 0, "max": 2160, "required": True},
                    "width": {"type": "integer", "label": "Width", "min": 1, "max": 3840, "required": True},
                    "height": {"type": "integer", "label": "Height", "min": 1, "max": 2160, "required": True},
                },
                "description": "Add one row per camera. Repeat the layout name "
                "to group rows. Copy serial numbers from "
                "Cameras. Enter pixels on the selected canvas, "
                "measured from the top left. Update the "
                "coordinates if you change the canvas.",
            },
        },
        "state_variables": {
            "mic_muted": {
                "type": "boolean",
                "label": "Microphone muted",
                "control": True,
                "cloud_priority": "high",
            },
            "camera_count": {"type": "integer", "label": "Cameras"},
            "last_error": {"type": "string", "label": "Last error"},
            "layout_options": {
                "type": "string",
                "label": "Custom layout choices",
                "help": "Names from the custom layouts table for the Apply custom layout command.",
            },
        },
        "child_entity_types": {
            "camera": {
                "label": "Camera",
                "label_plural": "Cameras",
                "id_format": {"type": "string"},
                "label_field": "serial_number",
                "summary_fields": ["serial_number", "pan", "tilt", "zoom"],
                "state_variables": {
                    "serial_number": {"type": "string", "label": "Serial number"},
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
            }
        },
        "commands": {
            "refresh": {
                "label": "Refresh cameras and mute",
                "help": "Lists the cameras and reads each position and the microphone mute status.",
            },
            "mute_on": {
                "label": "Mute microphone",
                "help": "Mutes the AVHub microphone input.",
                "sets": {"mic_muted": True},
            },
            "mute_off": {
                "label": "Unmute microphone",
                "help": "Unmutes the AVHub microphone input.",
                "sets": {"mic_muted": False},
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
                "help": "Moves the camera to the supplied coordinates. Use "
                "values previously read from that camera.",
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
                        "max": 9,
                        "help": "Choose a slot from 1 to 9 on this camera.",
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
                        "max": 9,
                        "help": "Choose a slot from 1 to 9 on this camera.",
                        "required": True,
                    },
                },
                "confirm": "Replace the shot saved in this preset?",
            },
            "set_camera_mode": {
                "label": "Set camera mode",
                "help": "Changes camera framing or tracking. Choose Manual "
                "PTZ for manual movement. Available modes depend on "
                "the camera.",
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
                            {"value": "multi-screen", "label": "Multi-screen"},
                        ],
                        "required": True,
                    },
                },
            },
            "set_tracking": {
                "label": "Set multi-camera tracking",
                "help": "Changes how cameras track speakers across the space. Multi-camera "
                "IntelliFocus requires AVHub firmware 153.440.0.55 or later, compatible "
                "cameras and calibration.",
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
            "set_active_camera": {
                "label": "Select active camera",
                "help": "Switches the AVHub to the selected camera.",
                "params": {
                    "camera": {
                        "type": "child_id",
                        "label": "Camera",
                        "child_type": "camera",
                        "required": True,
                    }
                },
            },
            "set_intellifocus": {
                "label": "Arrange IntelliFocus speakers",
                "help": "Shows one or four speakers horizontally or one to four vertically. "
                "Use AVHub firmware 153.440.0.55 or later. Set up camera coverage and "
                "calibrate the cameras first.",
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
            "show_pair": {
                "label": "Show two cameras",
                "help": "Places two different cameras on the configured canvas. "
                "Choose equal widths or give one camera three quarters of "
                "the width.",
                "params": {
                    "left": {
                        "type": "child_id",
                        "label": "Left camera",
                        "child_type": "camera",
                        "required": True,
                    },
                    "right": {
                        "type": "child_id",
                        "label": "Right camera",
                        "child_type": "camera",
                        "required": True,
                    },
                    "style": {
                        "type": "enum",
                        "label": "Arrangement",
                        "required": True,
                        "values": [
                            {"value": "side_by_side", "label": "Equal widths"},
                            {"value": "large_left", "label": "Larger on left"},
                            {"value": "large_right", "label": "Larger on right"},
                        ],
                    },
                },
            },
            "show_grid": {
                "label": "Show camera grid",
                "help": "Fits all connected cameras on the configured canvas, "
                "ordered by serial number. Centers the last row.",
            },
            "apply_layout": {
                "label": "Apply custom layout",
                "help": "Places all cameras from one named layout together. Add "
                "rows in Custom layouts in the device settings.",
                "params": {
                    "layout": {
                        "type": "string",
                        "required": True,
                        "label": "Layout name",
                        "options_state": "layout_options",
                    }
                },
            },
        },
        "quick_actions": ["mute_on", "mute_off", "set_active_camera", "recall_preset"],
        "min_platform_version": "0.36.0",
    }

    def __init__(self, device_id, config, state, events):
        super().__init__(device_id, config, state, events)
        self._io = asyncio.Lock()
        self._sync = asyncio.Lock()
        self._initial_cameras = None
        self._greeting = asyncio.Event()
        self._banner = ""
        self._token = ""
        self._login_failed = False
        # Simulation checks the TLS flag before the first connection.
        self.config["ssl"] = self.config.get("transport") == "http"
        self._socket = not self.config["ssl"]
        self._cameras = []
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
                cameras = _serials(await self._request("cameras"))
            except Refused as exc:
                raise _connection_fault(exc) from exc
            self._initial_cameras = cameras

    async def _initial_sync(self):
        await self.poll()

    async def _close_session(self):
        self._initial_cameras = None
        self._cameras = []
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

    def _reject_login(self, exc):
        self._token = ""
        self._login_failed = True
        raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed") from exc

    async def _login(self):
        if self._login_failed:
            raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed")
        response = await self.transport.request(
            "POST", _PREFIX + "authentication", json_body={"password": self.config["password"]}
        )
        try:
            token = _token_value(_payload(response))
        except Refused as exc:
            if exc.code == 10007 or exc.code in _SESSION_ERRORS:
                self._reject_login(exc)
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
        if (method, path) == _API["mute"][:2] and _mute_ack(response):
            return {}
        return _payload(response)

    async def _request(self, operation, body=None):
        if self.transport is None:
            raise ConnectionError("AVHub is disconnected.")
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

    async def _refresh(self):
        async with self._io:
            cameras = self._initial_cameras
            if cameras is None:
                cameras = _serials(await self._request("cameras"))
            self._initial_cameras = None
            self._cameras = cameras
            self._roster(cameras)
            self._refresh_at = time.monotonic() + 30

    def _roster(self, cameras):
        for serial in set(self.list_children("camera")) - set(cameras):
            self.deregister_child("camera", serial)
        for serial in cameras:
            values = {"serial_number": serial, "online": True}
            if self.is_child_registered("camera", serial):
                self.set_child_state_batch("camera", serial, values)
            else:
                self.register_child("camera", serial, initial_state=values)
        self.set_state("camera_count", len(cameras))
        choices = [{"value": name, "label": name} for name in _named_layouts(self.config)]
        self.set_state("layout_options", json.dumps(choices))

    async def refresh_children(self):
        # A camera can be listed even when it cannot report its position.
        # Refresh from Device is concerned with the roster alone.
        await self._read_all(manual=True)
        return {"cameras": len(self._cameras)}

    async def _position(self, serial):
        data = await self._request("get_position", {"sn": serial})
        axes = {key: _number(data.get(axis)) for axis, key in _AXES.items()}
        self.set_child_state_batch("camera", serial, axes)
        return axes

    async def _read_mute(self):
        data = await self._request("get_mute")
        muted = _switch(data.get("status")) == "on"
        self.set_state("mic_muted", muted)
        return muted

    async def _set_mute(self, muted):
        await self._request("mute", {"status": "on" if muted else "off"})
        if await self._read_mute() == muted:
            return muted
        # Allow a delayed change to settle. Only repeat the query, never the write.
        await asyncio.sleep(0.2)
        actual = await self._read_mute()
        if actual != muted:
            status = "muted" if actual else "unmuted"
            raise Refused(f"AVHub still reports the microphone is {status}.")
        return actual

    async def _poll_read(self, serial, notes):
        # Let a stop command through between cameras on a large system.
        async with self._io:
            try:
                if serial:
                    if serial in self._cameras:
                        await self._position(serial)
                else:
                    await self._read_mute()
            except Refused as exc:
                notes.append(f"{serial or 'Microphone'}: {exc}")

    async def poll(self):
        await self._read_all(manual=False)

    async def _read_all(self, *, manual):
        async with self._sync:
            notes = []
            if manual:
                self._refresh_at = 0.0
                await self._refresh()
            elif time.monotonic() >= self._refresh_at:
                await self._poll_roster(notes)
            await self._poll_read("", notes)
            for sn in self._cameras:
                await self._poll_read(sn, notes)
            detail = " ".join(notes)
            self.set_state("last_error", detail)
            return detail

    async def _poll_roster(self, notes):
        try:
            await self._refresh()
        except Refused as exc:
            notes.append(str(exc))

    async def _liveness_probe(self):
        async with self._io:
            try:
                await self._request("cameras")
            except Refused:
                # A refusal is still a reply from the hub.
                return

    def _camera(self, params, field="camera"):
        serial = _text(params.get(field))
        if serial not in self._cameras:
            raise Refused("Select a connected camera. Refresh cameras if the list has changed.")
        return serial

    def _validate(self, command, params):
        spec = self.DRIVER_INFO["commands"].get(command)
        if not spec:
            raise ValueError(f"Unknown AVHub command: {command}")
        for key, param in spec.get("params", {}).items():
            _check_param(key, param, params)

    async def _layout(self, op, params):
        size = _canvas(self.config)
        # Refresh immediately so a grid includes cameras added between polls.
        cameras = _serials(await self._request("cameras"))
        self._cameras = cameras
        self._roster(cameras)
        if op == "show_grid":
            positions = _grid(cameras, size)
        elif op == "show_pair":
            positions = _pair(params, size)
        else:
            rows = _named_layouts(self.config).get(_text(params["layout"]))
            positions = _custom(rows, size)
        _check_layout(positions, cameras, size)
        await self._request("layout", {"position-list": positions})

    async def _execute(self, op, p):
        if op == "get_mute":
            return await self._read_mute()
        if op in ("mute_on", "mute_off"):
            return await self._set_mute(op == "mute_on")
        if op in ("show_pair", "show_grid", "apply_layout"):
            return await self._layout(op, p)
        if op in ("set_tracking", "link_microphone", "set_intellifocus"):
            await self._request("set_tracking", _tracking(op, p))
            return None
        return await self._camera_command(op, p)

    async def _camera_command(self, op, params):
        serial = self._camera(params)
        if op == "get_position":
            return await self._position(serial)
        body = _camera_body(op, params)
        await self._request(op, {"sn": serial, **body})
        if op in ("set_position", "recall_preset") or body.get("direction") == "stop":
            return await self._position(serial)

    async def send_command(self, command, params=None):
        params = params or {}
        self._validate(command, params)
        try:
            if command == "refresh":
                detail = await self._read_all(manual=True)
                if detail:
                    raise Refused(detail)
                return None
            async with self._io:
                return await self._execute(command, params)
        except Refused as exc:
            self.set_state("last_error", str(exc))
            raise

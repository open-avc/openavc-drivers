"""Datavideo PTC cameras speak VISCA inside length-prefixed DVIP frames.
Python correlates command sockets and separate inquiry replies and handles
the PTC-140's shorter coordinates. Poll for changes. The PTC-140 can also
report IR button presses, which are events, not feedback for lens values.
"""

from __future__ import annotations

import asyncio
import math
import re
import socket
from contextlib import suppress
from typing import ClassVar

from openavc.drivers.base import (
    BaseDriver,
    CommandParamError,
    CommandPartialError,
    CommandRefusedError,
    ConnectionFaultError,
)

_CODES = {
    "focus_mode": (0x38, {2: "Auto", 3: "Manual", 4: "One push"}),
    "exposure_mode": (
        0x39,
        {0: "Auto", 3: "Manual", 10: "Shutter priority", 11: "Iris priority", 13: "Bright"},
    ),
    "white_balance": (0x35, {0: "Auto", 1: "Indoor", 2: "Outdoor", 3: "One push", 5: "Manual"}),
    "gamma": (0x5B, dict(enumerate(("Default", "0.45", "0.50", "0.55", "0.63")))),
    "image_orientation": (0x6611, dict(enumerate(("Normal", "Horizontal", "Vertical", "Both")))),
    "flicker": (0x23, dict(enumerate(("Off", "50 Hz", "60 Hz")))),
}
_KELVIN = {
    0: "Auto",
    1: "3000 K",
    2: "4000 K",
    3: "One push",
    4: "5000 K",
    5: "Manual",
    6: "6500 K",
    7: "3500 K",
    8: "4500 K",
    9: "5500 K",
    10: "6000 K",
    11: "7000 K",
}
_DIRECT = {
    "zoom_position": 0x47,
    "focus_position": 0x48,
    "red_gain": 0x43,
    "blue_gain": 0x44,
    "shutter": 0x4A,
    "iris": 0x4B,
    "gain": 0x4C,
    "brightness": 0x4D,
    "contrast": 0xA2,
    "detail": 0x42,
    "saturation": 0x49,
    "exposure_compensation": 0x4E,
    "wide_dynamic_range": 0x51,
}
_LEVEL = {"noise_reduction_2d": 0x53, "noise_reduction_3d": 0x54, "gain_limit": 0x2C}
_STEP = {
    "red_gain": 3,
    "blue_gain": 4,
    "shutter": 10,
    "iris": 11,
    "gain": 12,
    "brightness": 13,
    "exposure_compensation": 14,
    "detail": 2,
    "wide_dynamic_range": 0x21,
}
_BOOL = {
    "power": "0400",
    "backlight": "0433",
    "vertical_flip": "0466",
    "horizontal_flip": "0461",
    "exposure_offset_enabled": "043e",
    "ir_receiver": "0608",
    "menu": "0606",
}
_QUERY = {
    **_BOOL,
    "position": "0612",
    "motion": "0610",
    "max_speed": "0611",
    "last_preset": "043f",
    "version": "0002",
    "tally": "7e010a",
    "system": "7e7e70",
    "video_format": "0623",
    "reverse_pan": "7e0106",
    "reverse_tilt": "7e0109",
}
_OLD = {
    "color_temperature",
    "brightness",
    "contrast",
    "detail",
    "saturation",
    "exposure_compensation",
    "wide_dynamic_range",
    "horizontal_flip",
    "exposure_offset_enabled",
    "ir_receiver",
    "gamma",
    "flicker",
    "image_orientation",
    "remote_events",
    "zoom_and_focus",
    "video_format",
    *_LEVEL,
}
_NEW = {"reverse_pan", "reverse_tilt", "speed_range", "speed_limit", "preset_speed", "gain", "system"}
_GROUPS = {
    "position": ("position", "zoom_position"),
    "lens": ("focus_mode", "focus_position", "zoom_position"),
    "exposure": (
        "exposure_mode",
        "iris",
        "shutter",
        "gain",
        "backlight",
        "gain_limit",
        "exposure_offset_enabled",
        "exposure_compensation",
    ),
    "color": ("white_balance", "red_gain", "blue_gain", "saturation", "brightness", "contrast", "detail"),
    "orientation": ("vertical_flip", "horizontal_flip", "image_orientation", "reverse_pan", "reverse_tilt"),
    "motion": ("motion", "max_speed"),
    "tally": ("tally",),
    "preset": ("last_preset",),
    "version": ("version",),
    "image": (
        "gamma",
        "flicker",
        "wide_dynamic_range",
        "noise_reduction_2d",
        "noise_reduction_3d",
        "ir_receiver",
        "video_format",
    ),
}
_POLL = (
    ("system",),
    ("focus_mode", "focus_position"),
    ("white_balance", "exposure_mode"),
    ("iris", "shutter", "gain"),
    ("red_gain", "blue_gain", "backlight"),
    _GROUPS["orientation"],
    _GROUPS["image"][:3],
    _GROUPS["image"][3:],
    ("contrast", "brightness", "detail", "saturation"),
    ("exposure_compensation", "gain_limit", "exposure_offset_enabled"),
    _GROUPS["motion"],
)
_DIRECTIONS = {
    "Up": (3, 1),
    "Down": (3, 2),
    "Left": (1, 3),
    "Right": (2, 3),
    "Up left": (1, 1),
    "Up right": (2, 1),
    "Down left": (1, 2),
    "Down right": (2, 2),
}
_LENS = {"zoom_in": (7, 0x20), "zoom_out": (7, 0x30), "focus_far": (8, 0x20), "focus_near": (8, 0x30)}
_FIXED = {
    "home": "0604",
    "reset_pan_tilt": "0605",
    "stop": "060101010303",
    "focus_stop": "040800",
    "zoom_stop": "040700",
    "focus_once": "041801",
    "white_balance_once": "041005",
    "menu_enter": "0701020001",
}
_ERRORS = {
    1: "The camera rejected the packet length.",
    2: "The camera does not support this request or value.",
    3: "Both camera command slots are busy. Wait for the current move to finish.",
    4: "The camera canceled the operation.",
    5: "The camera has no matching command slot.",
    0x41: "Unavailable in the current camera mode. Check the menu, focus and exposure settings.",
}
_REMOTE = {
    (4, 0): "Power",
    (4, 7): "Zoom",
    (4, 0x38): "Focus mode",
    (4, 0x33): "Backlight",
    (4, 0x3F): "Preset",
    (6, 1): "Pan and tilt",
}
_VIDEO = (
    "1080p60",
    "1080p50",
    "1080i60",
    "1080i50",
    "720p60",
    "720p50",
    "1080p30",
    "1080p25",
    "720p30",
    "720p25",
    "1080p59.94",
    "1080i59.94",
    "720p59.94",
    "1080p29.97",
    "720p29.97",
)
_FORMATS = {
    1: "1080i59.94",
    4: "1080i50",
    2: "1080i60",
    6: "1080p29.97",
    7: "1080p30",
    8: "1080p25",
    9: "720p59.94",
    10: "720p60",
    12: "720p50",
    19: "1080p59.94",
    20: "1080p50",
    21: "1080p60",
    29: "2160p29.97",
    30: "2160p25",
    31: "2160p30",
    34: "2160p59.94",
    35: "2160p50",
    36: "2160p60",
}
_UNCERTAIN = "Camera confirmation was lost. Check the shot and camera settings before trying again."
_BAD = "Unexpected DVIP reply. Check the selected camera and VISCA address."


def _require(ok, message):
    if not ok:
        raise CommandParamError(message)


def _check(ok):
    if not ok:
        raise ConnectionError(_BAD)


def _supported(key, old):
    return key not in (_NEW if old else _OLD)


def _pack(value, count=4):
    return bytes((value >> (4 * shift)) & 15 for shift in reversed(range(count)))


def _unpack(data, signed=False):
    _check(data and max(data) < 16)
    value = -1 if signed and data[0] & 8 else 0
    for digit in data:
        value = (value << 4) | digit
    return value


def _options(key, old):
    return _KELVIN if key == "white_balance" and old else _CODES[key][1]


def _code(key, value, old):
    for code, label in _options(key, old).items():
        if value == label:
            return code
    raise CommandParamError("Choose a white balance setting supported by this camera.")


def _integer(raw, spec):
    _require(not isinstance(raw, bool), "Enter a whole number.")
    try:
        value = float(raw)
    except (ValueError, TypeError, OverflowError):
        raise CommandParamError("Enter a whole number.") from None
    _require(
        math.isfinite(value) and value.is_integer() and spec["min"] <= value <= spec["max"],
        f"Enter a whole number from {spec['min']} to {spec['max']}.",
    )
    return int(value)


def _value(v, spec):
    if spec["type"] == "integer":
        return _integer(v, spec)
    if spec["type"] == "boolean":
        _require(isinstance(v, bool), "Choose On or Off.")
    else:
        _require(v in spec["values"], "Choose one of the listed options.")
    return v


def _parameters(spec, raw):
    _require(spec is not None, "Choose a camera command.")
    _require(isinstance(raw, dict), "Use the listed camera parameters.")
    fields = spec["params"]
    _require(raw.keys() <= fields.keys(), "Supply only the parameters shown for this command.")
    return {key: _value(raw.get(key, v.get("default")), v) for key, v in fields.items()}


def _query(key):
    if key in _QUERY:
        return bytes.fromhex(_QUERY[key])
    if key == "flicker":
        return b"\x04\x55"
    if key == "image_orientation":
        return b"\x04\x66\x11"
    if key in _CODES:
        return bytes((4, _CODES[key][0]))
    return bytes((4, _DIRECT.get(key) or _LEVEL[key]))


def _position(data):
    _check(len(data) in (8, 13))
    width = 4 if len(data) == 8 else 5
    shot = {
        "pan_position": _unpack(data[:width], True),
        "tilt_position": _unpack(data[width : width + 4], True),
    }
    if width == 5:
        shot["zoom_position"] = _unpack(data[-4:])
    return shot


def _memory(data):
    if len(data) == 1:
        number = data[0]
    else:
        _check(len(data) == 4 and data[0] == 0)
        number = _unpack(data[1:])
    _check(number < 255)
    return {"last_preset": number}


def _motion(data):
    _check(len(data) == 2)
    a, b = data
    stage = (a >> 2) & 3
    return {
        "motion": {1: "Moving", 2: "Complete"}.get(stage, "Idle"),
        "pan_fault": (b & 0x30) == 0x20,
        "tilt_fault": (a & 3) == 2,
    }


def _tally(data, mix):
    if len(data) == 2:
        _check(set(data) <= {2, 3})
        return {(3, 3): "Off", (2, 3): "Program", (3, 2): "Preview", (2, 2): "Program + Preview"}[tuple(data)]
    values = {0: "Off", 1: "Preview", 2: "Program"} if mix else {2: "Program", 3: "Off"}
    _check(len(data) == 1 and data[0] in values)
    return values[data[0]]


def _version(data):
    if len(data) == 7:
        return {"model_code": data[2:4].hex().upper(), "firmware": data[4:6].hex().upper()}
    _check(len(data) == 13 and data[2:].isdigit())
    return {"model_code": data[:2].hex().upper(), "firmware": data[2:].decode("ascii")}


def _video(value, model):
    if model in ("PTC-140", "PTC-145"):
        _require(not value.startswith("2160"), "The selected camera supports HD formats only.")
    if model == "PTC-140":
        return bytes([6, 0x35, 0, _VIDEO.index(value)]), "video_format"
    code = next(k for k, v in _FORMATS.items() if v == value)
    return bytes([4, 0x24, 0x72, code]), "system"


def _system(data):
    _check(len(data) == 12)
    fmt = data[1] & 63
    return {
        "video_format": _FORMATS.get(fmt, f"Unknown ({fmt})"),
        "speed_range": {1: "Slow", 2: "Middle", 3: "Fast"}.get(data[-1], "Unknown"),
        "reverse_pan": bool(data[10] & 1),
        "reverse_tilt": bool(data[10] & 2),
    }


def _one(key, n, old):
    if key in _BOOL:
        _check(n in (2, 3))
        return n == 2
    if key in _CODES:
        return _options(key, old).get(n, f"Unknown ({n})")
    if key in ("reverse_pan", "reverse_tilt"):
        _check(n in (0, 1))
        return bool(n)
    if key == "video_format":
        return _VIDEO[n] if n < len(_VIDEO) else f"Unknown ({n})"
    _check(n <= 15)
    return n


def _decode(key, data, old, mix):
    special = {
        "position": _position,
        "motion": _motion,
        "version": _version,
        "last_preset": _memory,
        "system": _system,
    }
    if key in special:
        return special[key](data)
    if key == "tally":
        return {key: _tally(data, mix)}
    if key == "max_speed":
        _check(len(data) == 2 and min(data) > 0)
        return {"pan_max_speed": data[0], "tilt_max_speed": data[1]}
    if key in _DIRECT:
        _check(len(data) == 4)
        return {key: _unpack(data)}
    _check(len(data) == 1)
    return {key: _one(key, data[0], old)}


def _drive(args, old):
    p, t = args["pan_speed"], args["tilt_speed"]
    _require(old or max(p, t) <= 18, "Choose pan and tilt speeds from 1 to 18 on this camera.")
    return bytes((6, 1, p, t, *_DIRECTIONS[args["direction"]]))


def _absolute(args, model):
    pan, tilt, speed = args["pan"], args["tilt"], args["speed"]
    if model == "PTC-140":
        _require(-32768 <= pan <= 32767, "Use a PTC-140 pan position from -32768 to 32767.")
        return bytes((6, 2, speed, speed)) + _pack(pan) + _pack(tilt)
    # 90 degrees spans 0x6400 units. Use the model's physical travel.
    pan_limit, low = (48356, -8534) if model == "PTC-145" else (42667, -4266)
    _require(
        abs(pan) <= pan_limit and low <= tilt <= 25600,
        "Choose a position within this camera’s pan and tilt range.",
    )
    return bytes((6, 2, speed, 0)) + _pack(pan, 5) + _pack(tilt)


def _preset(command, number, old):
    action = {"delete_preset": 0, "store_preset": 1, "recall_preset": 2}[command]
    payload = bytes((number,)) if old or number < 128 else _pack(number, 3)
    return bytes((4, 0x3F, action)) + payload


def _set_direct(key, value, old):
    if key == "contrast":
        return b"\x05\x5d\x01" + _pack(value, 2)
    if key == "menu" and old:
        return b"\x04\x06\x06" + bytes([2 if value else 3])
    return _basic_write(key, value, old)


def _basic_write(key, value, old):
    if key in _BOOL:
        return _query(key) + bytes([2 if value else 3])
    if key in _DIRECT:
        return _query(key) + _pack(value)
    if key in _LEVEL:
        return _query(key) + bytes([value])
    if key == "flicker":
        return bytes([4, 0x23, _code(key, value, old)])
    if key in _CODES:
        return _query(key) + bytes([_code(key, value, old)])
    return _query(key) + bytes([0, int(value)])


def _setting(key, p, old):
    _require(_supported(key, old), "This setting is unavailable on the selected model.")
    if key == "zoom_and_focus":
        return b"\x04\x47" + _pack(p["zoom"]) + _pack(p["focus"]), "lens"
    if key == "remote_events":
        return bytes((0x7D, 1, 3 if p["enabled"] else 19, 0, 0)), None
    if key == "preset_speed":
        return bytes((0x7E, 1, 11, p["preset"], p["speed"])), "preset_speed"
    if key == "speed_limit":
        return bytes((0x7E, 1, 11, 0x7D, p["speed"])), "max_speed"
    if key == "speed_range":
        return bytes((0x7E, 1, 11, 0x7E, {"Slow": 1, "Middle": 2, "Fast": 3}[p["value"]])), "system"
    name = "white_balance" if key == "color_temperature" else key
    return _set_direct(name, p["value"], old), name


def _move(command, p, old):
    if command == "move":
        return _drive(p, old), None
    if command == "move_relative":
        _require(old, "Relative moves require a PTC-140.")
        return bytes((6, 3, p["pan_speed"], p["tilt_speed"])) + _pack(p["pan"]) + _pack(p["tilt"]), "position"
    code, op = _LENS[command]
    _require(old or p["speed"] <= 7, "Choose a lens speed from 0 to 7 on this camera.")
    return bytes((4, code, op + p["speed"])), None


def _plan(command, p, model):
    old = model == "PTC-140"
    if command in _FIXED:
        _require(not old or command != "menu_enter", "Menu enter is unavailable on the PTC-140.")
        reads = {
            "home": "position",
            "stop": "position",
            "focus_stop": "focus_position",
            "zoom_stop": "zoom_position",
            "focus_once": "focus_position",
            "white_balance_once": "white_balance",
        }
        return bytes.fromhex(_FIXED[command]), reads.get(command)
    return _variable(command, p, model, old)


def _variable(command, p, model, old):
    if command.startswith("power_"):
        return _set_direct("power", command == "power_on", old), "power"
    if command.endswith("_preset"):
        return _preset(command, p["preset"], old), "last_preset"
    if command == "set_video_format":
        return _video(p["value"], model)
    if command == "move_absolute":
        return _absolute(p, model), "position"
    if command.startswith("set_"):
        return _setting(command[4:], p, old)
    if command.startswith("adjust_"):
        key = command[7:]
        _require(_supported(key, old), "This adjustment is unavailable on the selected model.")
        return bytes((4, _STEP[key], {"Up": 2, "Down": 3, "Reset": 0}[p["action"]])), key
    return _move(command, p, old)


def _tally_frames(mode, value):
    header = b"\x7e\x01\x0a\x00"
    if mode == "Single light":
        _require(value != "Preview", "Select two lights or Mix for a separate preview indication.")
        return [header + bytes([2 if value == "Program" else 3])]
    if mode == "Mix":
        return [header + bytes([{"Program": 2, "Preview": 1, "Off": 0}[value]])]
    # Each independent tally has its own switch. Light the new bus before clearing the old one.
    switches = {"Program": [(2, 0), (0, 3)], "Preview": [(0, 2), (3, 0)], "Off": [(0, 3), (3, 0)]}
    return [header + bytes(pair) for pair in switches[value]]


def _frame(body):
    return (len(body) + 2).to_bytes(2, "big") + body


def _text(data):
    raw = data.rstrip(b"\0")
    if not raw.isascii() or not raw.decode().isprintable():
        return ""
    return raw.decode()


def _valid_model(selected, reported, choices):
    name = re.sub("^PTC[ _-]?", "PTC-", reported.upper())
    if not name:
        if selected == "Automatic":
            raise ConnectionFaultError(
                "No model reply. Select the exact camera model or allow UDP 5002 and reconnect.",
                code="invalid_config",
            )
        return ""
    if name not in choices[1:]:
        raise ConnectionFaultError(
            "This address reports a different camera model. Check the camera address.", code="invalid_config"
        )
    if selected not in ("Automatic", name):
        raise ConnectionFaultError(
            f"The camera reports {name}. Check the address or choose Automatic.", code="invalid_config"
        )
    return name


async def _receive(reader):
    head = await reader.readexactly(2)
    length = int.from_bytes(head, "big")
    _check(5 <= length <= 514)
    return head + await reader.readexactly(length - 2)


class _Rejected(CommandRefusedError):
    def __init__(self, code):
        self.code_value = code
        super().__init__(_ERRORS.get(code, f"The camera refused this request (VISCA {code:02X})."))


class DatavideoPTZDriver(BaseDriver):
    DRIVER_INFO: ClassVar[dict] = {
        "id": "datavideo_ptz",
        "name": "Datavideo DVIP PTZ Cameras",
        "manufacturer": "Datavideo",
        "category": "camera",
        "author": "OpenAVC",
        "version": "1.0.0",
        "min_platform_version": "0.37.1",
        "transport": "tcp",
        "ports": [5002],
        "protocols": ["DVIP", "VISCA"],
        "verified": False,
        "simulated": True,
        "source_url": "https://datavideo.com/sg/protocol/153/ptc-145-visca-control-protocol",
        "tags": ["ptz", "dvip", "visca", "camera", "tally", "presets", "broadcast", "rtsp"],
        "description": "Frame shots on six Datavideo PTC cameras over Ethernet. Move the camera, recall "
        "presets, adjust focus, exposure and white balance, and control tally lights. Monitor "
        "lens position and camera settings in OpenAVC.",
        "compatible_models": [
            {
                "manufacturer": "Datavideo",
                "models": ["PTC-140"],
                "confidence": "untested",
                "notes": "HD 20x. Uses its own position format and adds relative moves, "
                "combined zoom and focus, noise reduction, gamma and image controls.",
            },
            {
                "manufacturer": "Datavideo",
                "models": ["PTC-145"],
                "confidence": "untested",
                "notes": "HD 20x. Use the camera controls for automatic tracking. OpenAVC "
                "controls manual shots, presets, tally and lens settings.",
            },
            {
                "manufacturer": "Datavideo",
                "models": ["PTC-280", "PTC-300"],
                "confidence": "untested",
                "notes": "4K. The PTC-280 has 12x zoom and the PTC-300 has 20x. Both support "
                "pan and tilt positioning, presets and lens control.",
            },
            {
                "manufacturer": "Datavideo",
                "models": ["PTC-285", "PTC-305"],
                "confidence": "untested",
                "notes": "4K. The PTC-285 has 12x zoom and the PTC-305 has 20x. Set up tracking "
                "on the camera. Use OpenAVC for manual framing, presets and tally.",
            },
        ],
        "discovery": {
            "manufacturer_alias": ["Datavideo", "Datavideo Technologies"],
            "hostname": ["(?i)^PTC[-_ ]?(?:140|145|280|285|300|305)(?:\\.|$)"],
            "udp_probe": {
                "port": 5002,
                "send_hex": "000b80004554485f524551",
                "expect_regex": "(?i)^\\x00\\x30\\x80\\x00[\\x00\\x01](PTC[-_ "
                "]?(?:140|145|280|285|300|305))\\x00",
                "extract_manufacturer": "Datavideo",
                "extract": {
                    "model": {
                        "regex": "(?i)^\\x00\\x30\\x80\\x00[\\x00\\x01](PTC[-_ "
                        "]?(?:140|145|280|285|300|305))\\x00",
                        "group": 1,
                    }
                },
            },
        },
        "help": {
            "overview": "Use the camera’s Ethernet port for DVIP. For momentary buttons, start the move "
            "on press and stop it on release. Link the switcher’s Program and Preview "
            "readings to Set tally in your project. Give Program priority when both buses "
            "show the same camera.",
            "setup": "1. Connect the camera and OpenAVC to the same network. Allow TCP and UDP 5002. "
            "Close the on-screen menu.\n"
            "2. Use Discovery or enter the camera address. Leave Camera model on Automatic. If "
            "the camera does not report its model, select it. Match the VISCA address to the "
            "camera, usually 1.\n"
            "3. Test a move and its stop off air. Check the tally setting on the camera before "
            "using it on a live production.",
            "connection": "A renamed camera may need its IP address entered manually. After replacing a "
            "camera, choose Automatic again. If control fails, check the VISCA address, "
            "standby, the on-screen menu and any active tracking. Check the picture before "
            "repeating an unconfirmed move.",
        },
        "default_config": {
            "host": "",
            "port": 5002,
            "model": "Automatic",
            "address": 1,
            "tally_format": "Two lights",
            "poll_interval": 3,
            "rtsp_port": 554,
            "stream": "Automatic",
        },
        "config_schema": {
            "host": {"type": "string", "required": True, "label": "Camera address", "default": ""},
            "port": {"type": "integer", "min": 1, "max": 65535, "label": "DVIP port", "default": 5002},
            "model": {
                "type": "enum",
                "values": ["Automatic", "PTC-140", "PTC-145", "PTC-280", "PTC-285", "PTC-300", "PTC-305"],
                "learned_from": "detected_model",
                "label": "Camera model",
                "default": "Automatic",
                "help": "Automatic saves a supported model reported by the camera. Select "
                "the model if UDP is unavailable.",
            },
            "address": {"type": "integer", "min": 1, "max": 7, "label": "VISCA address", "default": 1},
            "tally_format": {
                "type": "enum",
                "values": ["Two lights", "Single light", "Mix"],
                "label": "Tally format",
                "default": "Two lights",
                "help": "Two lights uses separate red and green commands. Select "
                "Single light for on and off only. Use Mix only on firmware "
                "with mixed tally commands.",
            },
            "poll_interval": {
                "type": "integer",
                "min": 0,
                "max": 3600,
                "label": "Refresh interval (s)",
                "default": 3,
                "help": "Refresh the shot and rotate through image settings. Use 0 for manual refresh.",
            },
            "stream": {
                "type": "enum",
                "values": ["Automatic", "Main", "Secondary", "Disabled"],
                "label": "Video preview",
                "default": "Automatic",
                "help": "Automatic uses RTSP channel 1 where available. On the PTC-140, "
                "select a channel only after checking the camera stream path.",
            },
            "rtsp_port": {"type": "integer", "min": 1, "max": 65535, "label": "RTSP port", "default": 554},
        },
        "state_variables": {
            "profile": {"label": "Profile", "type": "string"},
            "detected_model": {"label": "Detected model", "type": "string"},
            "preview_url": {"label": "Preview url", "type": "string"},
            "preview_format": {"label": "Preview format", "type": "string"},
            "last_error": {"label": "Last error", "type": "string"},
            "firmware": {"label": "Firmware", "type": "string"},
            "model_code": {"label": "Model code", "type": "string"},
            "last_remote_button": {"label": "Last remote button", "type": "string"},
            "pan_position": {
                "label": "Pan position (camera units)",
                "type": "integer",
                "min": -524288,
                "max": 524287,
            },
            "tilt_position": {
                "label": "Tilt position (camera units)",
                "type": "integer",
                "min": -524288,
                "max": 524287,
            },
            "last_preset": {"label": "Last preset", "type": "integer", "min": 0, "max": 255},
            "preset_count": {"label": "Preset count", "type": "integer", "min": 0, "max": 255},
            "preset_name_number": {"label": "Preset name number", "type": "integer", "min": 0, "max": 255},
            "preset_name": {"label": "Preset name", "type": "string"},
            "tally": {"label": "Tally", "type": "string"},
            "video_format": {"label": "Video format", "type": "string"},
            "motion": {"label": "Motion", "type": "string"},
            "pan_fault": {"label": "Pan fault", "type": "boolean"},
            "tilt_fault": {"label": "Tilt fault", "type": "boolean"},
            "pan_max_speed": {"label": "Pan max speed", "type": "integer", "min": 1, "max": 255},
            "tilt_max_speed": {"label": "Tilt max speed", "type": "integer", "min": 1, "max": 255},
            "power": {"label": "Power", "type": "boolean", "control": True},
            "focus_mode": {"label": "Focus mode", "type": "string", "control": True},
            "exposure_mode": {"label": "Exposure mode", "type": "string", "control": True},
            "white_balance": {"label": "White balance", "type": "string", "control": True},
            "backlight": {"label": "Backlight", "type": "boolean", "control": True},
            "vertical_flip": {"label": "Vertical flip", "type": "boolean", "control": True},
            "menu": {"label": "Menu", "type": "boolean", "control": True},
            "reverse_pan": {"label": "Reverse pan", "type": "boolean", "control": True},
            "reverse_tilt": {"label": "Reverse tilt", "type": "boolean", "control": True},
            "speed_range": {"label": "Speed range", "type": "string", "control": True},
            "zoom_position": {
                "label": "Zoom position",
                "type": "integer",
                "min": 0,
                "max": 16384,
                "control": True,
            },
            "focus_position": {
                "label": "Focus position",
                "type": "integer",
                "min": 0,
                "max": 65535,
                "control": True,
            },
            "red_gain": {"label": "Red gain", "type": "integer", "min": 0, "max": 255, "control": True},
            "blue_gain": {"label": "Blue gain", "type": "integer", "min": 0, "max": 255, "control": True},
            "iris": {"label": "Iris", "type": "integer", "min": 0, "max": 255, "control": True},
            "shutter": {"label": "Shutter", "type": "integer", "min": 0, "max": 255, "control": True},
            "gain": {"label": "Gain", "type": "integer", "min": 0, "max": 255, "control": True},
            "brightness": {"label": "Brightness", "type": "integer", "min": 0, "max": 32, "control": True},
            "contrast": {"label": "Contrast", "type": "integer", "min": 0, "max": 14, "control": True},
            "detail": {"label": "Detail", "type": "integer", "min": 0, "max": 11, "control": True},
            "saturation": {"label": "Saturation", "type": "integer", "min": 0, "max": 14, "control": True},
            "exposure_compensation": {
                "label": "Exposure compensation",
                "type": "integer",
                "min": 0,
                "max": 14,
                "control": True,
            },
            "gain_limit": {"label": "Gain limit", "type": "integer", "min": 0, "max": 15, "control": True},
            "wide_dynamic_range": {
                "label": "Wide dynamic range",
                "type": "integer",
                "min": 0,
                "max": 15,
                "control": True,
            },
            "noise_reduction_2d": {
                "label": "Noise reduction 2d",
                "type": "integer",
                "min": 0,
                "max": 7,
                "control": True,
            },
            "noise_reduction_3d": {
                "label": "Noise reduction 3d",
                "type": "integer",
                "min": 0,
                "max": 8,
                "control": True,
            },
            "horizontal_flip": {"label": "Horizontal flip", "type": "boolean"},
            "exposure_offset_enabled": {"label": "Exposure offset enabled", "type": "boolean"},
            "gamma": {"label": "Gamma", "type": "string"},
            "flicker": {"label": "Flicker", "type": "string"},
            "image_orientation": {"label": "Image orientation", "type": "string"},
            "ir_receiver": {"label": "IR receiver", "type": "boolean"},
            "preset_speed": {"label": "Preset speed", "type": "integer", "min": 1, "max": 18},
            "speed_preset": {"label": "Preset for speed reading", "type": "integer", "min": 0, "max": 50},
        },
        "device_settings": {
            "focus_mode": {
                "type": "enum",
                "values": ["Auto", "Manual"],
                "label": "Focus mode",
                "default": "Auto",
                "state_key": "focus_mode",
                "setup": False,
            },
            "exposure_mode": {
                "type": "enum",
                "values": ["Auto", "Manual", "Shutter priority", "Iris priority", "Bright"],
                "label": "Exposure mode",
                "default": "Auto",
                "state_key": "exposure_mode",
                "setup": False,
            },
            "backlight": {
                "type": "boolean",
                "label": "Backlight",
                "default": False,
                "state_key": "backlight",
                "setup": False,
            },
            "vertical_flip": {
                "type": "boolean",
                "label": "Vertical flip",
                "default": False,
                "state_key": "vertical_flip",
                "setup": False,
            },
        },
        "quick_actions": ["stop", "home", "focus_once", "refresh"],
        "commands": {
            "refresh": {
                "label": "Refresh camera",
                "params": {},
                "help": "Read the current shot and supported camera settings.",
            },
            "power_on": {"label": "Power on", "params": {}, "sets": {"power": True}},
            "power_off": {"label": "Standby", "params": {}, "sets": {"power": False}},
            "stop": {"label": "Stop pan and tilt", "params": {}},
            "move": {
                "label": "Pan and tilt",
                "params": {
                    "direction": {
                        "label": "Direction",
                        "required": True,
                        "type": "enum",
                        "values": [
                            "Up",
                            "Down",
                            "Left",
                            "Right",
                            "Up left",
                            "Up right",
                            "Down left",
                            "Down right",
                        ],
                    },
                    "pan_speed": {
                        "label": "Pan speed",
                        "required": True,
                        "type": "integer",
                        "min": 1,
                        "max": 24,
                        "default": 8,
                    },
                    "tilt_speed": {
                        "label": "Tilt speed",
                        "required": True,
                        "type": "integer",
                        "min": 1,
                        "max": 20,
                        "default": 8,
                    },
                },
                "help": "Hold to move. Send Stop pan and tilt on release. Maximum speed is 18 on "
                "all models except PTC-140 (24 pan, 20 tilt).",
            },
            "home": {"label": "Home", "params": {}},
            "reset_pan_tilt": {
                "label": "Reinitialize pan and tilt",
                "params": {},
                "confirm": "Move the camera to reinitialize pan and tilt?",
            },
            "move_absolute": {
                "label": "Move to position",
                "params": {
                    "pan": {"label": "Pan", "required": True, "type": "integer", "min": -524288, "max": 524287},
                    "tilt": {"label": "Tilt", "required": True, "type": "integer", "min": -32768, "max": 32767},
                    "speed": {
                        "label": "Speed",
                        "required": True,
                        "type": "integer",
                        "min": 1,
                        "max": 18,
                        "default": 8,
                    },
                },
                "help": "Use the signed camera units shown in Pan position and Tilt "
                "position. The PTC-140 uses a signed 16-bit pan value. Keep "
                "within the camera’s travel.",
            },
            "move_relative": {
                "label": "Move relative",
                "params": {
                    "pan": {"label": "Pan", "required": True, "type": "integer", "min": -32768, "max": 32767},
                    "tilt": {"label": "Tilt", "required": True, "type": "integer", "min": -32768, "max": 32767},
                    "pan_speed": {
                        "label": "Pan speed",
                        "required": True,
                        "type": "integer",
                        "min": 1,
                        "max": 24,
                        "default": 8,
                    },
                    "tilt_speed": {
                        "label": "Tilt speed",
                        "required": True,
                        "type": "integer",
                        "min": 1,
                        "max": 20,
                        "default": 8,
                    },
                },
                "help": "PTC-140 only. Use signed offsets in camera units.",
            },
            "zoom_in": {
                "label": "Zoom in",
                "params": {
                    "speed": {
                        "label": "Speed",
                        "required": True,
                        "type": "integer",
                        "min": 0,
                        "max": 15,
                        "default": 3,
                    }
                },
                "help": "Use 0–7, or 0–15 on the PTC-140. Send Stop zoom on release.",
            },
            "zoom_out": {
                "label": "Zoom out",
                "params": {
                    "speed": {
                        "label": "Speed",
                        "required": True,
                        "type": "integer",
                        "min": 0,
                        "max": 15,
                        "default": 3,
                    }
                },
                "help": "Use 0–7, or 0–15 on the PTC-140. Send Stop zoom on release.",
            },
            "zoom_stop": {"label": "Stop zoom", "params": {}},
            "focus_far": {
                "label": "Focus far",
                "params": {
                    "speed": {
                        "label": "Speed",
                        "required": True,
                        "type": "integer",
                        "min": 0,
                        "max": 15,
                        "default": 3,
                    }
                },
                "help": "Use 0–7, or 0–15 on the PTC-140. Send Stop focus on release.",
            },
            "focus_near": {
                "label": "Focus near",
                "params": {
                    "speed": {
                        "label": "Speed",
                        "required": True,
                        "type": "integer",
                        "min": 0,
                        "max": 15,
                        "default": 3,
                    }
                },
                "help": "Use 0–7, or 0–15 on the PTC-140. Send Stop focus on release.",
            },
            "focus_stop": {"label": "Stop focus", "params": {}},
            "focus_once": {"label": "One-push focus", "params": {}},
            "white_balance_once": {"label": "One-push white balance", "params": {}},
            "set_zoom_and_focus": {
                "label": "Set zoom and focus",
                "params": {
                    "zoom": {"label": "Zoom", "required": True, "type": "integer", "min": 0, "max": 16384},
                    "focus": {"label": "Focus", "required": True, "type": "integer", "min": 0, "max": 65535},
                },
                "help": "PTC-140 only. Move both lens settings in one command.",
            },
            "recall_preset": {
                "label": "Recall preset",
                "params": {
                    "preset": {"label": "Preset", "required": True, "type": "integer", "min": 0, "max": 254}
                },
                "help": "Move to a saved shot.",
            },
            "store_preset": {
                "label": "Store preset",
                "params": {
                    "preset": {"label": "Preset", "required": True, "type": "integer", "min": 0, "max": 254}
                },
                "help": "Preset numbers start at 0. Storing or deleting a shot changes the camera’s memory.",
                "confirm": "Replace the shot at this preset with the current view?",
            },
            "delete_preset": {
                "label": "Delete preset",
                "params": {
                    "preset": {"label": "Preset", "required": True, "type": "integer", "min": 0, "max": 254}
                },
                "help": "Preset numbers start at 0. Storing or deleting a shot changes the camera’s memory.",
                "confirm": "Delete the shot saved at this preset?",
            },
            "get_preset_name": {
                "label": "Read preset name",
                "params": {
                    "preset": {"label": "Preset", "required": True, "type": "integer", "min": 1, "max": 255}
                },
                "help": "Optional DVIP directory. Name entries start at 1 and appear "
                "separately from the last preset used.",
            },
            "set_tally": {
                "label": "Set tally",
                "params": {
                    "value": {
                        "label": "Value",
                        "required": True,
                        "type": "enum",
                        "values": ["Off", "Program", "Preview"],
                    }
                },
                "help": "Program lights red and Preview lights green in two-light mode. "
                "Single light supports Program and Off.",
            },
            "menu_enter": {
                "label": "Menu enter",
                "params": {},
                "help": "Confirm the highlighted item in the camera menu on models other than the PTC-140.",
            },
            "set_focus_mode": {
                "label": "Set focus mode",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "enum", "values": ["Auto", "Manual"]}
                },
                "sets": {"focus_mode": "{value}"},
            },
            "set_exposure_mode": {
                "label": "Set exposure mode",
                "params": {
                    "value": {
                        "label": "Value",
                        "required": True,
                        "type": "enum",
                        "values": ["Auto", "Manual", "Shutter priority", "Iris priority", "Bright"],
                    }
                },
                "sets": {"exposure_mode": "{value}"},
            },
            "set_white_balance": {
                "label": "Set white balance",
                "params": {
                    "value": {
                        "label": "Value",
                        "required": True,
                        "type": "enum",
                        "values": ["Auto", "Indoor", "Outdoor", "One push", "Manual"],
                    }
                },
                "help": "On the PTC-140 choose a Kelvin setting with Set color "
                "temperature instead of Indoor or Outdoor.",
                "sets": {"white_balance": "{value}"},
            },
            "set_backlight": {
                "label": "Set backlight",
                "params": {"value": {"label": "Value", "required": True, "type": "boolean"}},
                "sets": {"backlight": "{value}"},
            },
            "set_vertical_flip": {
                "label": "Set vertical flip",
                "params": {"value": {"label": "Value", "required": True, "type": "boolean"}},
                "sets": {"vertical_flip": "{value}"},
            },
            "set_menu": {
                "label": "Set menu",
                "params": {"value": {"label": "Value", "required": True, "type": "boolean"}},
                "help": "Close the on-screen menu before resuming normal camera control.",
                "sets": {"menu": "{value}"},
            },
            "set_reverse_pan": {
                "label": "Set reverse pan",
                "params": {"value": {"label": "Value", "required": True, "type": "boolean"}},
                "sets": {"reverse_pan": "{value}"},
            },
            "set_reverse_tilt": {
                "label": "Set reverse tilt",
                "params": {"value": {"label": "Value", "required": True, "type": "boolean"}},
                "sets": {"reverse_tilt": "{value}"},
            },
            "set_speed_range": {
                "label": "Set speed range",
                "params": {
                    "value": {
                        "label": "Value",
                        "required": True,
                        "type": "enum",
                        "values": ["Slow", "Middle", "Fast"],
                    }
                },
                "sets": {"speed_range": "{value}"},
            },
            "set_zoom_position": {
                "label": "Set zoom position",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "integer", "min": 0, "max": 16384}
                },
                "sets": {"zoom_position": "{value}"},
            },
            "set_focus_position": {
                "label": "Set focus position",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "integer", "min": 0, "max": 65535}
                },
                "help": "Use a camera position code within the current exposure or lens range.",
                "sets": {"focus_position": "{value}"},
            },
            "set_red_gain": {
                "label": "Set red gain",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "integer", "min": 0, "max": 255}
                },
                "sets": {"red_gain": "{value}"},
            },
            "set_blue_gain": {
                "label": "Set blue gain",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "integer", "min": 0, "max": 255}
                },
                "sets": {"blue_gain": "{value}"},
            },
            "set_iris": {
                "label": "Set iris",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "integer", "min": 0, "max": 255}
                },
                "help": "Use a camera position code within the current exposure or lens range.",
                "sets": {"iris": "{value}"},
            },
            "set_shutter": {
                "label": "Set shutter",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "integer", "min": 0, "max": 255}
                },
                "help": "Use a camera position code within the current exposure or lens range.",
                "sets": {"shutter": "{value}"},
            },
            "set_gain": {
                "label": "Set gain",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "integer", "min": 0, "max": 255}
                },
                "help": "For models other than the PTC-140. Use a gain code within the camera’s range.",
                "sets": {"gain": "{value}"},
            },
            "set_brightness": {
                "label": "Set brightness",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "integer", "min": 0, "max": 32}
                },
                "help": "PTC-140 only. Use the value supported by the current camera mode.",
                "sets": {"brightness": "{value}"},
            },
            "set_contrast": {
                "label": "Set contrast",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "integer", "min": 0, "max": 14}
                },
                "help": "PTC-140 only. Use the value supported by the current camera mode.",
                "sets": {"contrast": "{value}"},
            },
            "set_detail": {
                "label": "Set detail",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "integer", "min": 0, "max": 11}
                },
                "help": "PTC-140 only. Use the value supported by the current camera mode.",
                "sets": {"detail": "{value}"},
            },
            "set_saturation": {
                "label": "Set saturation",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "integer", "min": 0, "max": 14}
                },
                "help": "PTC-140 only. Use the value supported by the current camera mode.",
                "sets": {"saturation": "{value}"},
            },
            "set_exposure_compensation": {
                "label": "Set exposure compensation",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "integer", "min": 0, "max": 14}
                },
                "help": "PTC-140 only. Use the value supported by the current camera mode.",
                "sets": {"exposure_compensation": "{value}"},
            },
            "set_gain_limit": {
                "label": "Set gain limit",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "integer", "min": 0, "max": 15}
                },
                "help": "PTC-140 only. Use the value supported by the current camera mode.",
                "sets": {"gain_limit": "{value}"},
            },
            "set_wide_dynamic_range": {
                "label": "Set wide dynamic range",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "integer", "min": 0, "max": 15}
                },
                "help": "PTC-140 only. Use the value supported by the current camera mode.",
                "sets": {"wide_dynamic_range": "{value}"},
            },
            "set_noise_reduction_2d": {
                "label": "Set noise reduction 2d",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "integer", "min": 0, "max": 7}
                },
                "help": "PTC-140 only. Use the value supported by the current camera mode.",
                "sets": {"noise_reduction_2d": "{value}"},
            },
            "set_noise_reduction_3d": {
                "label": "Set noise reduction 3d",
                "params": {
                    "value": {"label": "Value", "required": True, "type": "integer", "min": 0, "max": 8}
                },
                "help": "PTC-140 only. Use the value supported by the current camera mode.",
                "sets": {"noise_reduction_3d": "{value}"},
            },
            "adjust_red_gain": {
                "label": "Adjust red gain",
                "params": {
                    "action": {
                        "label": "Action",
                        "required": True,
                        "type": "enum",
                        "values": ["Up", "Down", "Reset"],
                    }
                },
                "help": "Change by one step or restore the camera default.",
            },
            "adjust_blue_gain": {
                "label": "Adjust blue gain",
                "params": {
                    "action": {
                        "label": "Action",
                        "required": True,
                        "type": "enum",
                        "values": ["Up", "Down", "Reset"],
                    }
                },
                "help": "Change by one step or restore the camera default.",
            },
            "adjust_iris": {
                "label": "Adjust iris",
                "params": {
                    "action": {
                        "label": "Action",
                        "required": True,
                        "type": "enum",
                        "values": ["Up", "Down", "Reset"],
                    }
                },
                "help": "Change by one step or restore the camera default.",
            },
            "adjust_shutter": {
                "label": "Adjust shutter",
                "params": {
                    "action": {
                        "label": "Action",
                        "required": True,
                        "type": "enum",
                        "values": ["Up", "Down", "Reset"],
                    }
                },
                "help": "Change by one step or restore the camera default.",
            },
            "adjust_gain": {
                "label": "Adjust gain",
                "params": {
                    "action": {
                        "label": "Action",
                        "required": True,
                        "type": "enum",
                        "values": ["Up", "Down", "Reset"],
                    }
                },
                "help": "Change by one step or restore the camera default.",
            },
            "adjust_brightness": {
                "label": "Adjust brightness",
                "params": {
                    "action": {
                        "label": "Action",
                        "required": True,
                        "type": "enum",
                        "values": ["Up", "Down", "Reset"],
                    }
                },
                "help": "Change by one step or restore the camera default. PTC-140 only.",
            },
            "adjust_exposure_compensation": {
                "label": "Adjust exposure compensation",
                "params": {
                    "action": {
                        "label": "Action",
                        "required": True,
                        "type": "enum",
                        "values": ["Up", "Down", "Reset"],
                    }
                },
                "help": "Change by one step or restore the camera default. PTC-140 only.",
            },
            "adjust_detail": {
                "label": "Adjust detail",
                "params": {
                    "action": {
                        "label": "Action",
                        "required": True,
                        "type": "enum",
                        "values": ["Up", "Down", "Reset"],
                    }
                },
                "help": "Change by one step or restore the camera default. PTC-140 only.",
            },
            "adjust_wide_dynamic_range": {
                "label": "Adjust wide dynamic range",
                "params": {
                    "action": {
                        "label": "Action",
                        "required": True,
                        "type": "enum",
                        "values": ["Up", "Down", "Reset"],
                    }
                },
                "help": "Change by one step or restore the camera default. PTC-140 only.",
            },
            "set_horizontal_flip": {
                "label": "Set horizontal flip",
                "params": {"value": {"label": "Value", "required": True, "type": "boolean"}},
                "help": "PTC-140 only.",
                "sets": {"horizontal_flip": "{value}"},
            },
            "set_exposure_offset_enabled": {
                "label": "Set exposure offset enabled",
                "params": {"value": {"label": "Value", "required": True, "type": "boolean"}},
                "help": "PTC-140 only.",
                "sets": {"exposure_offset_enabled": "{value}"},
            },
            "set_gamma": {
                "label": "Set gamma",
                "params": {
                    "value": {
                        "label": "Value",
                        "required": True,
                        "type": "enum",
                        "values": ["Default", "0.45", "0.50", "0.55", "0.63"],
                    }
                },
                "help": "PTC-140 only.",
                "sets": {"gamma": "{value}"},
            },
            "set_flicker": {
                "label": "Set flicker",
                "params": {
                    "value": {
                        "label": "Value",
                        "required": True,
                        "type": "enum",
                        "values": ["Off", "50 Hz", "60 Hz"],
                    }
                },
                "help": "PTC-140 only.",
                "sets": {"flicker": "{value}"},
            },
            "set_image_orientation": {
                "label": "Set image orientation",
                "params": {
                    "value": {
                        "label": "Value",
                        "required": True,
                        "type": "enum",
                        "values": ["Normal", "Horizontal", "Vertical", "Both"],
                    }
                },
                "help": "PTC-140 only.",
                "sets": {"image_orientation": "{value}"},
            },
            "set_ir_receiver": {
                "label": "Set ir receiver",
                "params": {"value": {"label": "Value", "required": True, "type": "boolean"}},
                "help": "PTC-140 only.",
                "sets": {"ir_receiver": "{value}"},
            },
            "set_color_temperature": {
                "label": "Set color temperature",
                "params": {
                    "value": {
                        "label": "Value",
                        "required": True,
                        "type": "enum",
                        "values": [
                            "3000 K",
                            "3500 K",
                            "4000 K",
                            "4500 K",
                            "5000 K",
                            "5500 K",
                            "6000 K",
                            "6500 K",
                            "7000 K",
                        ],
                    }
                },
                "help": "PTC-140 only. Read the selected temperature from White balance.",
                "sets": {"white_balance": "{value}"},
            },
            "set_preset_speed": {
                "label": "Set preset speed",
                "params": {
                    "preset": {"label": "Preset", "required": True, "type": "integer", "min": 0, "max": 50},
                    "speed": {"label": "Speed", "required": True, "type": "integer", "min": 1, "max": 18},
                },
                "help": "Set the move speed of one preset on models other than the PTC-140.",
            },
            "set_speed_limit": {
                "label": "Set pan and tilt speed limit",
                "params": {
                    "speed": {"label": "Speed", "required": True, "type": "integer", "min": 1, "max": 18}
                },
                "help": "For models other than the PTC-140.",
            },
            "get_preset_speed": {
                "label": "Read preset speed",
                "params": {
                    "preset": {"label": "Preset", "required": True, "type": "integer", "min": 0, "max": 50}
                },
            },
            "set_remote_events": {
                "label": "Report remote buttons",
                "params": {"enabled": {"label": "Enabled", "required": True, "type": "boolean"}},
                "help": "PTC-140 only. Enable or disable messages for the supported infrared remote buttons.",
            },
            "read_position": {
                "label": "Read position",
                "params": {},
                "help": "Read the current camera values.",
            },
            "read_lens": {"label": "Read lens", "params": {}, "help": "Read the current camera values."},
            "read_exposure": {
                "label": "Read exposure",
                "params": {},
                "help": "Read the current camera values.",
            },
            "read_color": {"label": "Read color", "params": {}, "help": "Read the current camera values."},
            "read_tally": {"label": "Read tally", "params": {}, "help": "Read the current camera values."},
            "read_preset": {"label": "Read preset", "params": {}, "help": "Read the current camera values."},
            "read_orientation": {
                "label": "Read orientation",
                "params": {},
                "help": "Read the current camera values.",
            },
            "read_motion": {"label": "Read motion", "params": {}, "help": "Read the current camera values."},
            "read_version": {"label": "Read version", "params": {}, "help": "Read the current camera values."},
            "set_video_format": {
                "label": "Set video format",
                "params": {
                    "value": {
                        "label": "Value",
                        "required": True,
                        "type": "enum",
                        "values": [
                            "1080p60",
                            "1080p59.94",
                            "1080p50",
                            "1080p30",
                            "1080p29.97",
                            "1080p25",
                            "1080i60",
                            "1080i59.94",
                            "1080i50",
                            "720p60",
                            "720p59.94",
                            "720p50",
                            "2160p60",
                            "2160p59.94",
                            "2160p50",
                            "2160p30",
                            "2160p29.97",
                            "2160p25",
                        ],
                    }
                },
                "help": "Use a format supported by the connected display and camera "
                "output. The PTC-140 and PTC-145 are HD only. The 4K modes "
                "require a compatible output.",
                "confirm": "Change the output format? This can interrupt live video.",
                "sets": {"video_format": "{value}"},
            },
            "read_video_format": {"label": "Read video format", "params": {}},
            "focus_one_push_mode": {
                "label": "Select one-push focus mode",
                "params": {},
                "help": "PTC-140 only. Use One-push focus to trigger a focus adjustment.",
            },
        },
    }

    def __init__(self, device_id, config, state, events):
        super().__init__(device_id, {**self.DRIVER_INFO["default_config"], **config}, state, events)
        self._lock = asyncio.Lock()
        self._task = self._writer = self._pending = None
        self._skip = set()
        self._ack = None
        self._cycle = 0

    async def _create_transport(self, transport_type):
        schema = self.DRIVER_INFO["config_schema"]
        for key in ("port", "address", "model", "tally_format", "stream", "rtsp_port"):
            try:
                self.config[key] = _value(self.config[key], schema[key])
            except CommandParamError as exc:
                raise ConnectionFaultError(
                    f"Check {schema[key]['label']}. {exc}", code="invalid_config"
                ) from exc
        self._target = 0x80 + self.config["address"]
        self._source = (8 + self.config["address"]) << 4
        self._mix = self.config["tally_format"] == "Mix"

    async def _datagram(self, sock, query, header, size):
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(sock, query)
        self.record_traffic("tx", query)
        for _ in range(6):
            packet = await loop.sock_recv(sock, size + 1)
            self.record_traffic("rx", packet)
            if len(packet) == size and packet[:4] == header:
                return packet[4:]
        return None

    async def _udp(self, cmd, body, size):
        peer = self._writer.get_extra_info("peername")
        if len(peer) != 2:
            return None
        port = self.config["port"] if peer[0] == "127.0.0.1" else 5002
        target = self.udp_redirect or (peer[0], port)
        header = bytes([0, size, 0x81, cmd])
        with suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            sock.bind((self._writer.get_extra_info("sockname")[0], 0))
            await asyncio.get_running_loop().sock_connect(sock, target)
            for _ in range(2):
                with suppress(TimeoutError):
                    async with asyncio.timeout(0.35):
                        return await self._datagram(sock, _frame(header[2:] + body), header, size)
        return None

    def _preview(self):
        stream = self.config["stream"]
        if stream == "Automatic" and self._old:
            stream = "Disabled"
        if stream == "Disabled":
            return {"preview_url": "", "preview_format": ""}
        number = 2 if stream == "Secondary" else 1
        host = self.config["host"]
        if ":" in host:
            host = f"[{host}]"
        return {"preview_url": f"rtsp://{host}:{self.config['rtsp_port']}/{number}", "preview_format": "rtsp"}

    async def _post_connect(self):
        async with self._lock, asyncio.timeout(8):
            self.set_states({k: None for k in self.DRIVER_INFO["state_variables"]})
            host = self.config["host"]
            source = self.local_address(host)
            reader, self._writer = await asyncio.open_connection(
                host, self.config["port"], local_addr=(source, 0) if source else None
            )
            raw = await self._udp(0x41, b"GET_MODEL_NAME", 20)
            model = self.config["model"]
            reported = _valid_model(
                model, _text(raw or b""), self.DRIVER_INFO["config_schema"]["model"]["values"]
            )
            if getattr(self, "_model", None) != (reported or model):
                self._skip.clear()
            self._model = reported or model
            self._old = self._model == "PTC-140"
            self._cycle = 0
            self._task = asyncio.create_task(self._listen(reader))
            await self._read("power")
            self.set_states(
                {
                    "profile": self._model,
                    "detected_model": reported or None,
                    "last_error": "",
                    **self._preview(),
                }
            )

    def _link_alive(self):
        return self._task is not None and not self._task.done() and not self._writer.is_closing()

    async def _close_session(self):
        async with self._lock:
            task, self._task = self._task, None
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            writer, self._writer = self._writer, None
            if writer:
                writer.close()
                with suppress(OSError, TimeoutError):
                    await asyncio.wait_for(writer.wait_closed(), 1)

    def _reply(self, body):
        _check(len(body) >= 2 and body[0] == self._source)
        if body[1] == 7:
            _check(len(body) == 6 and body[2:4] == b"\x7d\x01")
            self.set_state("last_remote_button", _REMOTE.get(tuple(body[4:]), "Other"))
            return
        self._accept_reply(body)

    def _accept_reply(self, body):
        _check(self._pending is not None and not self._pending.done())
        kind, slot = body[1] >> 4, body[1] & 15
        if kind == 6:
            _check(len(body) == 3 and slot in (0, 1, 2))
            _check(self._ack in (None, slot))
            self._pending.set_exception(_Rejected(body[2]))
        elif kind == 4:
            self._accept(slot, body)
        else:
            _check(kind == 5)
            self._finish(slot, body[2:])

    def _accept(self, slot, body):
        _check(len(body) == 2 and not self._reading)
        _check(slot in (1, 2) and self._ack is None)
        self._ack = slot

    def _finish(self, slot, data):
        _check(bool(data) == self._reading)
        expected = 0 if self._ack is None else self._ack
        _check(slot == expected)
        self._pending.set_result(data)

    async def _listen(self, reader):
        try:
            while True:
                frame = await _receive(reader)
                self.record_traffic("rx", frame)
                _check(frame[-1] == 255)
                for body in frame[2:-1].split(b"\xff"):
                    self._reply(body)
        except (OSError, EOFError) as exc:
            if self._pending and not self._pending.done():
                self._pending.set_exception(ConnectionError(_BAD))
            self.set_state("last_error", str(exc) or _BAD)
            self._handle_transport_disconnect()

    async def _exchange(self, payload, read):
        if not self._link_alive():
            raise ConnectionError("Camera is offline.")
        frame = _frame(bytes([self._target, 9 if read else 1]) + payload + b"\xff")
        self._pending = asyncio.get_running_loop().create_future()
        self._reading = read
        self._ack = None
        try:
            async with asyncio.timeout(1.8 if read else 15):
                self._writer.write(frame)
                self.record_traffic("tx", frame)
                await self._writer.drain()
                return await self._pending
        except (OSError, asyncio.CancelledError):
            self._writer.close()
            raise
        finally:
            self._pending = None

    async def _read(self, key):
        data = await self._exchange(_query(key), True)
        values = _decode(key, data, self._old, self._mix)
        self.set_states(values)
        return values

    async def _optional(self, key):
        if key in self._skip or not _supported(key, self._old):
            return
        try:
            await self._read(key)
        except _Rejected as exc:
            if exc.code_value == 2:
                self._skip.add(key)
        except TimeoutError:
            # Never consume a late answer as the next inquiry's reply.
            # Reconnect without the silent optional inquiry. Refresh retries it.
            self._skip.add(key)
            raise

    async def _directory(self, preset=None):
        if preset is None:
            data = await self._udp(0x43, b"GET_PRESET_COUNT", 6)
            self.set_state("preset_count", data[1] if data and data[0] == 6 else None)
            return
        data = await self._udp(0x44, b"GET_PRESET_NAME" + bytes([preset]), 36)
        if data is None:
            raise CommandRefusedError(
                "No preset name reply. Check UDP 5002 and camera support for named presets."
            )
        self.set_states(
            {"preset_name_number": preset, "preset_name": data.rstrip(b"\x00").decode("utf-8", "replace")}
        )

    async def _initial_sync(self):
        async with self._lock:
            if self.get_state("power"):
                await self._optional("menu")
                if not self.get_state("menu"):
                    for key in (
                        "position",
                        "last_preset",
                        "tally",
                        "focus_mode",
                        "exposure_mode",
                        "white_balance",
                    ):
                        await self._optional(key)
            await self._directory()

    async def _liveness_probe(self):
        async with self._lock:
            await self._read("power")

    async def _current(self):
        await self._read("power")
        if self.get_state("power"):
            await self._optional("menu")
            return not self.get_state("menu")
        return False

    async def poll(self):
        async with self._lock:
            if not await self._current():
                return
        group = _POLL[self._cycle % len(_POLL)]
        if self._old:
            group = (*group, "zoom_position")
        self._cycle += 1
        for key in dict.fromkeys(("position", "last_preset", "tally", *group)):
            async with self._lock:
                if self.get_state("menu") or not self.get_state("power"):
                    return
                await self._optional(key)

    async def _refresh(self):
        if not await self._current():
            return
        self._skip.clear()
        for key in dict.fromkeys(k for group in _GROUPS.values() for k in group):
            await self._optional(key)
        await self._optional("system")
        await self._directory()

    async def _speed(self, preset):
        _require(not self._old, "Preset speed requires a model other than the PTC-140.")
        data = await self._exchange(bytes((0x7E, 1, 11, preset)), True)
        _check(len(data) == 1 and 1 <= data[0] <= 18)
        self.set_states({"speed_preset": preset, "preset_speed": data[0]})

    async def _read_back(self, key, p):
        if key == "preset_speed":
            await self._speed(p["preset"])
        elif key == "lens":
            await self._read("zoom_position")
            await self._read("focus_position")
        elif key:
            await self._read(key)

    def _verify_setting(self, key, p):
        # Mechanical moves can still be settling. A mode change is immediate.
        if key not in ("focus_mode", "white_balance", "exposure_mode", "backlight", "tally", "menu"):
            return
        if "value" in p and self.get_state(key) != p["value"]:
            raise CommandPartialError(
                "The camera accepted the request but reported a different setting. Check the camera mode."
            )

    async def _action(self, frames, key, p):
        done = False
        try:
            for frame in frames:
                await self._exchange(frame, False)
                done = True
            await self._read_back(key, p)
            self._verify_setting(key, p)
        except _Rejected as exc:
            if done:
                raise CommandPartialError(
                    "Camera accepted a change but refused the following request. Check the camera. " + str(exc)
                ) from exc
            raise
        except OSError as exc:
            raise CommandPartialError(_UNCERTAIN) from exc

    async def _execute(self, command, p):
        if command == "refresh":
            return await self._refresh()
        if command == "get_preset_name":
            return await self._directory(p["preset"])
        self._ready(command)
        return await self._perform(command, p)

    def _ready(self, command):
        if command in ("power_on", "power_off", "stop", "zoom_stop", "focus_stop"):
            return
        if self.get_state("power") is False:
            raise CommandRefusedError("Power on the camera first.")
        if self.get_state("menu") and command not in ("set_menu", "menu_enter"):
            raise CommandRefusedError("Close the camera menu before sending this command.")

    async def _group(self, name):
        for key in _GROUPS[name]:
            if _supported(key, self._old):
                await self._read(key)

    async def _perform(self, command, p):
        if command == "read_video_format":
            return await self._read("video_format" if self._old else "system")
        if command == "focus_one_push_mode":
            _require(self._old, "Use one-push focus mode on the PTC-140.")
            return await self._action([bytes([4, 0x38, 4])], "focus_mode", p)
        if command.startswith("read_"):
            return await self._group(command[5:])
        if command == "get_preset_speed":
            return await self._speed(p["preset"])
        if command == "set_tally":
            return await self._action(_tally_frames(self.config["tally_format"], p["value"]), "tally", p)
        frame, key = _plan(command, p, self._model)
        await self._action([frame], key, p)

    async def set_device_setting(self, key, value):
        _require(key in self.DRIVER_INFO["device_settings"], "Select a camera setting.")
        if isinstance(value, str) and self.DRIVER_INFO["device_settings"][key]["type"] == "boolean":
            value = {"true": True, "false": False, "1": True, "0": False}.get(value.lower(), value)
        await self.send_command("set_" + key, {"value": value})

    async def send_command(self, command, params=None):
        p = _parameters(self.DRIVER_INFO["commands"].get(command), {} if params is None else params)
        async with self._lock:
            if not self._link_alive():
                raise CommandRefusedError("Connect to the camera first.")
            await self._run(command, p)

    async def _run(self, command, p):
        self.set_state("last_error", "")
        try:
            await self._execute(command, p)
        except (CommandParamError, CommandRefusedError, CommandPartialError) as exc:
            self.set_state("last_error", str(exc))
            raise
        except OSError as exc:
            self.set_state("last_error", str(exc) or _BAD)
            raise CommandRefusedError(
                "Could not read the camera. Check the address and DVIP connection."
            ) from exc

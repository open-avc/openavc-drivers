"""Lumens PS753 desktop document camera, RS155 over RS-232.

Python matches half-duplex six-byte replies, separates motion flags from the
result, and handles variable-width position and exposure words. No subscription
is defined. Poll, read back writes, and follow lens motion until it stops.
"""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

from openavc.drivers.base import BaseDriver
from openavc.transport.frame_parsers import CallableFrameParser

try:
    from openavc.drivers.base import CommandRefusedError
except ImportError:  # OpenAVC before 0.37.1

    class CommandRefusedError(RuntimeError):
        """A value or operation refused by the camera."""


_STATUS = 0xB7
_READ = {
    "power": _STATUS,
    "frozen": 0x78,
    "lamp": 0x50,
    "rotation": 0x77,
    "source": 0x79,
    "image_mode": 0x7A,
    "picture": 0x51,
    "zoom_limit": 0x61,
    "zoom_report": 0x8A,
    "focus": 0x64,
    "auto_exposure": 0x46,
    "brightness": 0x89,
    "audio_source": 0xD9,
    "audio_level": 0xD5,
    "audio_volume": 0xD7,
}
_FIELDS = {code: key for key, code in _READ.items()}
_KEYS = {
    "power_on": (0xB1, 1),
    "power_off": (0xB1, 0),
    "freeze": (0x2C, 1),
    "go_live": (0x2C, 0),
    "playback": (0xB3, 0),
    "pip": (0xB3, 1),
    "pan_on": (0x26, 1),
    "pan_off": (0x26, 0),
    "record_toggle": (0xB2, 1),
    "capture_delete": (0xB2, 0),
    "auto_tune": (0x22, 0),
    "white_balance": (0x22, 1),
    "focus_once": (0xA3, 1),
    "brightness_down": (0x39, 0),
    "brightness_up": (0x39, 1),
    "focus_step_down": (0x1C, 0),
    "focus_step_up": (0x1C, 1),
    "zoom_stop": (0x11, 0),
    "focus_stop": (0x1A, 0),
    "slide_show_on": (0x04, 1),
    "slide_show_off": (0x04, 0),
    "factory_reset": (0x03, 1),
}
_SELECTIONS = {
    "lamp": 0xC1,
    "rotation": 0xB4,
    "source": 0x3A,
    "mask": 0x27,
    "zoom_limit": 0x40,
    "image_mode": 0xA9,
    "picture": 0xA7,
    "audio_source": 0xD8,
}
_LAMPS = (0, 2, 3)
_MOTION = {
    "zoom_in": (0x11, 0x20),
    "zoom_out": (0x11, 0x30),
    "focus_far": (0x1A, 0x20),
    "focus_near": (0x1A, 0x30),
}
_LEVELS = {"set_audio_level": 0xD4, "set_audio_volume": 0xD6}
_EXPOSURE = ("auto_exposure", "brightness")
_LENS = ("zoom_report", "focus")
_ALL = tuple(k for k in _READ if k != "power")
_AFTER = {
    0x2C: ("frozen",),
    0xC1: ("lamp",),
    0xB4: ("rotation",),
    0x3A: ("source",),
    0x40: ("zoom_limit", "zoom_report"),
    0xA9: ("image_mode",) + _EXPOSURE,
    0xA7: ("picture",),
    0xD8: ("audio_source", "audio_level"),
    0xD4: ("audio_level",),
    0xD6: ("audio_volume",),
    0x30: _EXPOSURE,
    0x39: _EXPOSURE,
    0x22: _EXPOSURE + _LENS,
    0x13: _LENS,
    0x12: _LENS,
    0x1B: ("focus",),
    0x1C: ("focus",),
    0xA3: ("focus",),
}
_RESULTS = {
    1: "The camera rejected the command. Check the selected value and camera settings.",
    2: "The camera is busy or the command is unavailable in this mode.",
    3: "The camera returned an unknown command status.",
}


def _frame(buffer):
    # Start and end bytes are also legal inside the packet, including the menu opcode.
    start = buffer.find(b"\xa0")
    if start < 0:
        return None, b""
    data = buffer[start:]
    if len(data) < 6:
        return None, data
    if data[5] != 0xAF:
        return None, data[1:]
    return data[:6], data[6:]


def _packet(code, low=0, high=0, last=0):
    return bytes((0xA0, code, low, high, last, 0xAF))


def _number(value, field):
    raw = str(value)
    if raw == "" or value is None:
        raw = str(field.get("default", ""))
    valid = raw.isascii() and raw.isdecimal() and len(raw) <= 3
    if not valid or not field["min"] <= int(raw) <= field["max"]:
        raise CommandRefusedError(
            f"Choose a whole number from {field['min']} to {field['max']} for {field['label']}."
        )
    return int(raw)


def _choice(value, field):
    try:
        return field["values"].index(value)
    except ValueError as exc:
        raise CommandRefusedError(
            f"Choose a listed value for {field['label']}."
        ) from exc


def _action(cmd, n):
    if cmd in _MOTION:
        code, base = _MOTION[cmd]
        return code, base + n
    if cmd in ("zoom_step_in", "zoom_step_out"):
        return 0x12, int(cmd == "zoom_step_in"), n
    if cmd in ("save_preset", "load_preset"):
        return 0x03, 0, int(cmd == "save_preset"), n
    if cmd in _LEVELS:
        return _LEVELS[cmd], n
    lo, hi = n.to_bytes(2, "little")
    if cmd in ("set_zoom", "set_focus"):
        return (0x13 if cmd == "set_zoom" else 0x1B), lo, hi
    if cmd in ("set_brightness", "set_auto_brightness"):
        return 0x30, int(cmd == "set_auto_brightness"), lo, hi
    raise CommandRefusedError("Unknown camera command.")


def _control(cmd, params, spec):
    if cmd in _KEYS:
        return _KEYS[cmd]
    key, field = next(iter(spec["params"].items()))
    value = params.get(key)
    if field["type"] == "integer":
        return _action(cmd, _number(value, field))
    index = _choice(value, field)
    if cmd == "menu_key":
        return 0xA0, index + 1
    return _SELECTIONS[key], _LAMPS[index] if key == "lamp" else index


def _valid_stream(url):
    if url.scheme != "rtsp" or not url.hostname:
        return False
    if url.username is not None or url.port == 0:
        return False
    return not url.query and not url.fragment


def _preview(value):
    # The serial protocol cannot report the RTSP address. Never expose credentials as state.
    if not value.isprintable() or " " in value:
        return ""
    try:
        return value if _valid_stream(urlsplit(value)) else ""
    except ValueError:
        return ""


def _decode(code, lo, hi, field):
    if code == _STATUS:
        return bool(hi) if lo == 1 and hi <= 1 else None
    if code in (0x64, 0x89):
        word = lo + 256 * hi
        return word if word <= field["max"] else None
    if hi != 0:
        return None
    if field["type"] == "boolean":
        return bool(lo) if lo <= 1 else None
    if field["type"] == "enum":
        return _enum_value(code, lo, field["values"])
    return lo if lo <= field["max"] else None


def _enum_value(code, value, values):
    if code == 0x50:
        return values[_LAMPS.index(value)] if value in _LAMPS else None
    return values[value] if value < len(values) else None


class LumensPS753Driver(BaseDriver):
    DRIVER_INFO = {  # noqa: RUF012 - the catalog reads this literal
        "id": "lumens_ps753",
        "name": "Lumens PS753 Document Camera",
        "manufacturer": "Lumens",
        "category": "camera",
        "version": "1.0.0",
        "author": "OpenAVC",
        "description": "Control the Lumens PS753 over RS-232. Frame and freeze a page, switch to HDMI, "
        "recall eight presets, select the microphone or line input and adjust the light or "
        "backlight.",
        "source_url": "https://www.mylumens.com/Download/RS155%20-%20PS753%20RS-232%20command%20set_1_1.pdf",
        "tags": [
            "document-camera",
            "visualizer",
            "4k",
            "lectern",
            "classroom",
            "rs232",
            "ps753",
            "ladibug",
        ],
        "verified": False,
        "simulated": True,
        "ports": [],
        "min_platform_version": "0.36.0",
        "compatible_models": [
            {
                "manufacturer": "Lumens",
                "models": ["PS753"],
                "confidence": "untested",
                "notes": "Original PS753 with PVX110 or later PVX firmware. Check the "
                "version on the camera. PS753 V1 with PWA firmware is outside "
                "this listing.",
            }
        ],
        "protocols": ["lumens_rs155"],
        "transport": "serial",
        "delimiter": "",
        "web_ui": False,
        "help": {
            "overview": "Use RS-232 for camera control. Power, lighting, lens and audio settings "
            "update when the camera answers. Check Unavailable readings before using "
            "saved values. Playback, recording and presentation keys have no independent "
            "status.",
            "setup": "1. On the camera, open Settings > Advanced > Firmware Version. Use the "
            "original PS753 with PVX110 or later PVX firmware for eight preset slots. Check "
            "Auto Erase before using standby.\n\n2. Connect the RS-232 port with a DB9 "
            "female-to-female crossover cable. Wire 2 to 3, 3 to 2 and 5 to 5. Choose a "
            "local serial port or a serial bridge at 9600 baud, 8 data bits, no parity and "
            "1 stop bit.\n\n3. Try Refresh status and Auto tune. Bind Stop zoom or Stop "
            "focus to button release for continuous moves. Use step commands for single "
            "presses.\n\n4. For optional preview, choose Ethernet streaming on the camera "
            "and copy the RTSP URL from its streaming settings. Leave the field blank for "
            "USB video or protected streams.",
            "connection": "If power does not update, check the port, crossover wiring and 9600 8N1. "
            "A container needs access to the serial device or a supported bridge. "
            "Video uses a separate connection.",
        },
        "default_config": {
            "port": "",
            "baudrate": 9600,
            "parity": "N",
            "bytesize": 8,
            "stopbits": 1,
            "poll_interval": 5,
            "rtsp_url": "",
        },
        "config_schema": {
            "port": {
                "type": "string",
                "required": True,
                "label": "Serial port",
                "description": "The port connected to the camera, such as COM3 or "
                "/dev/ttyUSB0.",
            },
            "baudrate": {
                "type": "integer",
                "default": 9600,
                "label": "Baud rate",
                "description": "Use 9600 for the PS753.",
            },
            "poll_interval": {
                "type": "integer",
                "default": 5,
                "min": 0,
                "label": "Poll interval (seconds)",
                "description": "Set to zero to keep only command feedback, "
                "manual refresh and connection checks.",
            },
            "rtsp_url": {
                "type": "string",
                "default": "",
                "label": "RTSP preview URL (optional)",
                "description": "Copy the camera's RTSP stream URL for Video Panel. "
                "Use a plain rtsp:// address without credentials or "
                "query parameters. Leave blank for "
                "password-protected streams.",
            },
        },
        "state_variables": {
            "power": {
                "type": "boolean",
                "label": "Power",
                "cloud_priority": "high",
                "control": True,
            },
            "frozen": {"type": "boolean", "label": "Image frozen", "control": True},
            "lamp": {
                "type": "enum",
                "label": "Lighting",
                "control": True,
                "values": ["Off", "Lamp", "Backlight"],
            },
            "source": {
                "type": "enum",
                "label": "Video source",
                "control": True,
                "values": ["Camera", "HDMI input"],
            },
            "rotation": {
                "type": "enum",
                "label": "Image orientation",
                "control": True,
                "values": [
                    "Normal",
                    "Rotate 180",
                    "Flip",
                    "Mirror",
                    "Rotate 90",
                    "Rotate 270",
                ],
            },
            "picture": {
                "type": "enum",
                "label": "Photo or text",
                "control": True,
                "values": ["Photo", "Text", "Gray"],
            },
            "image_mode": {
                "type": "enum",
                "label": "Image mode",
                "control": True,
                "values": ["Normal", "Film", "Slide", "Microscope"],
            },
            "zoom_limit": {
                "type": "enum",
                "label": "Zoom limit",
                "control": True,
                "values": ["20x", "30x", "40x", "100x", "300x"],
            },
            "audio_source": {
                "type": "enum",
                "label": "Audio source",
                "control": True,
                "values": ["Built-in microphone", "Line input"],
            },
            "zoom_report": {
                "type": "integer",
                "label": "Zoom reply byte",
                "min": 0,
                "max": 255,
                "step": 1,
                "control": False,
                "help": "The camera reports one byte. Positions above 255 "
                "cannot be distinguished reliably. Use Set zoom for "
                "the full 0 to 342 range.",
            },
            "focus": {
                "type": "integer",
                "label": "Focus position",
                "min": 0,
                "max": 536,
                "step": 1,
                "control": True,
            },
            "brightness": {
                "type": "integer",
                "label": "Brightness",
                "min": 0,
                "max": 297,
                "step": 1,
                "control": True,
                "help": "Manual exposure uses 0 to 297. Automatic exposure "
                "uses 0 to 18.",
            },
            "audio_level": {
                "type": "integer",
                "label": "Audio input level",
                "min": 0,
                "max": 10,
                "step": 1,
                "control": True,
            },
            "audio_volume": {
                "type": "integer",
                "label": "Audio output volume",
                "min": 0,
                "max": 31,
                "step": 1,
                "control": True,
            },
            "auto_exposure": {"type": "boolean", "label": "Automatic exposure"},
            "zoom_moving": {"type": "boolean", "label": "Zoom moving"},
            "focus_moving": {"type": "boolean", "label": "Focus moving"},
            "iris_moving": {"type": "boolean", "label": "Iris moving"},
            "feedback_current": {
                "type": "boolean",
                "label": "All readings current",
                "help": "On after all settings have answered while the "
                "camera is on. Check Unavailable readings for "
                "missing feedback.",
            },
            "unavailable": {
                "type": "string",
                "label": "Unavailable readings",
                "help": "The listed values may be out of date. Check the "
                "camera mode and refresh.",
            },
            "last_error": {"type": "string", "label": "Last command error"},
            "preview_url": {"type": "string", "label": "Preview URL"},
            "preview_format": {"type": "string", "label": "Preview format"},
        },
        "commands": {
            "power_on": {
                "label": "Power on",
                "help": "Turn on the camera.",
                "sets": {"power": True},
            },
            "power_off": {
                "label": "Standby",
                "help": "Check Auto Erase first. When enabled, stored pictures are "
                "deleted at shutdown.",
                "sets": {"power": False},
                "confirm": "Put the camera in standby? Auto Erase can delete stored "
                "images.",
            },
            "freeze": {
                "label": "Freeze image",
                "help": "Hold the current image on screen.",
                "sets": {"frozen": True},
            },
            "go_live": {
                "label": "Unfreeze image",
                "help": "Resume live video.",
                "sets": {"frozen": False},
            },
            "set_lamp": {
                "label": "Set lighting",
                "help": "Use the backlight for transparencies.",
                "params": {
                    "lamp": {
                        "type": "enum",
                        "values": ["Off", "Lamp", "Backlight"],
                        "label": "Lighting",
                        "required": True,
                    }
                },
                "sets": {"lamp": "{lamp}"},
            },
            "set_source": {
                "label": "Set video source",
                "params": {
                    "source": {
                        "type": "enum",
                        "values": ["Camera", "HDMI input"],
                        "label": "Video source",
                        "required": True,
                    }
                },
                "sets": {"source": "{source}"},
            },
            "set_rotation": {
                "label": "Set image orientation",
                "help": "Pan, picture in picture and recording may be unavailable "
                "when rotated.",
                "params": {
                    "rotation": {
                        "type": "enum",
                        "values": [
                            "Normal",
                            "Rotate 180",
                            "Flip",
                            "Mirror",
                            "Rotate 90",
                            "Rotate 270",
                        ],
                        "label": "Image orientation",
                        "required": True,
                    }
                },
                "sets": {"rotation": "{rotation}"},
            },
            "set_picture": {
                "label": "Set photo or text",
                "params": {
                    "picture": {
                        "type": "enum",
                        "values": ["Photo", "Text", "Gray"],
                        "label": "Photo or text",
                        "required": True,
                    }
                },
                "sets": {"picture": "{picture}"},
            },
            "set_image_mode": {
                "label": "Set image mode",
                "params": {
                    "image_mode": {
                        "type": "enum",
                        "values": ["Normal", "Film", "Slide", "Microscope"],
                        "label": "Image mode",
                        "required": True,
                    }
                },
                "sets": {"image_mode": "{image_mode}"},
            },
            "set_zoom_limit": {
                "label": "Set zoom limit",
                "help": "Set the maximum magnification, including digital zoom.",
                "params": {
                    "zoom_limit": {
                        "type": "enum",
                        "values": ["20x", "30x", "40x", "100x", "300x"],
                        "label": "Zoom limit",
                        "required": True,
                    }
                },
                "sets": {"zoom_limit": "{zoom_limit}"},
            },
            "set_audio_source": {
                "label": "Set audio source",
                "params": {
                    "audio_source": {
                        "type": "enum",
                        "values": ["Built-in microphone", "Line input"],
                        "label": "Audio source",
                        "required": True,
                    }
                },
                "sets": {"audio_source": "{audio_source}"},
            },
            "auto_tune": {
                "label": "Auto tune",
                "help": "Adjust brightness, focus and color for the page under the "
                "camera.",
            },
            "white_balance": {
                "label": "Auto white balance",
                "help": "Adjust color under the current lighting.",
            },
            "focus_once": {
                "label": "Autofocus",
                "help": "Focus once on the current document.",
            },
            "set_zoom": {
                "label": "Set zoom position",
                "help": "Move to an absolute position.",
                "params": {
                    "position": {
                        "type": "integer",
                        "label": "Zoom position",
                        "min": 0,
                        "max": 342,
                        "required": True,
                    }
                },
            },
            "zoom_stop": {
                "label": "Stop zoom",
                "help": "Stop continuous movement. Use on button release.",
            },
            "set_focus": {
                "label": "Set focus position",
                "help": "Move to an absolute position.",
                "params": {
                    "position": {
                        "type": "integer",
                        "label": "Focus position",
                        "min": 0,
                        "max": 536,
                        "required": True,
                    }
                },
                "sets": {"focus": "{position}"},
            },
            "focus_stop": {
                "label": "Stop focus",
                "help": "Stop continuous movement. Use on button release.",
            },
            "focus_far": {
                "label": "Focus far",
                "help": "Hold to move. Bind Stop focus to release.",
                "params": {
                    "speed": {
                        "type": "integer",
                        "label": "Speed",
                        "min": 0,
                        "max": 7,
                        "required": False,
                        "default": 3,
                    }
                },
            },
            "focus_near": {
                "label": "Focus near",
                "help": "Hold to move. Bind Stop focus to release.",
                "params": {
                    "speed": {
                        "type": "integer",
                        "label": "Speed",
                        "min": 0,
                        "max": 7,
                        "required": False,
                        "default": 3,
                    }
                },
            },
            "zoom_in": {
                "label": "Zoom in",
                "help": "Hold to move. Bind Stop zoom to release.",
                "params": {
                    "speed": {
                        "type": "integer",
                        "label": "Speed",
                        "min": 0,
                        "max": 7,
                        "required": False,
                        "default": 3,
                    }
                },
            },
            "zoom_out": {
                "label": "Zoom out",
                "help": "Hold to move. Bind Stop zoom to release.",
                "params": {
                    "speed": {
                        "type": "integer",
                        "label": "Speed",
                        "min": 0,
                        "max": 7,
                        "required": False,
                        "default": 3,
                    }
                },
            },
            "zoom_step_in": {
                "label": "Zoom in one step",
                "help": "Move once by the selected number of steps.",
                "params": {
                    "step": {
                        "type": "integer",
                        "label": "Step size",
                        "min": 0,
                        "max": 255,
                        "required": False,
                        "default": 1,
                    }
                },
            },
            "zoom_step_out": {
                "label": "Zoom out one step",
                "help": "Move once by the selected number of steps.",
                "params": {
                    "step": {
                        "type": "integer",
                        "label": "Step size",
                        "min": 0,
                        "max": 255,
                        "required": False,
                        "default": 1,
                    }
                },
            },
            "focus_step_up": {
                "label": "Step focus up",
                "help": "Change the focus position by one step.",
            },
            "brightness_up": {
                "label": "Brightness up",
                "help": "Adjust brightness by one step.",
            },
            "focus_step_down": {
                "label": "Step focus down",
                "help": "Change the focus position by one step.",
            },
            "brightness_down": {
                "label": "Brightness down",
                "help": "Adjust brightness by one step.",
            },
            "set_brightness": {
                "label": "Set manual brightness",
                "help": "Turn off automatic exposure.",
                "params": {
                    "level": {
                        "type": "integer",
                        "label": "Manual brightness",
                        "min": 0,
                        "max": 297,
                        "required": True,
                    }
                },
                "sets": {"auto_exposure": False, "brightness": "{level}"},
            },
            "set_auto_brightness": {
                "label": "Set automatic brightness",
                "help": "Turn on automatic exposure and choose the target level.",
                "params": {
                    "level": {
                        "type": "integer",
                        "label": "Automatic brightness",
                        "min": 0,
                        "max": 18,
                        "required": True,
                    }
                },
                "sets": {"auto_exposure": True, "brightness": "{level}"},
            },
            "set_audio_level": {
                "label": "Set audio input level",
                "params": {
                    "level": {
                        "type": "integer",
                        "label": "Audio input level",
                        "min": 0,
                        "max": 10,
                        "required": True,
                    }
                },
                "sets": {"audio_level": "{level}"},
            },
            "set_audio_volume": {
                "label": "Set audio output volume",
                "params": {
                    "level": {
                        "type": "integer",
                        "label": "Audio output volume",
                        "min": 0,
                        "max": 31,
                        "required": True,
                    }
                },
                "sets": {"audio_volume": "{level}"},
            },
            "pan_on": {
                "label": "Enable pan",
                "help": "Check the camera display. This function has no status query.",
            },
            "pan_off": {
                "label": "Disable pan",
                "help": "Check the camera display. This function has no status query.",
            },
            "slide_show_on": {
                "label": "Start slide show",
                "help": "Check the camera display. This function has no status query.",
            },
            "slide_show_off": {
                "label": "Stop slide show",
                "help": "Check the camera display. This function has no status query.",
            },
            "playback": {
                "label": "Show thumbnails",
                "help": "Check the camera display. This function has no status query.",
            },
            "pip": {
                "label": "Picture in picture",
                "help": "Check the camera display. This function has no status query.",
            },
            "set_mask": {
                "label": "Set mask or spotlight",
                "help": "Use the arrow keys to position it. Check the display for the "
                "result.",
                "params": {
                    "mask": {
                        "type": "enum",
                        "values": ["Off", "Mask", "Spotlight"],
                        "label": "Mode",
                        "required": True,
                    }
                },
            },
            "record_toggle": {
                "label": "Record button",
                "help": "Press to start or stop. Insert a USB drive first. Check "
                "the recording indicator on the display.",
            },
            "capture_delete": {
                "label": "Capture or delete",
                "help": "In live view this uses the selected capture mode. In "
                "playback this key can delete a file.",
                "confirm": "Send Capture or Delete? In playback this can delete "
                "the selected file.",
            },
            "menu_key": {
                "label": "Menu navigation",
                "help": "Send one key to the on-screen menu.",
                "params": {
                    "key": {
                        "type": "enum",
                        "values": ["Enter", "Up", "Down", "Left", "Right", "Menu"],
                        "label": "Key",
                        "required": True,
                    }
                },
            },
            "load_preset": {
                "label": "Recall image preset",
                "help": "Recall one of the eight image presets.",
                "params": {
                    "preset": {
                        "type": "integer",
                        "label": "Preset",
                        "min": 1,
                        "max": 8,
                        "required": True,
                    }
                },
            },
            "save_preset": {
                "label": "Save image preset",
                "help": "Store the current image settings in the selected slot.",
                "params": {
                    "preset": {
                        "type": "integer",
                        "label": "Preset",
                        "min": 1,
                        "max": 8,
                        "required": True,
                    }
                },
                "confirm": "Overwrite the selected camera preset?",
            },
            "factory_reset": {
                "label": "Factory reset",
                "help": "Restore camera defaults. Check the settings and network "
                "connection afterward.",
                "confirm": "Restore factory defaults and erase the camera's custom "
                "settings?",
            },
            "refresh": {
                "label": "Refresh status",
                "help": "Read power, then all settings when the camera is on.",
                "query_for": "power",
            },
            "get_power": {"label": "Read power", "query_for": "power"},
            "get_frozen": {"label": "Read freeze status", "query_for": "frozen"},
            "get_lamp": {"label": "Read lighting", "query_for": "lamp"},
            "get_source": {"label": "Read video source", "query_for": "source"},
            "get_rotation": {
                "label": "Read image orientation",
                "query_for": "rotation",
            },
            "get_picture": {"label": "Read photo or text", "query_for": "picture"},
            "get_image_mode": {"label": "Read image mode", "query_for": "image_mode"},
            "get_zoom_limit": {"label": "Read zoom limit", "query_for": "zoom_limit"},
            "get_audio_source": {
                "label": "Read audio source",
                "query_for": "audio_source",
            },
            "get_zoom_report": {
                "label": "Read zoom reply byte",
                "query_for": "zoom_report",
            },
            "get_focus": {"label": "Read focus position", "query_for": "focus"},
            "get_brightness": {"label": "Read brightness", "query_for": "brightness"},
            "get_audio_level": {
                "label": "Read audio input level",
                "query_for": "audio_level",
            },
            "get_audio_volume": {
                "label": "Read audio output volume",
                "query_for": "audio_volume",
            },
            "get_auto_exposure": {
                "label": "Read automatic exposure",
                "query_for": "auto_exposure",
            },
        },
        "device_settings": {
            "audio_source": {
                "type": "enum",
                "label": "Audio source",
                "values": ["Built-in microphone", "Line input"],
                "state_key": "audio_source",
                "setup": False,
                "default": "Built-in microphone",
            },
            "audio_level": {
                "type": "integer",
                "label": "Audio input level",
                "min": 0,
                "max": 10,
                "state_key": "audio_level",
                "setup": False,
                "default": 5,
            },
            "audio_volume": {
                "type": "integer",
                "label": "Audio output volume",
                "min": 0,
                "max": 31,
                "state_key": "audio_volume",
                "setup": False,
                "default": 16,
            },
        },
        "quick_actions": ["auto_tune", "focus_once", "freeze", "go_live"],
        "actions": [
            {"id": "auto_tune"},
            {"id": "focus_once"},
            {"id": "freeze"},
            {"id": "go_live"},
            {"id": "white_balance"},
            {"id": "brightness_up"},
            {"id": "brightness_down"},
            {"id": "refresh"},
        ],
    }

    HEALTH_INTERVAL_S = 25
    HEALTH_TIMEOUT_S = 6
    HEALTH_MAX_FAILURES = 2
    HEALTH_FAULT_MESSAGE = (
        "The PS753 stopped answering. Check the serial cable and power."
    )

    def __init__(self, device_id, config, state, events):
        super().__init__(device_id, config, state, events)
        self._wire = asyncio.Lock()
        self._waiting = None
        self._online = False
        self._tracking = None
        self._missing = set(_ALL)

    def _create_frame_parser(self):
        return CallableFrameParser(_frame)

    def _resolve_delimiter(self):
        return None

    async def _post_connect(self):
        self._online = True
        self._missing = set(_ALL)
        self.set_states(
            {"feedback_current": False, "unavailable": "", "last_error": ""}
        )
        await self._exchange(_STATUS)

    async def _initial_sync(self):
        await self._read(_ALL)

    async def _close_session(self):
        self._online = False
        self.set_states(
            {"feedback_current": False, "preview_url": "", "preview_format": ""}
        )
        if self._waiting:
            future = self._waiting[1]
            if not future.done():
                future.set_exception(ConnectionError("The PS753 disconnected."))
        task, self._tracking = self._tracking, None
        if task and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def on_data_received(self, data):
        if not self._waiting:
            return
        code, future = self._waiting
        if data[1] == code and not future.done():
            future.set_result(data)

    def _lost_reply(self):
        # There is no sequence number. Never replay a key or let a late reply satisfy the next request.
        self._online = False
        self.set_state("feedback_current", False)
        self._force_disconnect(
            "no_response",
            "No PS753 reply. Check power, crossed pins 2 and 3, and 9600 8N1.",
        )

    async def _request(self, packet):
        response = asyncio.get_running_loop().create_future()
        self._waiting = (packet[1], response)
        try:
            await self.transport.send(packet)
            return await asyncio.wait_for(response, 2)
        except TimeoutError as exc:
            self._lost_reply()
            raise ConnectionError(
                "No camera reply. Check the serial port and 9600 8N1."
            ) from exc
        except asyncio.CancelledError:
            if self._online and self.connected:
                self._lost_reply()
            raise
        finally:
            self._waiting = None

    async def _exchange(self, code, *args):
        async with self._wire:
            if not self._online or not self.transport:
                raise ConnectionError("The PS753 is disconnected.")
            packet = _packet(code, *args)
            reply = await self._request(packet)
            try:
                self._apply(packet, reply)
            except CommandRefusedError:
                self._invalid(code)
                raise

    def _invalid(self, code):
        if code in _FIELDS:
            self._missing.add(_FIELDS[code])
            self._freshness()

    def _freshness(self):
        on = self.get_state("power")
        fields = self.DRIVER_INFO["state_variables"]
        names = [fields[k]["label"] for k in sorted(self._missing)] if on else []
        self.set_states(
            {
                "feedback_current": bool(on and not self._missing),
                "unavailable": ", ".join(names),
            }
        )

    def _apply(self, packet, reply):
        _, code, lo, hi, status, _ = reply
        if status & 0x8C:
            raise CommandRefusedError("The camera returned an invalid status byte.")
        self.set_states(
            {
                "iris_moving": bool(status & 64),
                "zoom_moving": bool(status & 32),
                "focus_moving": bool(status & 16),
            }
        )
        if status & 3:
            raise CommandRefusedError(_RESULTS[status & 3])
        if code in _FIELDS:
            self._reading(code, lo, hi)
        elif packet[2:4] != reply[2:4]:
            raise CommandRefusedError(
                "The camera replied with different command values. Refresh status."
            )

    def _reading(self, code, lo, hi):
        key = _FIELDS[code]
        field = self.DRIVER_INFO["state_variables"][key]
        value = _decode(code, lo, hi, field)
        if value is None:
            raise CommandRefusedError(
                f"Check the camera. Its reply for {field['label']} was invalid."
            )
        self.set_state(key, value)
        self._missing.discard(key)
        if code == _STATUS:
            self._power(value)
        self._freshness()

    def _power(self, on):
        if not on:
            self._missing = set(_ALL)
        url = _preview(str(self.config.get("rtsp_url") or "").strip()) if on else ""
        self.set_states({"preview_url": url, "preview_format": "rtsp" if url else ""})

    async def _read(self, keys):
        for key in keys:
            if not self.get_state("power") or "power" in self._missing:
                return
            try:
                await self._exchange(_READ[key])
            except CommandRefusedError:
                # Continue past an unavailable setting. Retain the last reading but flag it as stale.
                continue

    async def _liveness_probe(self):
        try:
            await self._exchange(_STATUS)
        except CommandRefusedError:
            return

    async def poll(self):
        await self._exchange(_STATUS)
        await self._read(_ALL)

    async def _track_lens(self):
        try:
            for _ in range(40):
                await asyncio.sleep(0.25)
                if not self.get_state("power"):
                    return
                await self._read(_LENS)
                if not self.get_state("zoom_moving") and not self.get_state(
                    "focus_moving"
                ):
                    return
        except ConnectionError:
            return

    def _track(self):
        if not self._tracking or self._tracking.done():
            spawn = getattr(self, "spawn_task", asyncio.create_task)
            self._tracking = spawn(self._track_lens())

    async def _after(self, code):
        if code in (0xB1, 0x03, 0xA0):
            await self.poll()
            return
        if code in (0x11, 0x1A):
            self._track()
            return
        await self._read(_AFTER.get(code, ()))
        if code in (0x13, 0x12, 0x1B, 0x1C, 0x22, 0xA3):
            self._track()

    async def _send(self, command, params):
        spec = self.DRIVER_INFO["commands"].get(command)
        if not spec:
            raise CommandRefusedError("Unknown camera command.")
        if command == "refresh":
            await self.poll()
            return
        if command.startswith("get_"):
            await self._exchange(_READ[spec["query_for"]])
            return
        frame = _control(command, params, spec)
        await self._exchange(*frame)
        await self._after(frame[0])

    async def send_command(self, command, params=None):
        try:
            await self._send(command, params or {})
        except (CommandRefusedError, ConnectionError) as exc:
            self.set_state("last_error", str(exc))
            raise
        self.set_state("last_error", "")
        return True

    async def set_device_setting(self, key, value):
        if key not in self.DRIVER_INFO["device_settings"]:
            raise ValueError("Choose a PS753 audio setting.")
        return await self.send_command(
            "set_" + key, {key if key == "audio_source" else "level": value}
        )

"""Lumens PC193 V01 and DC193 document cameras using RS093 over RS-232.

Python matches the six-byte replies on a half-duplex link, decodes the motion
bits alongside the result, and handles version replies whose last data byte
replaces the status byte. There is no subscription. Poll and read back writes.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy

from openavc.drivers.base import BaseDriver
from openavc.transport.frame_parsers import CallableFrameParser

try:
    from openavc.drivers.base import CommandRefusedError
except ImportError:  # OpenAVC before 0.37.1

    class CommandRefusedError(RuntimeError):
        """The camera could not perform the requested operation."""


_STATUS = 0xB7
_VERSIONS = {0x45: "firmware", 0x4D: "slave_version"}
_READS = {
    0x78: "frozen",
    0x50: "lamp",
    0x51: "picture",
    0x60: "zoom",
    0x62: "digital_zoom",
    0x8A: "total_zoom",
    0x64: "focus",
    0x46: "auto_exposure",
    0x89: "brightness",
    0x8B: "menu",
    0xD5: "mic_volume",
    0xD7: "audio_volume",
}
# The camera echoes these choices but has no independent query for them.
_ECHOES = {0x3A: "source", 0xA9: "image_mode", 0xB4: "rotation", 0x27: "mask"}
_SELECT = {**_ECHOES, 0xC1: "lamp", 0xA7: "picture"}
_PICKERS = {"set_" + key: (code, key) for code, key in _SELECT.items()}
_FIXED = {
    "power_on": (0xB1, 1),
    "power_off": (0xB1, 0),
    "freeze": (0x2C, 1),
    "go_live": (0x2C, 0),
    "auto_tune": (0x22, 0),
    "white_balance": (0x22, 1),
    "focus_once": (0xA3, 1),
    "zoom_in": (0x1D, 0),
    "zoom_out": (0x1D, 1),
    "zoom_stop": (0x10, 0),
    "focus_stop": (0x19, 0),
    "auto_exposure": (0x30, 0),
    "brightness_down": (0x39, 0),
    "brightness_up": (0x39, 1),
    "load_preset": (0x03, 0, 0),
    "save_preset": (0x03, 0, 1),
    "capture": (0xB2, 0),
    "record_toggle": (0xB2, 1),
    "playback": (0xB3, 0),
}
_LEVELS = {"set_mic_volume": 0xD4, "set_audio_volume": 0xD6}
_LENS = (0x60, 0x62, 0x8A, 0x64)
_LIGHT = (0x46, 0x89)
_AFTER = {
    0x2C: (0x78,),
    0xC1: (0x50,),
    0xA7: (0x51,),
    0xD4: (0xD5,),
    0xD6: (0xD7,),
    0x30: _LIGHT,
    0x39: _LIGHT,
    0xA0: (0x8B,),
    0x22: _LIGHT + (0x64,),
    0x10: _LENS,
    0x13: _LENS,
    0x19: (0x64,),
    0x1B: (0x64,),
    0xA3: (0x64,),
}


# The two hardware revisions share command bytes. Their combined zoom
# ceilings differ, and each video mode reserves part of the range for
# digital zoom. The serial version response has no reliable model ID.
_DIGITAL = {"XGA": 50, "SXGA": 53, "WXGA": 53, "1080p": 60, "NTSC": 45, "PAL": 45}


def _lens_info(base, config):
    info = deepcopy(base)
    original = config.get("model") == "DC193 (DGC)"
    total = 1261 if original else 924
    focus = 632 if original else 536
    digital = _DIGITAL.get(config.get("output_format"))
    # Without a DIP switch selection, only write positions valid in every
    # mode, but accept any position this camera can report.
    variables = info["state_variables"]
    variables["focus"]["max"] = focus
    variables["zoom"]["max"] = total - (digital or min(_DIGITAL.values()))
    variables["digital_zoom"]["max"] = digital or max(_DIGITAL.values())
    variables["total_zoom"]["max"] = total
    commands = info["commands"]
    commands["set_zoom"]["params"]["position"]["max"] = (
        total - variables["digital_zoom"]["max"]
    )
    commands["set_focus"]["params"]["position"]["max"] = focus
    return info


def _frame(buffer):
    # AF and A0 are legal position bytes. Inspect only the frame boundaries.
    start = buffer.find(b"\xa0")
    if start < 0:
        return None, b""
    data = buffer[start:]
    if len(data) < 6:
        return None, data
    if data[5] != 0xAF:
        return None, data[1:]
    return data[:6], data[6:]


def _packet(code, p1=0, p2=0, p3=0):
    return bytes((0xA0, code, p1, p2, p3, 0xAF))


def _number(params, fields, key):
    field = fields[key]
    raw = str(params.get(key, field.get("default", "")))
    maximum = field["max"]
    if not raw.isascii() or not raw.isdecimal():
        raise CommandRefusedError(f"Enter a whole number from 0 to {maximum}.")
    if len(raw) > 4 or int(raw) > maximum:
        raise CommandRefusedError(f"Choose a value from 0 to {maximum}.")
    return int(raw)


def _choice(params, fields, key):
    try:
        return fields[key]["values"].index(params.get(key))
    except ValueError as exc:
        raise CommandRefusedError(
            f"Choose a listed value for {fields[key]['label']}."
        ) from exc


def _lens_command(command, params, fields):
    if command in ("focus_near", "focus_far"):
        return (0x1A, int(command == "focus_far"), _number(params, fields, "speed"))
    low, high = _number(params, fields, "position").to_bytes(2, "little")
    if command == "set_zoom":
        return (0x13, low, high)
    return (0x1B, low, high, _number(params, fields, "speed"))


def _reading(field, low, high):
    if field["type"] == "boolean":
        return bool(low) if low <= 1 else None
    if field["type"] == "enum":
        values = field["values"]
        return values[low] if low < len(values) else None
    value = low + 256 * high if field["max"] > 255 else low
    return value if value <= field["max"] else None


class LumensPC193Driver(BaseDriver):
    DRIVER_INFO = {
        "id": "lumens_pc193",
        "name": "Lumens PC193 / DC193 Document Camera",
        "manufacturer": "Lumens",
        "category": "camera",
        "version": "1.1.0",
        "author": "OpenAVC",
        "description": "Control Lumens PC193 V01 and DC193 document cameras over RS-232. Frame and "
        "focus a page, freeze the image, select the lights or switch to a computer. "
        "Read back lens position, brightness, sound levels and power.",
        "source_url": "https://www.mylumens.com/Download/DC193_PC193_PS752-RS-232-Command-Set.zip",
        "tags": [
            "document-camera",
            "visualizer",
            "lectern",
            "classroom",
            "education",
            "rs232",
            "pc193",
            "dc193",
            "ladibug",
        ],
        "verified": False,
        "simulated": True,
        "ports": [],
        "min_platform_version": "0.36.0",
        "compatible_models": [
            {
                "manufacturer": "Lumens",
                "models": ["PC193"],
                "confidence": "untested",
                "notes": "For PC193 V01 with DGH firmware. Check Menu > Setting > "
                "Advanced > Firmware Version. Tested in simulation.",
            },
            {
                "manufacturer": "Lumens",
                "models": ["DC193"],
                "confidence": "untested",
                "notes": "Supports DC193 (DGC firmware) and DC193 V01 (DGH firmware). "
                "Select the camera revision and video output to match the lens range. Tested in simulation.",
            },
        ],
        "protocols": ["lumens_rs093"],
        "transport": "serial",
        "delimiter": "",
        "help": {
            "overview": "Connect the document camera through its EXTENDER port. Power and image "
            "settings update after changes and on each poll. Source, orientation, "
            "mask and image mode show the last command the camera accepted.",
            "setup": "1. Check Menu > Setting > Advanced > Firmware Version on the camera. "
            "Choose DC193 for DGC firmware. For DGH firmware, choose DC193 V01 or PC193 V01 "
            "to match the camera label. Match Video output to the DIP switches for the full zoom range.\n\n"
            "2. Use the Lumens DC-A16 adapter on the EXTENDER port. Cross pins 2 and 3 between the "
            "two DB9 connectors and connect pin 5 to pin 5.\n"
            "\n"
            "3. Select the serial port or a supported serial bridge, set to 9600 baud, "
            "8 data bits, no parity and 1 stop bit. USB video is separate.\n"
            "\n"
            "4. Check Power and Ready for commands. Try Auto tune and Freeze image. "
            "Pair each continuous lens button with its Stop command on release.",
            "connection": "If the camera is silent, check power, the adapter, crossover wiring "
            "and 9600 8N1. Direct USB serial adapters are unverified on Windows, "
            "macOS, Linux, Raspberry Pi, Docker and appliance hardware. A "
            "container needs access to the serial device or a serial bridge.",
        },
        "default_config": {
            "port": "",
            "baudrate": 9600,
            "parity": "N",
            "bytesize": 8,
            "stopbits": 1,
            "poll_interval": 5,
            "model": "PC193 V01 (DGH)",
            "output_format": "Unspecified",
        },
        "config_schema": {
            "port": {
                "type": "string",
                "required": True,
                "label": "Serial port",
                "description": "Serial port connected to the Lumens adapter, such "
                "as COM3 or /dev/ttyUSB0.",
            },
            "model": {
                "type": "enum",
                "label": "Camera model and firmware",
                "default": "PC193 V01 (DGH)",
                "values": ["PC193 V01 (DGH)", "DC193 V01 (DGH)", "DC193 (DGC)"],
                "description": "Check the firmware prefix on the camera under Menu > Setting > Advanced. "
                "The original DC193 uses a longer zoom and focus range.",
            },
            "output_format": {
                "type": "enum",
                "label": "Video output",
                "default": "Unspecified",
                "values": [
                    "Unspecified",
                    "XGA",
                    "SXGA",
                    "WXGA",
                    "1080p",
                    "NTSC",
                    "PAL",
                ],
                "description": "Match the camera's DIP switches. This sets the zoom range in OpenAVC. "
                "Leave Unspecified to limit direct moves to positions supported at every resolution.",
            },
            "baudrate": {
                "type": "integer",
                "default": 9600,
                "label": "Baud rate",
                "description": "Use 9600 for both camera models.",
            },
            "poll_interval": {
                "type": "integer",
                "default": 5,
                "min": 0,
                "label": "Poll interval (seconds)",
                "description": "Set to zero to keep only command "
                "feedback, manual refresh and connection "
                "checks.",
            },
        },
        "state_variables": {
            "power": {
                "type": "boolean",
                "label": "Power",
                "control": True,
                "cloud_priority": "high",
            },
            "ready": {
                "type": "boolean",
                "label": "Ready for commands",
                "help": "Wait for this signal before sending image or lens commands.",
            },
            "frozen": {"type": "boolean", "label": "Image frozen", "control": True},
            "lamp": {
                "type": "enum",
                "label": "Lighting",
                "control": True,
                "help": "Choose the arm light, head light, both lights or neither.",
                "values": ["Off", "Both", "Arm", "Head"],
            },
            "picture": {
                "type": "enum",
                "label": "Photo or text",
                "control": True,
                "values": ["Photo", "Text", "Gray"],
            },
            "zoom": {
                "type": "integer",
                "label": "Zoom position",
                "control": True,
                "help": "Optical zoom on the original DC193. V01 cameras include pixel zoom. The limit depends on the video output.",
                "min": 0,
                "max": 1216,
                "step": 1,
            },
            "focus": {
                "type": "integer",
                "label": "Focus position",
                "control": True,
                "min": 0,
                "max": 632,
                "step": 1,
            },
            "digital_zoom": {
                "type": "integer",
                "label": "Digital zoom",
                "help": "Digital portion of the zoom range.",
                "min": 0,
                "max": 60,
                "step": 1,
            },
            "total_zoom": {
                "type": "integer",
                "label": "Combined zoom",
                "help": "Zoom position including digital zoom.",
                "min": 0,
                "max": 1261,
                "step": 1,
            },
            "brightness": {
                "type": "integer",
                "label": "Brightness",
                "control": True,
                "min": 0,
                "max": 105,
                "step": 1,
            },
            "auto_exposure": {
                "type": "boolean",
                "label": "Auto exposure",
                "control": True,
            },
            "mic_volume": {
                "type": "integer",
                "label": "Microphone level",
                "control": True,
                "min": 0,
                "max": 16,
                "step": 1,
            },
            "audio_volume": {
                "type": "integer",
                "label": "Audio output volume",
                "control": True,
                "min": 0,
                "max": 31,
                "step": 1,
            },
            "menu": {
                "type": "boolean",
                "label": "Menu open",
                "help": "The on-screen menu is open.",
            },
            "zoom_moving": {"type": "boolean", "label": "Zoom moving"},
            "focus_moving": {"type": "boolean", "label": "Focus moving"},
            "iris_moving": {"type": "boolean", "label": "Iris moving"},
            "source": {
                "type": "enum",
                "label": "Source",
                "control": True,
                "help": "Last selection acknowledged by the camera. Changes "
                "made locally are not reported.",
                "values": ["Camera", "Computer", "Off"],
            },
            "image_mode": {
                "type": "enum",
                "label": "Image mode",
                "control": True,
                "help": "Last selection acknowledged by the camera. "
                "Changes made locally are not reported.",
                "values": ["Normal", "Slide", "Film", "Microscope"],
            },
            "rotation": {
                "type": "enum",
                "label": "Image orientation",
                "control": True,
                "help": "Last selection acknowledged by the camera. Changes "
                "made locally are not reported.",
                "values": ["Normal", "Rotate 180", "Flip", "Mirror"],
            },
            "mask": {
                "type": "enum",
                "label": "Mask or spotlight",
                "control": True,
                "help": "Last selection acknowledged by the camera. Changes "
                "made locally are not reported.",
                "values": ["Off", "Mask", "Spotlight"],
            },
            "firmware": {
                "type": "string",
                "label": "Master version",
                "help": "Three characters returned by the camera. Check the "
                "full firmware ID in the Advanced menu.",
            },
            "slave_version": {"type": "string", "label": "Secondary version"},
            "last_error": {
                "type": "string",
                "label": "Last control error",
                "help": "The next accepted control clears this message.",
            },
        },
        "commands": {
            "power_on": {
                "label": "Power on",
                "help": "Wait for Ready for commands before using the lens.",
                "sets": {"power": True},
            },
            "power_off": {
                "label": "Power off",
                "help": "Check Auto Erase in the camera settings first. When "
                "enabled, shutdown deletes stored images.",
                "sets": {"power": False},
            },
            "freeze": {
                "label": "Freeze image",
                "help": "Hold the current image while changing pages.",
                "sets": {"frozen": True},
            },
            "go_live": {
                "label": "Unfreeze image",
                "help": "Release the held image.",
                "sets": {"frozen": False},
            },
            "auto_tune": {
                "label": "Auto tune",
                "help": "Adjust brightness, focus and color for the page under "
                "the camera.",
            },
            "focus_once": {
                "label": "Autofocus",
                "help": "Focus once on the current document.",
            },
            "white_balance": {
                "label": "Auto white balance",
                "help": "Adjust color under the current lighting.",
            },
            "zoom_in": {
                "label": "Zoom in",
                "help": "Start zooming with autofocus. Bind Zoom stop to the button "
                "release.",
            },
            "zoom_out": {
                "label": "Zoom out",
                "help": "Start zooming with autofocus. Bind Zoom stop to the "
                "button release.",
            },
            "zoom_stop": {
                "label": "Zoom stop",
                "help": "Stop the current zoom movement.",
            },
            "set_zoom": {
                "label": "Set zoom",
                "help": "Move to a zoom position without autofocus. With Video output unspecified, "
                "the maximum is 1201 for the original DC193 and 864 for V01 cameras.",
                "params": {
                    "position": {
                        "type": "integer",
                        "label": "Position",
                        "required": True,
                        "min": 0,
                        "max": 1216,
                    }
                },
                "sets": {"zoom": "{position}"},
            },
            "focus_near": {
                "label": "Focus near",
                "help": "Start moving the lens. Bind Focus stop to the button release.",
                "params": {
                    "speed": {
                        "type": "integer",
                        "label": "Speed",
                        "required": True,
                        "min": 0,
                        "max": 6,
                        "default": 3,
                    }
                },
            },
            "focus_far": {
                "label": "Focus far",
                "help": "Start moving the lens. Bind Focus stop to the button release.",
                "params": {
                    "speed": {
                        "type": "integer",
                        "label": "Speed",
                        "required": True,
                        "min": 0,
                        "max": 6,
                        "default": 3,
                    }
                },
            },
            "focus_stop": {"label": "Focus stop", "help": "Stop manual focus."},
            "set_focus": {
                "label": "Set focus",
                "help": "Set a focus position up to 632 on the original DC193 or 536 on V01 cameras.",
                "params": {
                    "position": {
                        "type": "integer",
                        "label": "Position",
                        "required": True,
                        "min": 0,
                        "max": 632,
                    },
                    "speed": {
                        "type": "integer",
                        "label": "Speed",
                        "required": True,
                        "min": 0,
                        "max": 6,
                        "default": 3,
                    },
                },
                "sets": {"focus": "{position}"},
            },
            "set_source": {
                "label": "Set source",
                "help": "Switch both outputs between live video and the computer "
                "input, or turn the source off.",
                "params": {
                    "source": {
                        "label": "Source",
                        "type": "enum",
                        "values": ["Camera", "Computer", "Off"],
                        "required": True,
                    }
                },
                "sets": {"source": "{source}"},
            },
            "set_lamp": {
                "label": "Set lighting",
                "help": "Select the lights to use over the document.",
                "params": {
                    "lamp": {
                        "label": "Lighting",
                        "type": "enum",
                        "values": ["Off", "Both", "Arm", "Head"],
                        "required": True,
                    }
                },
                "sets": {"lamp": "{lamp}"},
            },
            "set_picture": {
                "label": "Set photo or text",
                "help": "Use Text for fine print, Photo for color and Gray for "
                "grayscale.",
                "params": {
                    "picture": {
                        "label": "Photo or text",
                        "type": "enum",
                        "values": ["Photo", "Text", "Gray"],
                        "required": True,
                    }
                },
                "sets": {"picture": "{picture}"},
            },
            "set_image_mode": {
                "label": "Set image mode",
                "help": "Choose how to display the object under the lens.",
                "params": {
                    "image_mode": {
                        "label": "Image mode",
                        "type": "enum",
                        "values": ["Normal", "Slide", "Film", "Microscope"],
                        "required": True,
                    }
                },
                "sets": {"image_mode": "{image_mode}"},
            },
            "set_rotation": {
                "label": "Set image orientation",
                "help": "Rotate the picture or flip it vertically or horizontally.",
                "params": {
                    "rotation": {
                        "label": "Image orientation",
                        "type": "enum",
                        "values": ["Normal", "Rotate 180", "Flip", "Mirror"],
                        "required": True,
                    }
                },
                "sets": {"rotation": "{rotation}"},
            },
            "set_mask": {
                "label": "Set mask or spotlight",
                "help": "Cover part of the page or highlight a section.",
                "params": {
                    "mask": {
                        "label": "Mask or spotlight",
                        "type": "enum",
                        "values": ["Off", "Mask", "Spotlight"],
                        "required": True,
                    }
                },
                "sets": {"mask": "{mask}"},
            },
            "set_brightness": {
                "label": "Set brightness",
                "help": "Switch to manual exposure at this brightness.",
                "params": {
                    "level": {
                        "type": "integer",
                        "label": "Brightness",
                        "required": True,
                        "min": 0,
                        "max": 105,
                    }
                },
                "sets": {"brightness": "{level}"},
            },
            "set_mic_volume": {
                "label": "Set microphone level",
                "params": {
                    "level": {
                        "type": "integer",
                        "label": "Microphone level",
                        "required": True,
                        "min": 0,
                        "max": 16,
                    }
                },
                "sets": {"mic_volume": "{level}"},
            },
            "set_audio_volume": {
                "label": "Set audio output volume",
                "params": {
                    "level": {
                        "type": "integer",
                        "label": "Audio output volume",
                        "required": True,
                        "min": 0,
                        "max": 31,
                    }
                },
                "sets": {"audio_volume": "{level}"},
            },
            "brightness_up": {
                "label": "Brightness up",
                "help": "Increase brightness by one step.",
            },
            "brightness_down": {
                "label": "Brightness down",
                "help": "Decrease brightness by one step.",
            },
            "auto_exposure": {
                "label": "Auto exposure",
                "help": "Let the camera adjust brightness automatically.",
                "sets": {"auto_exposure": True},
            },
            "load_preset": {
                "label": "Recall image preset",
                "help": "Recall the saved image settings.",
            },
            "save_preset": {
                "label": "Save image preset",
                "help": "Store the current image settings.",
                "confirm": "Replace the camera's saved image preset?",
            },
            "capture": {
                "label": "Capture image",
                "help": "Send the capture key. The result depends on the capture "
                "mode selected on the camera.",
            },
            "record_toggle": {
                "label": "Record button",
                "help": "Press once to start recording and again to stop. "
                "Insert a USB drive and check the on-screen "
                "indicator. The camera does not report recording "
                "status.",
            },
            "playback": {
                "label": "Show thumbnails",
                "help": "Open the stored images for playback.",
            },
            "menu_key": {
                "label": "Menu navigation",
                "help": "Send a key to the on-screen controls.",
                "params": {
                    "key": {
                        "type": "enum",
                        "label": "Key",
                        "values": ["Enter", "Up", "Down", "Left", "Right", "Menu"],
                        "required": True,
                    }
                },
            },
            "refresh": {
                "label": "Refresh status",
                "help": "Check power, readiness and the current settings available "
                "from the camera.",
                "query_for": "power",
            },
            "read_info": {
                "label": "Read firmware versions",
                "help": "Read the master and secondary version codes while the "
                "camera is on.",
                "query_for": "firmware",
            },
        },
        "device_settings": {
            "mic_volume": {
                "type": "integer",
                "label": "Microphone level",
                "state_key": "mic_volume",
                "min": 0,
                "max": 16,
                "default": 8,
                "setup": False,
            },
            "audio_volume": {
                "type": "integer",
                "label": "Audio output volume",
                "state_key": "audio_volume",
                "min": 0,
                "max": 31,
                "default": 16,
                "setup": False,
            },
        },
        "quick_actions": ["auto_tune", "focus_once", "freeze", "go_live"],
        "actions": [
            {"id": "auto_tune"},
            {"id": "focus_once"},
            {"id": "freeze"},
            {"id": "go_live"},
            {"id": "white_balance"},
            {"id": "auto_exposure"},
            {"id": "brightness_up"},
            {"id": "brightness_down"},
            {"id": "load_preset"},
            {"id": "refresh"},
            {"id": "read_info"},
        ],
    }

    HEALTH_INTERVAL_S = 25
    HEALTH_TIMEOUT_S = 6
    HEALTH_MAX_FAILURES = 2
    HEALTH_FAULT_MESSAGE = (
        "The camera stopped answering. Check the RS-232 adapter and power."
    )

    def __init__(self, device_id, config, state, events):
        super().__init__(device_id, config, state, events)
        self.DRIVER_INFO = _lens_info(type(self).DRIVER_INFO, self.config)
        self._wire = asyncio.Lock()
        self._pending = None
        self._online = False
        self._tracking = None
        self._identified = False

    def _create_frame_parser(self):
        return CallableFrameParser(_frame)

    def _resolve_delimiter(self):
        return None

    async def _post_connect(self):
        self._identified = False
        self._online = True
        await self._exchange(_STATUS)

    async def _initial_sync(self):
        await self._sync()

    async def _close_session(self):
        self._online = False
        if self._pending:
            future = self._pending[1]
            if not future.done():
                future.set_exception(ConnectionError("The camera disconnected."))
        task, self._tracking = self._tracking, None
        if task and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def on_data_received(self, data):
        if not self._pending:
            return
        code, future = self._pending
        if code == data[1] and not future.done():
            future.set_result(data)

    def _lost_reply(self):
        # A late reply carries no sequence number. Use a fresh session before
        # issuing another command, particularly another capture or record key.
        self._online = False
        self._force_disconnect(
            "no_response",
            "No camera reply. Check the EXTENDER adapter, crossed serial cable and 9600 8N1.",
        )

    async def _exchange(self, code, *args):
        async with self._wire:
            if not self._online or not self.transport:
                raise ConnectionError("The camera is disconnected.")
            data = await self._request(code, args)
            self._apply(data)

    async def _request(self, code, args):
        reply = asyncio.get_running_loop().create_future()
        self._pending = (code, reply)
        try:
            await self.transport.send(_packet(code, *args))
            return await asyncio.wait_for(reply, 2)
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
            self._pending = None

    def _apply(self, data):
        _, code, p1, p2, status, _ = data
        if code in _VERSIONS:
            self._version(code, data[2:5])
            return
        self.set_state("iris_moving", bool(status & 0x40))
        self.set_state("zoom_moving", bool(status & 0x20))
        self.set_state("focus_moving", bool(status & 0x10))
        result = status & 3
        if result:
            self._refusal(result)
        if code == _STATUS:
            if p1 > 1 or p2 > 1:
                raise CommandRefusedError("Invalid camera power or readiness reply.")
            self.set_state("ready", bool(p1))
            self.set_state("power", bool(p2))
        else:
            self._value(code, p1, p2)

    def _refusal(self, result):
        messages = {
            1: "The camera rejected the command. Check the value and camera settings.",
            2: "The camera is busy or does not support this command.",
            3: "The camera returned an unknown command status.",
        }
        raise CommandRefusedError(messages[result])

    def _version(self, code, value):
        if not all(32 <= byte <= 126 for byte in value):
            raise CommandRefusedError("The camera did not return a firmware version.")
        self.set_state(_VERSIONS[code], value.decode("ascii"))

    def _value(self, code, p1, p2):
        key = _READS.get(code) or _ECHOES.get(code)
        if not key:
            return
        field = self.DRIVER_INFO["state_variables"][key]
        value = _reading(field, p1, p2)
        if value is None:
            raise CommandRefusedError(
                f"The camera returned an invalid reading for {field['label']}."
            )
        self.set_state(key, value)

    def _ready(self):
        return self.get_state("power") and self.get_state("ready")

    async def _read(self, codes):
        for code in codes:
            if not self._ready():
                return
            try:
                await self._exchange(code)
            except CommandRefusedError:
                # Some settings are unavailable during playback or capture.
                continue

    async def _sync(self):
        if not self._ready():
            self._identified = False
            return
        if not self._identified:
            await self._read(_VERSIONS)
            self._identified = True
        await self._read(_READS)

    async def _liveness_probe(self):
        try:
            await self._exchange(_STATUS)
        except CommandRefusedError:
            # Even a busy reply proves that the serial link is alive.
            return

    async def poll(self):
        await self._exchange(_STATUS)
        await self._sync()

    def _start_tracking(self):
        if self._tracking and not self._tracking.done():
            return
        spawn = getattr(self, "spawn_task", asyncio.create_task)
        self._tracking = spawn(self._track_lens())

    async def _track_lens(self):
        # Queries yield the wire between frames, so a release is never
        # queued behind a whole status sweep. Limit traffic on a stuck lens.
        try:
            for _ in range(40):
                await asyncio.sleep(0.25)
                await self._read(_LENS)
                if not self.get_state("focus_moving") and not self.get_state(
                    "zoom_moving"
                ):
                    return
        except ConnectionError:
            return

    def _control(self, command, params):
        if command in _FIXED:
            return _FIXED[command]
        fields = self.DRIVER_INFO["commands"].get(command, {}).get("params", {})
        if command in _PICKERS:
            code, key = _PICKERS[command]
            return code, _choice(params, fields, key)

        if command == "menu_key":
            return 0xA0, 1 + _choice(params, fields, "key")
        if command == "set_brightness":
            return 0x30, 1, _number(params, fields, "level")
        if command in _LEVELS:
            return _LEVELS[command], _number(params, fields, "level")
        if command in ("set_zoom", "set_focus", "focus_near", "focus_far"):
            return _lens_command(command, params, fields)
        raise CommandRefusedError("Unknown camera command.")

    async def _after(self, code):
        if code == 0xB1:
            await self.poll()
            return
        if code == 0x03:
            await self._read(_READS)
            return
        await self._read(_AFTER.get(code, ()))
        if code in (0x1D, 0x1A, 0x13, 0x1B, 0xA3, 0x22):
            self._start_tracking()

    async def _read_info(self):
        await self._exchange(_STATUS)
        if not self._ready():
            raise CommandRefusedError("Turn the camera on and wait until it is ready.")
        for code in _VERSIONS:
            await self._exchange(code)

    async def _write(self, frame):
        try:
            await self._exchange(*frame)
        except CommandRefusedError as exc:
            self.set_state("last_error", str(exc))
            raise
        self.set_state("last_error", "")
        await self._after(frame[0])

    async def send_command(self, command, params=None):
        if command == "refresh":
            await self.poll()
        elif command == "read_info":
            await self._read_info()
        else:
            await self._write(self._control(command, params or {}))
        return True

    async def set_device_setting(self, key, value):
        if key not in self.DRIVER_INFO["device_settings"]:
            raise ValueError("Choose a microphone or audio output level.")
        return await self.send_command("set_" + key, {"level": value})

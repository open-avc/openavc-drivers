"""Lumens PC193 V01 and DC193 simulator. The loopback stream carries six-byte packets."""

from __future__ import annotations

import asyncio
import time
from copy import deepcopy

from openavc.simulator.tcp_simulator import TCPSimulator

_QUERY = {
    0x46: "auto_exposure",
    0x50: "lamp",
    0x51: "picture",
    0x60: "zoom",
    0x62: "digital_zoom",
    0x64: "focus",
    0x78: "frozen",
    0x89: "brightness",
    0x8A: "total_zoom",
    0x8B: "menu",
    0xD5: "mic_volume",
    0xD7: "audio_volume",
}
_SELECTIONS = {
    "lamp": ("Off", "Both", "Arm", "Head"),
    "picture": ("Photo", "Text", "Gray"),
    "source": ("Camera", "Computer", "Off"),
    "image_mode": ("Normal", "Slide", "Film", "Microscope"),
    "rotation": ("Normal", "Rotate 180", "Flip", "Mirror"),
    "mask": ("Off", "Mask", "Spotlight"),
}
_SELECT = {
    0xC1: "lamp",
    0xA7: "picture",
    0x3A: "source",
    0xA9: "image_mode",
    0xB4: "rotation",
    0x27: "mask",
}
_LENS = {
    0x1D: "zoom",
    0x10: "zoom",
    0x13: "zoom",
    0x19: "focus",
    0x1A: "focus",
    0x1B: "focus",
}
# Position limits at the camera's selected output, in DGH / DGC order.
_ZOOM = {
    "1080p": (864, 1201),
    "XGA": (874, 1211),
    "SXGA": (871, 1208),
    "WXGA": (871, 1208),
    "NTSC": (879, 1216),
    "PAL": (879, 1216),
}
_PRESET = ("picture", "image_mode", "brightness", "auto_exposure", "rotation")


class LumensPC193Simulator(TCPSimulator):
    SIMULATOR_INFO = {
        "driver_id": "lumens_pc193",
        "name": "Lumens PC193 / DC193 Simulator",
        "transport": "tcp",
        "default_port": 0,
        "delimiter": "",
        "push_state": False,
        "initial_state": {
            "power": True,
            "ready": True,
            "frozen": False,
            "lamp": "Off",
            "picture": "Photo",
            "zoom": 0,
            "focus": 125,
            "digital_zoom": 0,
            "total_zoom": 0,
            "brightness": 52,
            "auto_exposure": True,
            "mic_volume": 8,
            "audio_volume": 16,
            "menu": False,
            "zoom_moving": False,
            "focus_moving": False,
            "iris_moving": False,
            "source": "Camera",
            "image_mode": "Normal",
            "rotation": "Normal",
            "mask": "Off",
            "firmware": "117",
            "slave_version": "100",
        },
        "controls": [
            {"type": "toggle", "key": "power", "label": "Power"},
            {"type": "toggle", "key": "ready", "label": "Ready for commands"},
            {"type": "toggle", "key": "frozen", "label": "Image frozen"},
            {
                "type": "select",
                "key": "lamp",
                "label": "Lighting",
                "options": ["Off", "Both", "Arm", "Head"],
            },
            {
                "type": "select",
                "key": "picture",
                "label": "Photo or text",
                "options": ["Photo", "Text", "Gray"],
            },
            {
                "type": "slider",
                "key": "zoom",
                "label": "Zoom position",
                "min": 0,
                "max": 879,
            },
            {
                "type": "slider",
                "key": "focus",
                "label": "Focus position",
                "min": 0,
                "max": 536,
            },
            {
                "type": "slider",
                "key": "digital_zoom",
                "label": "Digital zoom",
                "min": 0,
                "max": 60,
            },
            {
                "type": "slider",
                "key": "brightness",
                "label": "Brightness",
                "min": 0,
                "max": 105,
            },
            {"type": "toggle", "key": "auto_exposure", "label": "Auto exposure"},
            {
                "type": "slider",
                "key": "mic_volume",
                "label": "Microphone level",
                "min": 0,
                "max": 16,
            },
            {
                "type": "slider",
                "key": "audio_volume",
                "label": "Audio output volume",
                "min": 0,
                "max": 31,
            },
            {"type": "toggle", "key": "menu", "label": "Menu open"},
        ],
        "delays": {"command_response": 0.012},
        "error_modes": {
            "no_response": {
                "description": "Stop answering commands",
                "behavior": "no_response",
            },
            "nak": {"description": "Reject control commands", "behavior": "custom"},
            "busy": {
                "description": "Ignore control commands while busy",
                "behavior": "custom",
            },
        },
    }

    def __init__(self, device_id, config=None):
        self._configure_lens(config or {})
        super().__init__(device_id, config)
        self._motion = {}
        self._save_preset()

    def _configure_lens(self, config):
        original = config.get("model") == "DC193 (DGC)"
        output = config.get("output_format")
        # Use the shared direct range for moves if the output was not set.
        zoom = _ZOOM.get(output, _ZOOM["1080p"])[int(original)]
        self._limits = {"zoom": zoom, "focus": 632 if original else 536}
        self._total = 1261 if original else 924
        self._read_limits = {
            **self._limits,
            "zoom": zoom if output in _ZOOM else _ZOOM["PAL"][int(original)],
            "digital_zoom": self._total - zoom,
        }
        self.SIMULATOR_INFO = deepcopy(type(self).SIMULATOR_INFO)
        if original:
            self.SIMULATOR_INFO["initial_state"]["firmware"] = "102"
        for control in self.SIMULATOR_INFO["controls"]:
            key = control["key"]
            if key in self._read_limits:
                control["max"] = self._read_limits[key]

    def set_state(self, key, value):
        if key in self._read_limits and isinstance(value, (int, float)):
            value = min(self._read_limits[key], max(0, value))
        super().set_state(key, value)

    async def _read_messages(self, reader, buffer=None):
        # Read the complete packet even if a position contains the end byte.
        try:
            return [await reader.readexactly(6)]
        except asyncio.IncompleteReadError:
            return None

    def _first_message_len(self, buf):
        return 6 if len(buf) >= 6 else None

    def _save_preset(self):
        self._preset = {k: self.get_state(k) for k in _PRESET}

    def _advance(self):
        for key, (start, when, rate) in list(self._motion.items()):
            maximum = self._limits[key]
            value = start + int((time.monotonic() - when) * rate)
            self.set_state(key, min(max(value, 0), maximum))
            if value < 0 or value > maximum:
                self._stop(key)
        self.set_state(
            "total_zoom",
            min(self._total, self.get_state("zoom") + self.get_state("digital_zoom")),
        )

    def _stop(self, key):
        self._motion.pop(key, None)
        self.set_state(key + "_moving", False)

    def _lens(self, code, p1, p2, p3):
        key = _LENS[code]
        if code in (0x10, 0x19):
            self._stop(key)
            return 0
        if code in (0x13, 0x1B):
            return self._position(key, p1 + 256 * p2, p3)
        return self._start_lens(key, p1, p2)

    def _position(self, key, position, speed):
        if position > self._limits[key] or speed > 6:
            return 1
        self._stop(key)
        self.set_state(key, position)
        return 0

    def _start_lens(self, key, direction, speed):
        if direction > 1 or speed > 6:
            return 1
        rate = (180, -180) if key == "zoom" else (-25 * (speed + 1), 25 * (speed + 1))
        self._motion[key] = (self.get_state(key), time.monotonic(), rate[direction])
        self.set_state(key + "_moving", True)
        return 0

    def _report(self, code, low, high, result=0):
        status = result | (0x20 if self.get_state("zoom_moving") else 0)
        if self.get_state("focus_moving"):
            status |= 0x10
        return bytes((0xA0, code, low, high, status, 0xAF))

    def _read(self, code):
        if code == 0xB7:
            return self._report(
                code, int(self.get_state("ready")), int(self.get_state("power"))
            )
        if code in (0x45, 0x4D):
            key = "firmware" if code == 0x45 else "slave_version"
            return bytes((0xA0, code)) + self.get_state(key).encode("ascii") + b"\xaf"
        key = _QUERY[code]
        value = self.get_state(key)
        if key in _SELECTIONS:
            value = _SELECTIONS[key].index(value)
        return self._report(code, value & 255, value >> 8)

    def _exposure(self, code, p1, p2):
        if p1 > 1 or p2 > 105:
            return 1
        if code == 0x39:
            value = self.get_state("brightness") + (1 if p1 else -1)
            self.set_state("brightness", min(105, max(0, value)))
        elif p1:
            self.set_state("brightness", p2)
        self.set_state("auto_exposure", code == 0x30 and p1 == 0)
        return 0

    def _toggle(self, code, p1):
        key, maximum = {
            0xB1: ("power", 1),
            0x2C: ("frozen", 1),
            0xD4: ("mic_volume", 16),
            0xD6: ("audio_volume", 31),
        }[code]
        if p1 > maximum:
            return 1
        self.set_state(key, bool(p1) if maximum == 1 else p1)
        if code == 0xB1:
            self.set_state("ready", True)
            self._stop("focus")
            self._stop("zoom")
        return 0

    def _preset_action(self, p1, p2):
        if p1 != 0 or p2 not in (0, 1):
            return 2
        if p2:
            self._save_preset()
            return 0
        for key, value in self._preset.items():
            self.set_state(key, value)
        return 0

    def _image(self, code, p1, p2):
        if code == 0x03:
            return self._preset_action(p1, p2)
        if code not in (0x22, 0xA3):
            return 2
        if code == 0x22:
            if p1 == 1:
                return 0
            self.set_state("auto_exposure", True)
            self.set_state("brightness", 52)
        self._stop("focus")
        self.set_state("focus", 230)
        return 0

    def _capture(self, p1):
        if p1 == 0:
            self.set_state("captures", self.get_state("captures", 0) + 1)
        else:
            self.set_state("recording", not self.get_state("recording", False))

    def _media(self, code, p1):
        if code == 0xB2:
            self._capture(p1)
        elif code == 0xB3:
            self.set_state("thumbnails", True)
        else:
            self.set_state("last_key", p1)
            if p1 == 6:
                self.set_state("menu", not self.get_state("menu"))
        return 0

    def _write(self, code, p1, p2, p3):
        if code in _SELECT:
            key = _SELECT[code]
            if p1 >= len(_SELECTIONS[key]):
                return 1
            self.set_state(key, _SELECTIONS[key][p1])
            return 0
        if code in _LENS:
            return self._lens(code, p1, p2, p3)
        if code in (0x30, 0x39):
            return self._exposure(code, p1, p2)
        if code in (0xB1, 0x2C, 0xD4, 0xD6):
            return self._toggle(code, p1)
        if code in (0xB2, 0xB3, 0xA0):
            return self._media(code, p1)
        return self._image(code, p1, p2)

    def _responding(self, code):
        if code in (0xB7, 0xB1):
            return True
        return self.get_state("power") and self.get_state("ready")

    def _result(self, code, p1, p2, p3):
        if "nak" in self.active_errors:
            return 1
        if "busy" in self.active_errors:
            return 2
        return self._write(code, p1, p2, p3)

    def handle_command(self, data):
        if len(data) != 6:
            return None
        if data[0] != 0xA0 or data[-1] != 0xAF:
            return None
        _, code, p1, p2, p3, _ = data
        self._advance()
        if not self._responding(code):
            return self._report(code, p1, p2, 2)
        if code in _QUERY or code in (0x45, 0x4D, 0xB7):
            return self._read(code)

        return self._report(code, p1, p2, self._result(code, p1, p2, p3))

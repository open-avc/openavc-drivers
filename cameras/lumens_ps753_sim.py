"""PS753 six-byte serial exchanges carried over a local simulator socket."""

from __future__ import annotations

import asyncio
import time

from openavc.simulator.tcp_simulator import TCPSimulator

_QUERY = {
    0x50: "lamp",
    0x77: "rotation",
    0x78: "frozen",
    0x79: "source",
    0x7A: "image_mode",
    0x51: "picture",
    0x61: "zoom_limit",
    0x8A: "zoom",
    0x46: "auto_exposure",
    0x89: "brightness",
    0x64: "focus",
    0xD5: "audio_level",
    0xD7: "audio_volume",
    0xD9: "audio_source",
}
_CHOICES = {
    "lamp": {0: "Off", 2: "Lamp", 3: "Backlight"},
    "rotation": dict(
        enumerate(("Normal", "Rotate 180", "Flip", "Mirror", "Rotate 90", "Rotate 270"))
    ),
    "source": {0: "Camera", 1: "HDMI input"},
    "image_mode": dict(enumerate(("Normal", "Film", "Slide", "Microscope"))),
    "picture": {0: "Photo", 1: "Text", 2: "Gray"},
    "zoom_limit": dict(enumerate(("20x", "30x", "40x", "100x", "300x"))),
    "audio_source": {0: "Built-in microphone", 1: "Line input"},
    "mask": {0: "Off", 1: "Mask", 2: "Spotlight"},
}
_SELECT = {
    0xC1: "lamp",
    0xB4: "rotation",
    0x3A: "source",
    0xA9: "image_mode",
    0xA7: "picture",
    0x40: "zoom_limit",
    0xD8: "audio_source",
    0x27: "mask",
}
_FLAGS = {0xB1: "power", 0x2C: "frozen", 0x04: "slide_show", 0x26: "pan"}
_VOLUME = {0xD4: ("audio_level", 10), 0xD6: ("audio_volume", 31)}
_TRACK = {0x11: "zoom", 0x1A: "focus"}
_BOUNDS = {"zoom": 342, "focus": 536}
_PRESET = (
    "picture",
    "image_mode",
    "rotation",
    "auto_exposure",
    "brightness",
    "zoom",
    "focus",
)


class PS753Simulator(TCPSimulator):
    SIMULATOR_INFO = {  # noqa: RUF012 - the catalog reads this literal
        "driver_id": "lumens_ps753",
        "name": "Lumens PS753 Simulator",
        "transport": "tcp",
        "default_port": 0,
        "delimiter": "",
        "push_state": False,
        "initial_state": {
            "power": True,
            "frozen": False,
            "lamp": "Off",
            "rotation": "Normal",
            "source": "Camera",
            "image_mode": "Normal",
            "picture": "Photo",
            "zoom_limit": "30x",
            "zoom": 40,
            "focus": 125,
            "auto_exposure": True,
            "brightness": 9,
            "audio_source": "Built-in microphone",
            "audio_level": 5,
            "audio_volume": 16,
            "pan": False,
            "mask": "Off",
            "pip": False,
            "slide_show": False,
            "recording": False,
            "playback": False,
            "captures": 0,
            "last_key": "",
        },
        "controls": [
            {"key": "power", "label": "Power", "type": "toggle"},
            {"key": "frozen", "label": "Image frozen", "type": "toggle"},
            {
                "key": "lamp",
                "label": "Lighting",
                "type": "select",
                "options": ["Off", "Lamp", "Backlight"],
            },
            {
                "key": "rotation",
                "label": "Image orientation",
                "type": "select",
                "options": [
                    "Normal",
                    "Rotate 180",
                    "Flip",
                    "Mirror",
                    "Rotate 90",
                    "Rotate 270",
                ],
            },
            {
                "key": "source",
                "label": "Video source",
                "type": "select",
                "options": ["Camera", "HDMI input"],
            },
            {
                "key": "image_mode",
                "label": "Image mode",
                "type": "select",
                "options": ["Normal", "Film", "Slide", "Microscope"],
            },
            {
                "key": "picture",
                "label": "Photo or text",
                "type": "select",
                "options": ["Photo", "Text", "Gray"],
            },
            {
                "key": "zoom_limit",
                "label": "Zoom limit",
                "type": "select",
                "options": ["20x", "30x", "40x", "100x", "300x"],
            },
            {
                "key": "zoom",
                "label": "Zoom position",
                "type": "slider",
                "min": 0,
                "max": 342,
            },
            {
                "key": "focus",
                "label": "Focus position",
                "type": "slider",
                "min": 0,
                "max": 536,
            },
            {"key": "auto_exposure", "label": "Automatic exposure", "type": "toggle"},
            {
                "key": "brightness",
                "label": "Brightness",
                "type": "slider",
                "min": 0,
                "max": 297,
            },
            {
                "key": "audio_source",
                "label": "Audio source",
                "type": "select",
                "options": ["Built-in microphone", "Line input"],
            },
            {
                "key": "audio_level",
                "label": "Audio input level",
                "type": "slider",
                "min": 0,
                "max": 10,
            },
            {
                "key": "audio_volume",
                "label": "Audio output volume",
                "type": "slider",
                "min": 0,
                "max": 31,
            },
            {"type": "indicator", "key": "pan", "label": "Pan"},
            {"type": "indicator", "key": "mask", "label": "Mask"},
            {"type": "indicator", "key": "pip", "label": "Pip"},
            {"type": "indicator", "key": "slide_show", "label": "Slide show"},
            {"type": "indicator", "key": "recording", "label": "Recording"},
            {"type": "indicator", "key": "playback", "label": "Playback"},
            {"type": "indicator", "key": "captures", "label": "Captures"},
            {"type": "indicator", "key": "last_key", "label": "Last key"},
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
        super().__init__(device_id, config)
        self._motion = {}
        self._slots = {i: self._settings() for i in range(1, 9)}

    async def _read_messages(self, reader, buffer=None):
        try:
            return [await reader.readexactly(6)]
        except asyncio.IncompleteReadError:
            return None

    def _first_message_len(self, buf):
        return 6 if len(buf) >= 6 else None

    def _settings(self):
        return {k: self.get_state(k) for k in _PRESET}

    def _restore(self, settings):
        self._motion.clear()
        for key, value in settings.items():
            self.set_state(key, value)

    def _preset(self, p1, p2, slot):
        if (p1, p2, slot) == (1, 0, 0):
            self._restore(self.SIMULATOR_INFO["initial_state"])
            self._slots = {i: self._settings() for i in range(1, 9)}
            return 0
        if (p1, p2) not in ((0, 0), (0, 1)) or slot not in self._slots:
            return 1
        if p2:
            self._slots[slot] = self._settings()
        else:
            self._restore(self._slots[slot])
        return 0

    def _advance(self):
        for key, (start, stamp, rate) in list(self._motion.items()):
            value = start + int((time.monotonic() - stamp) * rate)
            self.set_state(key, min(_BOUNDS[key], max(0, value)))
            if value < 0 or value > _BOUNDS[key]:
                self._motion.pop(key)

    def _move(self, key, speed):
        if speed == 0:
            self._motion.pop(key, None)
            return 0
        if not (32 <= speed <= 39 or 48 <= speed <= 55):
            return 1
        rate = (speed % 16 + 1) * (30 if speed < 48 else -30)
        self._motion[key] = (self.get_state(key), time.monotonic(), rate)
        return 0

    def _position(self, key, value):
        if value > _BOUNDS[key]:
            return 1
        self._motion.pop(key, None)
        self.set_state(key, value)
        return 0

    def _step(self, code, direction, size):
        if direction > 1:
            return 1
        key = "focus" if code == 0x1C else "zoom"
        delta = size if key == "zoom" else 1
        pos = self.get_state(key) + (delta if direction else -delta)
        return self._position(key, min(_BOUNDS[key], max(0, pos)))

    def _light(self, code, p1, p2, p3):
        if p1 > 1:
            return 1
        if code == 0x39:
            high = 18 if self.get_state("auto_exposure") else 297
            value = self.get_state("brightness") + (1 if p1 else -1)
            self.set_state("brightness", min(high, max(0, value)))
            return 0
        level = p2 + 256 * p3
        if level > (18 if p1 else 297):
            return 1
        self.set_state("auto_exposure", bool(p1))
        self.set_state("brightness", level)
        return 0

    def _select(self, key, n):
        if n not in _CHOICES[key]:
            return 1
        self.set_state(key, _CHOICES[key][n])
        return 0

    def _flag(self, key, n):
        if n > 1:
            return 1
        if key == "power" and not n:
            self._motion.clear()
            self.set_state("recording", False)
        self.set_state(key, bool(n))
        return 0

    def _tune(self, n):
        if n == 0:
            self._light(0x30, 1, 9, 0)
            self._position("focus", 150)
        return 0 if n <= 1 else 1

    def _key(self, code, n):
        if code == 0xA0:
            if n not in range(1, 7):
                return 1
            self.set_state(
                "last_key", ("Enter", "Up", "Down", "Left", "Right", "Menu")[n - 1]
            )
            return 0
        if code == 0xA3 and n == 1:
            return self._position("focus", 170)
        if code == 0x22:
            return self._tune(n)
        return 2

    def _media(self, code, n):
        if n > 1:
            return 1
        if code == 0xB3:
            self.set_state("playback", not n)
            self.set_state("pip", bool(n))
        elif n:
            self.set_state("recording", not self.get_state("recording"))
        else:
            delta = -1 if self.get_state("playback") else 1
            self.set_state("captures", max(0, self.get_state("captures") + delta))
        return 0

    def _volume(self, code, value):
        key, maximum = _VOLUME[code]
        if value > maximum:
            return 1
        self.set_state(key, value)
        return 0

    def _write(self, code, p1, p2, p3):
        if code in _SELECT:
            return self._select(_SELECT[code], p1)
        if code in _FLAGS:
            return self._flag(_FLAGS[code], p1)
        if code in _VOLUME:
            return self._volume(code, p1)
        if code in (0x30, 0x39):
            return self._light(code, p1, p2, p3)
        if code in (0xB2, 0xB3):
            return self._media(code, p1)
        if code == 0x03:
            return self._preset(p1, p2, p3)
        return self._lens(code, p1, p2)

    def _lens(self, code, p1, p2):
        if code in _TRACK:
            return self._move(_TRACK[code], p1)
        if code in (0x13, 0x1B):
            return self._position("zoom" if code == 0x13 else "focus", p1 + 256 * p2)
        if code in (0x12, 0x1C):
            return self._step(code, p1, p2)
        return self._key(code, p1)

    def _reply(self, code, lo, hi, result=0):
        flags = 32 if "zoom" in self._motion else 0
        if "focus" in self._motion:
            flags |= 16
        return bytes((160, code, lo, hi, result | flags, 175))

    def _read(self, code):
        key = _QUERY[code]
        value = self.get_state(key)
        if key in _CHOICES:
            value = next(n for n, label in _CHOICES[key].items() if label == value)
        if key == "zoom" and value > 255:
            # The return table has no high byte here. Exercise partial feedback
            # without guessing how a physical unit handles an oversized value.
            return self._reply(code, 0, 0, 2)
        return self._reply(code, value % 256, value // 256)

    def _result(self, code, p1, p2, p3):
        if "nak" in self.active_errors:
            return 1
        if "busy" in self.active_errors:
            return 2
        if self.get_state("rotation") != "Normal" and (code, p1) in (
            (0x26, 1),
            (0xB3, 1),
            (0xB2, 1),
        ):
            return 2
        return self._write(code, p1, p2, p3)

    def handle_command(self, data):
        if len(data) != 6 or data[::5] != b"\xa0\xaf":
            return None
        _, code, p1, p2, p3, _ = data
        self._advance()
        if code == 0xB7:
            return self._reply(code, 1, int(self.get_state("power")))
        if code != 0xB1 and not self.get_state("power"):
            return self._reply(code, p1, p2, 2)
        if code in _QUERY:
            return self._read(code)
        return self._reply(code, p1, p2, self._result(code, p1, p2, p3))

"""Datavideo DVIP loopback camera with independent VISCA registers and shot memory."""

from __future__ import annotations

import asyncio
import time
from typing import ClassVar

from openavc.simulator.tcp_simulator import TCPSimulator


def _reply(address, data):
    body = bytes([address]) + data + b"\xff"
    return (len(body) + 2).to_bytes(2, "big") + body


def _digits(n, width=4):
    masked = n % (16**width)
    return bytes(int(x, 16) for x in f"{masked:0{width}x}")


def _number(raw):
    return int("".join(format(n, "x") for n in raw), 16)


def _signed(raw):
    return _number(raw) - (16 ** len(raw) if raw[0] >= 8 else 0)


def _limit(value, low, high):
    return max(low, min(high, value))


class _Names(asyncio.DatagramProtocol):
    def __init__(self, camera):
        self.camera = camera

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        response = self.camera.information(data)
        if response:
            self.transport.sendto(response, addr)


_CAMERA_NAMES = ("PTC-140", "PTC-145", "PTC-280", "PTC-285", "PTC-300", "PTC-305")
_STEPS = {2: 0x42, 3: 0x43, 4: 0x44, 10: 0x4A, 11: 0x4B, 12: 0x4C, 13: 0x4D, 14: 0x4E, 33: 0x51}


class DatavideoPTZSimulator(TCPSimulator):
    SIMULATOR_INFO: ClassVar[dict] = {
        "driver_id": "datavideo_ptz",
        "name": "Datavideo DVIP PTZ Camera Simulator",
        "category": "camera",
        "transport": "tcp",
        "default_port": 5002,
        "initial_state": {
            "model": "PTC-285",
            "power": True,
            "menu": False,
            "focus_auto": True,
            "pan": 0,
            "tilt": 0,
            "zoom": 0,
            "focus": 4096,
            "preset": 0,
            "program": False,
            "preview": False,
            "busy": False,
            "report_model": True,
        },
        "controls": [
            {"key": "model", "type": "indicator", "label": "Camera"},
            {"key": "power", "type": "toggle", "label": "Power"},
            {"key": "menu", "type": "toggle", "label": "Camera menu"},
            {"key": "pan", "type": "slider", "label": "Pan", "min": -32000, "max": 32000, "step": 1},
            {"key": "tilt", "type": "slider", "label": "Tilt", "min": -4200, "max": 25600, "step": 1},
            {"key": "zoom", "type": "slider", "label": "Zoom", "min": 0, "max": 16384, "step": 1},
            {"key": "focus", "type": "slider", "label": "Focus", "min": 0, "max": 65535, "step": 1},
            {"key": "focus_auto", "type": "toggle", "label": "Autofocus"},
            {"key": "preset", "type": "indicator", "label": "Last preset"},
            {"key": "program", "type": "toggle", "label": "Program tally"},
            {"key": "preview", "type": "toggle", "label": "Preview tally"},
            {"key": "busy", "type": "toggle", "label": "Refuse changes"},
            {"key": "report_model", "type": "toggle", "label": "Answer model requests"},
        ],
    }

    def __init__(self, device_id, config=None):
        super().__init__(device_id, config)
        self._delimiter = None
        self._line_mode = False
        self._udp = None
        chosen = self.config.get("model")
        self.set_state("model", chosen if chosen in _CAMERA_NAMES else "PTC-285")
        self._old = self.get_state("model") == "PTC-140"
        self._mode = self.config.get("tally_format", "Two lights")
        self._speed = (24, 20) if self._old else (18, 18)
        self._format = 0 if self._old else 21
        self._one_push = False
        self._range = 2
        self._speeds = {}
        self._shots = {0: (0, 0, 0, 4096), 1: (800, 1000, 2400, 4096)}
        self._motion = {}
        self._last = time.monotonic()
        self._registers = {k: 0 for k in (0x42, 0x43, 0x44, 0x4A, 0x4B, 0x4C, 0x4D, 0x4E, 0x51, 0x49, 0xA2)}
        self._values = {k: 0 for k in (0x2C, 0x35, 0x39, 0x53, 0x54, 0x55, 0x5B, 0x6611)}
        self._values.update({0x33: 3, 0x3E: 3, 0x61: 3, 0x66: 3, 0x608: 2, 0x106: 0, 0x109: 0})

    async def start(self, port):
        await super().start(port)
        try:
            self._udp, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: _Names(self), local_addr=("127.0.0.1", self.port)
            )
        except BaseException:
            await self.stop()
            raise

    async def stop(self):
        if self._udp:
            self._udp.close()
            self._udp = None
        await super().stop()

    def information(self, data):
        if self._silenced:
            return None
        if data == b"\x00\x12\x81\x41GET_MODEL_NAME" and self.get_state("report_model"):
            return b"\x00\x14\x81\x41" + self.get_state("model").encode().ljust(16, b"\0")
        if data == b"\x00\x14\x81\x43GET_PRESET_COUNT":
            return b"\x00\x06\x81\x43\x06\xff"
        if len(data) == 20 and data[:-1] == b"\x00\x14\x81\x44GET_PRESET_NAME":
            return b"\x00\x24\x81\x44" + f"Shot {data[-1]}".encode().ljust(32, b"\0")
        return None

    async def _read_messages(self, reader, buffer=None):
        try:
            head = await reader.readexactly(2)
            size = int.from_bytes(head, "big")
            if not 5 <= size <= 514:
                return None
            return [head + await reader.readexactly(size - 2)]
        except (OSError, EOFError):
            return None

    def _tick(self):
        now = time.monotonic()
        seconds = now - self._last
        self._last = now
        limits = {
            "pan": (-32768, 32767) if self._old else (-42667, 42667),
            "tilt": (-4266, 25600),
            "zoom": (0, 16384),
            "focus": (0, 65535),
        }
        for key, speed in self._motion.items():
            value = self.get_state(key) + round(seconds * speed)
            self.set_state(key, _limit(value, *limits[key]))

    def _position(self):
        tilt = _digits(self.get_state("tilt"))
        if self._old:
            return _digits(self.get_state("pan")) + tilt
        return _digits(self.get_state("pan"), 5) + tilt + _digits(self.get_state("zoom"))

    def _tally(self):
        red, green = self.get_state("program"), self.get_state("preview")
        if self._mode == "Mix":
            return bytes([2 if red else int(green)])
        if self._mode == "Single light":
            return bytes([2 if red else 3])
        return bytes([2 if red else 3, 2 if green else 3])

    def _memory(self):
        slot = self.get_state("preset")
        return bytes([slot]) if self._old or slot < 128 else b"\0" + _digits(slot, 3)

    def _status(self):
        direction = self._values[0x106] + 2 * self._values[0x109]
        return bytes([int(self.get_state("power")), self._format]) + bytes(8) + bytes([direction, self._range])

    def _focus_mode(self):
        if self.get_state("focus_auto"):
            return 2
        return 4 if self._one_push else 3

    def _read(self, b):
        version = b"\x02\x20\x05\x10\x01\x12\x02" if self._old else b"\x00\x0010000100001"
        reports = {
            b"\x04\0": bytes([2 if self.get_state("power") else 3]),
            b"\x06\x06": bytes([2 if self.get_state("menu") else 3]),
            b"\x04\x38": bytes([self._focus_mode()]),
            b"\x04\x47": _digits(self.get_state("zoom")),
            b"\x04\x48": _digits(self.get_state("focus")),
            b"\x04\x3f": self._memory(),
            b"\x06\x11": bytes(self._speed),
            b"\x06\x10": bytes([4 if self._motion else 8, 0]),
            b"\x06\x12": self._position(),
            b"\x00\x02": version,
            b"\x06\x23": bytes([self._format]),
            b"\x7e\x01\x0a": self._tally(),
            b"\x7e\x7e\x70": self._status(),
        }
        if b in reports:
            return reports[b]
        if b.startswith(b"\x7e\x01\x0b") and len(b) == 4:
            return bytes([self._speeds.get(b[3], 8)])
        ident = int.from_bytes(b[1:] if b[0] in (4, 126) else b, "big")
        if ident in self._registers:
            return _digits(self._registers[ident])
        return bytes([self._values[ident]])

    def _preset(self, data):
        action = data[0]
        slot = data[1] if len(data) == 2 else _number(data[1:])
        keys = ("pan", "tilt", "zoom", "focus")
        if action == 0:
            self._shots.pop(slot, None)
        elif action == 1:
            self._shots[slot] = tuple(self.get_state(k) for k in keys)
        else:
            if slot not in self._shots:
                raise ValueError
            self._motion.clear()
            for k, v in zip(keys, self._shots[slot], strict=True):
                self.set_state(k, v)
        self.set_state("preset", slot)

    def _head(self, b):
        for key in ("pan", "tilt"):
            self._motion.pop(key, None)
        if b[1] in (4, 5):
            self.set_state("pan", 0)
            self.set_state("tilt", 0)
        elif b[1] == 1:
            self._drive(b)
        else:
            self._position_head(b)

    def _drive(self, b):
        for key, speed, way in zip(("pan", "tilt"), b[2:4], b[4:6], strict=True):
            if way != 3:
                self._motion[key] = (1 if way == 2 else -1) * speed * 300

    def _position_head(self, b):
        for key, raw in (("pan", b[4:-4]), ("tilt", b[-4:])):
            origin = self.get_state(key) if b[1] == 3 else 0
            self.set_state(key, origin + _signed(raw))

    def _lens(self, b):
        key = "zoom" if b[1] == 7 else "focus"
        if b[2] == 0:
            self._motion.pop(key, None)
        else:
            self._motion[key] = (1 if b[2] < 48 else -1) * ((b[2] & 15) + 1) * 750

    def _set_tally(self, b):
        if len(b) == 6:
            for key, n in zip(("program", "preview"), b[4:], strict=True):
                if n:
                    self.set_state(key, n == 2)
        else:
            self.set_state("program", b[4] == 2)
            self.set_state("preview", b[4] == 1)

    def _speed_change(self, b):
        if b[3] == 125:
            self._speed = (b[4], b[4])
        elif b[3] == 126:
            self._range = b[4]
        else:
            self._speeds[b[3]] = b[4]

    def _adjust(self, k, action):
        reg = _STEPS[k]
        value = self._registers[reg]
        limit = {0x4D: 32, 0x42: 11, 0x51: 15, 0x4E: 14}.get(reg, 255)
        self._registers[reg] = _limit({0: 0, 2: value + 1, 3: value - 1}[action], 0, limit)

    def _camera(self, b):
        op = b[1]
        if op in _STEPS:
            self._adjust(op, b[2])
        elif op in self._registers:
            self._registers[op] = _number(b[2:])
        elif op == 0x3F:
            self._preset(b[2:])
        elif op in (7, 8):
            self._lens(b)
        elif op in (71, 72):
            self._set_lens(b)
        else:
            self._option(b)

    def _set_lens(self, b):
        key = "zoom" if b[1] == 71 else "focus"
        self._motion.pop(key, None)
        self.set_state(key, _number(b[2:6]))
        if len(b) == 10:
            self.set_state("focus", _number(b[6:]))

    def _option(self, b):
        choices = {
            b"\x04\x38": "focus_auto",
            b"\x04\x06\x06": "menu",
            b"\x06\x06": "menu",
            b"\x04\x00": "power",
        }
        if b[:2] == bytes([4, 56]):
            self._one_push = b[2] == 4
        if b[:-1] in choices:
            self.set_state(choices[b[:-1]], b[-1] == 2)
            return
        if b.startswith((b"\x7d\x01", b"\x04\x18", b"\x04\x10", b"\x07\x01")):
            return
        key = int.from_bytes(b[1:-1] if b[0] == 4 else b[:-1], "big")
        if b[0] == 126:
            key = int.from_bytes(b[1:3], "big")
        key = 0x55 if key == 0x23 else key
        if key not in self._values:
            raise KeyError
        self._values[key] = b[-1]

    def _apply(self, b):
        if b[:3] in (bytes([6, 53, 0]), bytes([4, 36, 114])):
            self._format = b[3]
        elif b[:3] == b"\x7e\x01\x0a":
            self._set_tally(b)
        elif b[:3] == b"\x7e\x01\x0b":
            self._speed_change(b)
        elif b.startswith(b"\x05\x5d\x01"):
            self._registers[0xA2] = _number(b[-2:])
        elif b[:2] in (b"\x06\x01", b"\x06\x02", b"\x06\x03", b"\x06\x04", b"\x06\x05"):
            self._head(b)
        elif b[0] == 4:
            self._camera(b)
        else:
            self._option(b)

    def _answer(self, addr, kind, body):
        if kind == 9:
            return _reply(addr, b"\x50" + self._read(body))
        if self.get_state("busy"):
            return _reply(addr, b"\x60\x03")
        if not self.get_state("power") and body[:2] != b"\x04\x00":
            return _reply(addr, b"\x60\x41")
        self._apply(body)
        return _reply(addr, b"\x41") + _reply(addr, b"\x51")

    def handle_command(self, data):
        if len(data) < 7 or data[-1] != 255:
            return None
        if int.from_bytes(data[:2], "big") != len(data):
            return None
        address = int(self.config.get("address", 1))
        if data[2] != 128 + address:
            return None
        self._tick()
        source = 128 + 16 * address
        try:
            return self._answer(source, data[3], data[4:-1])
        except (KeyError, IndexError):
            return _reply(source, b"\x60\x02")
        except ValueError:
            return _reply(source, b"\x60\x41")

"""Newline Q Pro and Q Pro Elite display simulator.

TCP commands end in CF and UDP commands occupy one datagram. Both sockets
share the display state. The simulated standby link stays up for power
queries. A redirected Wake-on-LAN packet restores normal operation.
"""

from __future__ import annotations

from typing import ClassVar

from openavc.simulator.datagram_server import DatagramServerMixin
from openavc.simulator.side_receiver import Server, is_magic_packet, start_on_one_port
from openavc.simulator.tcp_simulator import TCPSimulator

ADDRESS = bytes.fromhex("99 A2 B3 C4 02 FF")
ACK = b"\x7f\x09" + ADDRESS
SNAPSHOT = b"\x7f\x08" + ADDRESS + b"\x0a\x00"
LEVEL_KEYS = {0x17: ("volume", -1), 0x18: ("volume", 1), 0x47: ("brightness", 1), 0x48: ("brightness", -1)}
SOURCE_KEYS = {
    0x0A: "HDMI 1",
    0x52: "HDMI 2",
    0x53: "HDMI 3",
    0x54: "USB-C Front",
    0x55: "USB-C Rear",
    0x56: "DisplayPort",
    0x38: "Internal PC",
    0x1C: "Android",
}
SOURCES = {
    "Android": 0x30,
    "Internal PC": 0x17,
    "DisplayPort": 0x20,
    "USB-C Front": 0,
    "USB-C Rear": 1,
    "HDMI 1": 0x19,
    "HDMI 2": 0x1F,
    "HDMI 3": 0x1E,
}
MODES = ("Standard", "Eco", "Custom", "Auto")
SWITCHES = {0x0B: ("freeze", 0), 0x0D: ("safety_lock", 1), 0x0E: ("backlight", 1), 0x0F: ("mute", 0)}
TOGGLES = {2: "mute", 0x15: "backlight", 0x3B: "freeze"}
REMOTE = {6, 9, 0x13, 0x14, 0x1B, 0x1D, 0x1F, 0x20, 0x2B, 0x2C, 0x2D, 0x2E, 0x2F, 0x40}
FLAGS = {
    (1, 0): ("power", True),
    (1, 1): ("power", False),
    (1, 7): ("whiteboard", True),
    (1, 0x57): ("screen_lock", True),
}


class NewlineQProSimulator(DatagramServerMixin, TCPSimulator):
    SIMULATOR_INFO: ClassVar[dict] = {
        "driver_id": "newline_q_pro",
        "name": "Newline Q Pro and Q Pro Elite",
        "initial_state": {
            "power": True,
            "input": "HDMI 1",
            "mute": False,
            "volume": 35,
            "brightness": 70,
            "backlight": True,
            "display_mode": "Custom",
            "whiteboard": False,
            "screen_lock": False,
            "freeze": False,
            "safety_lock": False,
            "firmware": 32,
            "reverse_elite_feedback": False,
        },
        "controls": [
            {"key": "power", "label": "Power", "type": "toggle"},
            {
                "key": "input",
                "label": "Input",
                "type": "select",
                "options": [
                    "HDMI 1",
                    "HDMI 2",
                    "HDMI 3",
                    "USB-C Front",
                    "USB-C Rear",
                    "DisplayPort",
                    "Internal PC",
                    "Android",
                ],
            },
            {"key": "mute", "label": "Mute", "type": "toggle"},
            {"key": "volume", "label": "Volume", "type": "slider", "min": 0, "max": 100, "step": 1},
            {
                "key": "brightness",
                "label": "Backlight Brightness",
                "type": "slider",
                "min": 1,
                "max": 100,
                "step": 1,
            },
            {"key": "backlight", "label": "Backlight", "type": "toggle"},
            {
                "key": "display_mode",
                "label": "Display Mode",
                "type": "select",
                "options": ["Standard", "Eco", "Custom", "Auto"],
            },
            {"key": "whiteboard", "label": "Whiteboard Active", "type": "toggle"},
            {"key": "screen_lock", "label": "Lock Indicator", "type": "toggle"},
            {"key": "freeze", "label": "Freeze", "type": "toggle"},
            {"key": "safety_lock", "label": "Safety Lock", "type": "toggle"},
            {"key": "reverse_elite_feedback", "label": "Reverse Elite Feedback", "type": "toggle"},
        ],
    }
    CAPACITY_KIND = None  # A stream and a datagram server share this endpoint.

    def __init__(self, device_id: str, config: dict | None = None):
        super().__init__(device_id, config)
        self._delimiter = b"\xcf"
        self._line_mode = False
        if self.config.get("reverse_elite_feedback"):
            self.set_state("reverse_elite_feedback", True)

    async def start(self, port: int) -> None:
        try:
            await start_on_one_port(
                Server(super().start, super().stop),
                Server(self.start_datagram_server, self.stop_datagram_server),
                port,
                lambda: self.port,
            )
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        await self.stop_datagram_server()
        await super().stop()

    async def dispatch_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        if is_magic_packet(data):
            if data[6:] == data[6:12] * 16:
                self.set_state("power", True)
            return
        if data[8:10] != b"\x01\x00":
            await super().dispatch_datagram(data, addr)

    def _readings(self) -> dict[int, int]:
        s = self.state
        reverse = s["reverse_elite_feedback"]
        return {
            0x37: int(s["power"] == reverse),
            0x82: int(s["mute"]),
            0x50: SOURCES[s["input"]],
            0x33: s["volume"],
            0x35: MODES.index(s["display_mode"]),
            0x49: s["brightness"],
            0x81: int(s["backlight"] != reverse),
            0x83: int(s["whiteboard"]),
            0x84: int(s["safety_lock"] if reverse else s["screen_lock"]),
        }

    def _accepts(self, data: bytes) -> bool:
        if len(data) != 11 or data[-1] != 0xCF:
            return False
        group, key = data[8:10]
        marker = 9 if group in SWITCHES else 8
        if data[:8] != bytes((0x7F, marker)) + ADDRESS:
            return False
        return self.state["power"] or (group, key) in {(1, 0), (1, 0x37)}

    def _system_status(self) -> bytes:
        values = bytes(self._readings().values())
        if self.state["reverse_elite_feedback"]:
            values += b"\x01"  # The longer Elite report includes awake status.
        return SNAPSHOT + values + b"\xcf"

    def handle_command(self, data: bytes) -> bytes | None:
        if not self._accepts(data):
            return None
        group, key = data[8:10]
        if (group, key) == (0x0A, 0):
            return self._system_status()
        result = self._execute(group, key)
        if result is None:
            return None
        return ACK + bytes((group, key, result, 0xCF))

    def _execute(self, group: int, key: int) -> int | None:
        if (group, key) in FLAGS:
            self.set_state(*FLAGS[group, key])
            return 1
        if group in SWITCHES and key in (0, 1):
            field, on = SWITCHES[group]
            self.set_state(field, key == on)
            return 1
        if group == 1:
            return self._panel_key(key)
        return self._set_value(group, key)

    def _set_value(self, group: int, key: int) -> int | None:
        if group == 6 and key < len(MODES):
            self._set_mode(key)
            return 1
        limits = {5: ("volume", 0), 9: ("brightness", 1)}
        if group not in limits:
            return None
        name, low = limits[group]
        if low <= key <= 100:
            self.set_state(name, key)
            return 1
        return None

    def _set_mode(self, key: int) -> None:
        self.set_state("display_mode", MODES[key])

    def _step(self, key: int) -> None:
        name, delta = LEVEL_KEYS[key]
        low = 1 if name == "brightness" else 0
        self.set_state(name, max(low, min(100, self.state[name] + delta)))

    def _panel_key(self, key: int) -> int | None:
        if key in SOURCE_KEYS:
            self.set_state("input", SOURCE_KEYS[key])
            self.set_state("whiteboard", False)
        elif key in LEVEL_KEYS:
            self._step(key)
        elif key in TOGGLES:
            name = TOGGLES[key]
            self.set_state(name, not self.state[name])
            return int(self.state[name]) if key == 0x15 else 1
        elif key == 0x3D:
            return self.state["firmware"]
        elif key not in REMOTE:
            return self._readings().get(key)
        return 1

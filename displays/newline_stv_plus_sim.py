"""Newline STV+ display simulator.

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
SOURCE_KEYS = {0x0A: "HDMI 1", 0x52: "HDMI 2", 0x53: "HDMI 3"}
SOURCES = {"HDMI 1": 1, "HDMI 2": 2, "HDMI 3": 3}
EARLIER_SOURCES = {"HDMI 1": 0x19, "HDMI 2": 0x1F, "HDMI 3": 0x1E}
MODES = ("Standard", "Eco", "Custom")
SWITCHES = {0x0E: ("backlight", 1), 0x0F: ("mute", 0)}
TOGGLES = {2: "mute", 0x15: "backlight"}
REMOTE = {6, 9, 0x1B, 0x1C, 0x1D, 0x20, 0x2B, 0x2C, 0x2D, 0x2E, 0x2F}
FLAGS = {
    (1, 0): ("power", True),
    (1, 1): ("power", False),
    (1, 3): ("sleep", False),
    (1, 4): ("sleep", True),
    (0, 13): ("cast", True),
    (1, 13): ("cast", False),
    (0, 15): ("broadcast", True),
    (1, 15): ("broadcast", False),
}


class NewlineSTVPlusSimulator(DatagramServerMixin, TCPSimulator):
    SIMULATOR_INFO: ClassVar[dict] = {
        "driver_id": "newline_stv_plus",
        "name": "Newline STV+",
        "initial_state": {
            "power": True,
            "input": "HDMI 1",
            "mute": False,
            "volume": 35,
            "brightness": 70,
            "backlight": True,
            "display_mode": "Custom",
            "sleep": False,
            "cast": False,
            "broadcast": False,
            "legacy_hdmi": False,
        },
        "controls": [
            {"key": "power", "label": "Power", "type": "toggle"},
            {"key": "input", "label": "Input", "type": "select", "options": ["HDMI 1", "HDMI 2", "HDMI 3"]},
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
                "options": ["Standard", "Eco", "Custom"],
            },
            {"key": "sleep", "label": "Sleep Mode", "type": "toggle"},
            {"key": "cast", "label": "Newline Cast", "type": "toggle"},
            {"key": "broadcast", "label": "Newline Broadcast", "type": "toggle"},
            {"key": "legacy_hdmi", "label": "Earlier HDMI Codes", "type": "toggle"},
        ],
    }
    CAPACITY_KIND = None  # A stream and a datagram server share this endpoint.

    def __init__(self, device_id: str, config: dict | None = None):
        super().__init__(device_id, config)
        self._delimiter = b"\xcf"
        self._line_mode = False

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
        sources = EARLIER_SOURCES if s["legacy_hdmi"] else SOURCES
        return {
            0x37: int(s["power"]),
            0x82: int(s["mute"]),
            0x50: sources[s["input"]],
            0x33: s["volume"],
            0x35: MODES.index(s["display_mode"]),
            0x49: s["brightness"],
            0x81: int(not s["backlight"]),
            0x45: int(not s["sleep"]),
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
        if (group, key) in {(0, 15), (1, 15)}:
            key = 0x1F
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
        if key in (0, 1):
            self.set_state("brightness", 100 if key == 0 else 50)

    def _step(self, key: int) -> None:
        name, delta = LEVEL_KEYS[key]
        low = 1 if name == "brightness" else 0
        self.set_state(name, max(low, min(100, self.state[name] + delta)))

    def _panel_key(self, key: int) -> int | None:
        if key in SOURCE_KEYS:
            self.set_state("input", SOURCE_KEYS[key])
        elif key in LEVEL_KEYS:
            self._step(key)
        elif key in TOGGLES:
            name = TOGGLES[key]
            self.set_state(name, not self.state[name])
            return int(self.state[name]) if key == 0x15 else 1
        elif key not in REMOTE:
            return self._readings().get(key)
        return 1

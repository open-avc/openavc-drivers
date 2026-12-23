"""SMART Board GX Plus V4 serial stream and network wake simulator."""

from __future__ import annotations

import asyncio
import re

from openavc.simulator.datagram_server import DatagramServerMixin
from openavc.simulator.tcp_simulator import TCPSimulator

_FIELDS = {
    "powerstate": "power",
    "input": "input",
    "volume": "volume",
    "brightness": "brightness",
    "mute": "mute",
    "videofreeze": "video_freeze",
    "screenshade": "screen_shade",
}
_INFO = {
    "modelnum": "model",
    "serialnum": "serial_number",
    "fwversion": "firmware",
    "partnum": "part_number",
}
_REPORTS = {v: k for k, v in _FIELDS.items()}

# How many numbers start(0) tries for one that is free on TCP and UDP alike.
_PORT_TRIES = 20


class SmartBoardGXPlusV4Simulator(DatagramServerMixin, TCPSimulator):
    SIMULATOR_INFO = {
        "driver_id": "smart_board_gx_plus_v4",
        "name": "SMART Board GX Plus V4 Simulator",
        "transport": "tcp",
        "default_port": 0,
        "delimiter": "\r",
        "push_state": True,
        "initial_state": {
            "power": "on",
            "input": "hdmi1",
            "volume": 30,
            "mute": False,
            "brightness": 80,
            "video_freeze": False,
            "screen_shade": False,
            "model": "SBID-GX075N-V4",
            "serial_number": "SIM-GX075N-V4",
            "firmware": "SIM-1.0",
            "part_number": "SIM-GX-V4",
        },
        "controls": [
            {
                "type": "select",
                "key": "power",
                "label": "Power",
                "options": ["on", "ready", "powersave"],
                "labels": {"on": "On", "ready": "Ready", "powersave": "Power Save"},
            },
            {
                "type": "select",
                "key": "input",
                "label": "Input",
                "options": [
                    "hdmi1",
                    "hdmi2",
                    "hdmi3",
                    "usbc1",
                    "usbc2",
                    "dp1",
                    "vga1",
                    "ops1",
                    "android",
                ],
                "labels": {
                    "hdmi1": "HDMI 1",
                    "hdmi2": "HDMI 2",
                    "hdmi3": "HDMI 3 (front)",
                    "usbc1": "USB-C 1 (front)",
                    "usbc2": "USB-C 2",
                    "dp1": "DisplayPort",
                    "vga1": "VGA",
                    "ops1": "Slot-in PC (OPS)",
                    "android": "Android",
                },
            },
            {
                "type": "slider",
                "key": "volume",
                "label": "Volume",
                "min": 0,
                "max": 100,
            },
            {"type": "toggle", "key": "mute", "label": "Mute"},
            {
                "type": "slider",
                "key": "brightness",
                "label": "Brightness",
                "min": 0,
                "max": 100,
            },
            {"type": "toggle", "key": "video_freeze", "label": "Freeze"},
            {"type": "toggle", "key": "screen_shade", "label": "Screen Shade"},
        ],
        "delays": {"command_response": 0.015},
        "error_modes": {
            "no_response": {
                "description": "Stop answering serial commands",
                "behavior": "no_response",
            },
            "reject_command": {
                "description": "Reject control commands",
                "behavior": "custom",
            },
        },
    }

    CAPACITY_KIND = None  # One stream for serial and a datagram listener for wake.

    def __init__(self, device_id: str, config: dict | None = None):
        super().__init__(device_id, config)
        # A bare carriage return is a request for the prompt, not an empty line.
        self._line_mode = False
        self._reports = set()
        model = self.config.get("model")
        if model in ("SBID-GX065N-V4", "SBID-GX075N-V4", "SBID-GX086N-V4"):
            self.set_state("model", model)
            self.set_state("serial_number", model.replace("SBID-", "SIM-"))

    async def start(self, port: int) -> None:
        """Both servers on one number, or neither. For port 0 a number that is
        taken on either protocol is passed over for another."""
        for tries_left in reversed(range(_PORT_TRIES)):
            try:
                await super().start(port)
                if self.config.get("mac_address"):
                    await self.start_datagram_server(self.port)
                return
            except OSError:
                await self.stop()
                if port or not tries_left:
                    raise

    async def stop(self) -> None:
        await self.stop_datagram_server()
        for task in self._reports:
            task.cancel()
        await asyncio.gather(*self._reports, return_exceptions=True)
        await super().stop()

    async def dispatch_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        mac = re.sub("[^0-9a-fA-F]", "", str(self.config.get("mac_address", "")))
        if len(mac) == 12 and data == b"\xff" * 6 + bytes.fromhex(mac) * 16:
            self.set_state("power", "on")

    def set_state(self, key, value):
        old = self.get_state(key)
        super().set_state(key, value)
        if key not in _REPORTS or not self._running:
            return
        if old != self.get_state(key):
            report = self._response(_REPORTS[key], key)
            task = asyncio.create_task(self.push(f"\r\n#{report}\r\n".encode("ascii")))
            self._reports.add(task)
            task.add_done_callback(self._reports.discard)

    def _response(self, name, key):
        value = self.get_state(key)
        if isinstance(value, bool):
            value = "on" if value else "off"
        return f"{name}={value}"

    def handle_command(self, data: bytes) -> bytes:
        line = "".join(data.decode("ascii", "replace").lower().split())
        if not line:
            return b">"
        response = self._execute(line) or f"invalid cmd: {line}"
        return f"\r\n{response}\r\n>".encode("ascii", "replace")

    def _execute(self, line):
        if line.startswith("get"):
            name = line[3:]
            key = _FIELDS.get(name) or _INFO.get(name)
            return self._response(name, key) if key else None
        match = re.fullmatch(r"set([a-z]+)([=+-])([a-z0-9]+)", line)
        if not match or "reject_command" in self.active_errors:
            return None
        name, operator, raw = match.groups()
        key = _FIELDS.get(name)
        if not key or not self._enabled(key):
            return None
        value = self._setting(key, operator, raw)
        if value is None:
            return None
        # Serial writes get one solicited reply. Only external changes get # reports.
        super().set_state(key, value)
        return self._response(name, key)

    def _enabled(self, key):
        power = self.get_state("power")
        return power == "on" or (key == "power" and power == "ready")

    def _setting(self, key, operator, raw):
        if key in ("brightness", "volume"):
            return _level(self.get_state(key), operator, raw)
        if operator != "=":
            return None
        if key == "input":
            raw = {"typec1": "usbc1", "typec2": "usbc2"}.get(raw, raw)
        if key in ("input", "power"):
            options = next(
                control["options"]
                for control in self.SIMULATOR_INFO["controls"]
                if control["key"] == key
            )
            return raw if raw in options else None
        return {"on": True, "off": False}.get(raw)


def _level(current, operator, raw):
    if not re.fullmatch(r"[0-9]{1,3}", raw) or int(raw) > 100:
        return None
    amount = int(raw)
    if operator == "=":
        return amount
    return min(100, current + amount) if operator == "+" else max(0, current - amount)

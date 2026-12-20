"""Newline STV+ display control over TCP, UDP and RS-232.

Python preserves binary query keys (including 81, 82 and 83 hex) that collide
when decoded as UTF-8, and pairs each return with its request. The panel
answers queries without pushing changes. Poll for local adjustments and
read each changed value after its write. A write acknowledgement alone
does not establish what is on screen.
"""

from __future__ import annotations

import asyncio
from typing import Any, ClassVar

from openavc.drivers.base import BaseDriver, CommandRefusedError, UnknownCommandError
from openavc.transport.frame_parsers import CallableFrameParser

INPUT_KEYS = {
    "HDMI 1": 0x0A,
    "HDMI 2": 0x52,
    "HDMI 3": 0x53,
}
INPUT_NAMES = {
    0x19: "HDMI 1",
    0x1F: "HDMI 2",
    0x1E: "HDMI 3",
    0x01: "HDMI 1",
    0x02: "HDMI 2",
    0x03: "HDMI 3",
}
MODES = ["Standard", "Eco", "Custom"]
QUERIES = {
    "power": 0x37,
    "input": 0x50,
    "volume": 0x33,
    "mute": 0x82,
    "backlight": 0x81,
    "brightness": 0x49,
    "display_mode": 0x35,
    "sleep": 0x45,
}
TRUE_CODES = {"power": 1, "mute": 1, "backlight": 0, "sleep": 0}
KEYS = {
    "power_on": (0x01, 0x00),
    "power_off": (0x01, 0x01),
    "sleep_on": (0x01, 0x04),
    "sleep_off": (0x01, 0x03),
    "volume_up": (0x01, 0x18),
    "volume_down": (0x01, 0x17),
    "mute_on": (0x0F, 0x00),
    "mute_off": (0x0F, 0x01),
    "mute_toggle": (0x01, 0x02),
    "backlight_on": (0x0E, 0x01),
    "backlight_off": (0x0E, 0x00),
    "backlight_toggle": (0x01, 0x15),
    "brightness_up": (0x01, 0x47),
    "brightness_down": (0x01, 0x48),
    "cast_open": (0x00, 0x0D),
    "cast_close": (0x01, 0x0D),
    "broadcast_open": (0x00, 0x0F),
    "broadcast_close": (0x01, 0x0F),
    "input_menu": (0x01, 0x06),
    "show_status": (0x01, 0x09),
    "menu": (0x01, 0x1B),
    "settings": (0x01, 0x20),
    "home": (0x01, 0x1C),
    "back": (0x01, 0x1D),
    "ok": (0x01, 0x2B),
    "left": (0x01, 0x2C),
    "right": (0x01, 0x2D),
    "up": (0x01, 0x2E),
    "down": (0x01, 0x2F),
}
READ_BACK = {
    "power_on": ["power"],
    "power_off": ["power"],
    "sleep_on": ["sleep"],
    "sleep_off": ["sleep"],
    "set_input": ["input"],
    "set_volume": ["volume", "mute"],
    "volume_up": ["volume", "mute"],
    "volume_down": ["volume", "mute"],
    "mute_on": ["mute"],
    "mute_off": ["mute"],
    "mute_toggle": ["mute"],
    "backlight_on": ["backlight"],
    "backlight_off": ["backlight"],
    "backlight_toggle": ["backlight"],
    "set_display_mode": ["display_mode", "brightness"],
    "set_brightness": ["brightness", "display_mode"],
    "brightness_up": ["brightness", "display_mode"],
    "brightness_down": ["brightness", "display_mode"],
}


HEADER = bytes.fromhex("99 A2 B3 C4 02 FF")
REPLY = b"\x7f\x09" + HEADER
LEVELS = {"set_volume": (5, 0), "set_brightness": (9, 1)}


def parse_reply(buffer: bytes) -> tuple[bytes | None, bytes]:
    """Recover after a broken frame and keep a split header for the next read."""
    start = buffer.find(REPLY)
    if start < 0:
        return None, buffer[-7:]
    frame = buffer[start:]
    if len(frame) < 12:
        return None, frame
    if frame[11] != 0xCF:
        return None, frame[1:]
    return frame[:12], frame[12:]


def request(group: int, key: int) -> bytes:
    # Discrete switches use 09 even though the request is still eleven bytes.
    marker = 9 if group in (0x0B, 0x0D, 0x0E, 0x0F) else 8
    return bytes((0x7F, marker)) + HEADER + bytes((group, key, 0xCF))


def level(value: Any, low: int) -> int:
    text = str(value).strip()
    if not text.isdecimal() or len(text) > 3:
        raise ValueError("Enter a whole number.")
    if not low <= int(text) <= 100:
        raise ValueError(f"Enter a whole number from {low} to 100.")
    return int(text)


def write_code(command: str, params: dict[str, Any]) -> tuple[int, int]:
    if command in LEVELS:
        group, low = LEVELS[command]
        return group, level(params.get("level"), low)
    if command == "set_input":
        choice = params.get("input")
        if choice not in INPUT_KEYS:
            raise ValueError("Choose an input on this display.")
        return 1, INPUT_KEYS[choice]
    if command == "set_display_mode":
        return 6, MODES.index(params.get("mode"))
    if command not in KEYS:
        raise UnknownCommandError(f"Unknown display command '{command}'.")
    return KEYS[command]


class NewlineSTVPlusDriver(BaseDriver):
    DRIVER_INFO: ClassVar[dict] = {
        "id": "newline_stv_plus",
        "name": "Newline STV+",
        "manufacturer": "Newline",
        "category": "display",
        "version": "1.0.0",
        "author": "OpenAVC",
        "description": "Controls Newline STV+ commercial displays. Switch between three HDMI inputs, open "
        "Newline Cast or Broadcast and control sleep separately from power. Adjust volume, "
        "mute, picture mode and backlight over TCP, UDP or RS-232.",
        "source_url": "https://newlineinteractive.sharepoint.com/:b:/s/HelpDesk-Public/IQAaSLBGWfmUR7sg4nieOv58AQfn-v0umT9YeFK_iBMDTy8?e=Ii0szp",
        "tags": ["display", "newline", "rs232", "wake-on-lan", "signage", "stv-plus"],
        "verified": False,
        "simulated": True,
        "ports": [6688],
        "min_platform_version": "0.41.0",
        "transport": "tcp",
        "transports": ["tcp", "udp", "serial"],
        "compatible_models": [
            {
                "manufacturer": "Newline",
                "models": [
                    "STV-4324-PLUS",
                    "STV-5524-PLUS",
                    "STV-6524-PLUS",
                    "STV-7524-PLUS",
                    "STV-8524-PLUS",
                    "STV-9824-PLUS",
                ],
                "confidence": "untested",
                "notes": "STV+ with HDMI 1, 2 and 3. Accepts both sets of HDMI status codes.",
            }
        ],
        "help": {
            "overview": "Controls Newline STV+ commercial displays. Switch between three HDMI inputs, "
            "open Newline Cast or Broadcast and control sleep separately from power. Adjust "
            "volume, mute, picture mode and backlight over TCP, UDP or RS-232. The display "
            "reports changes when queried. OpenAVC checks every 15 seconds by default.",
            "setup": "In Settings > System > Power & Energy > Power, enable IP Control or RS232. For "
            "TCP or UDP use the display’s IP address and port 6688. For network power on, "
            "connect Ethernet, enable Wake on LAN and enter the wired MAC address. Allow UDP "
            "port 9 on the display subnet. For RS-232 select the serial port and use 19200 "
            "baud, 8 data bits, no parity and one stop bit. Cross transmit and receive and "
            "connect ground.",
            "connection": "Turn the display on at the front panel before testing. OpenAVC checks the "
            "power reply. If Power On fails over the network, check the MAC address and "
            "whether broadcasts reach the display. Use Backlight Off to blank the picture "
            "while the display stays on.",
        },
        "discovery": {
            "tcp_probe": {
                "port": 6688,
                "send_hex": "7F0899A2B3C402FF0A00CF",
                "expect_regex": "\\x7f\\x08\\x99\\xa2\\xb3\\xc4\\x02\\xff\\x0a\\x00[\\x00\\x01]{2}[\\x01-\\x03\\x19\\x1e\\x1f][\\x00-\\x64][\\x00-\\x02][\\x01-\\x64][\\x00\\x01]{2}\\xcf",
                "timeout_ms": 1800,
            }
        },
        "default_config": {
            "host": "",
            "port": 6688,
            "baudrate": 19200,
            "bytesize": 8,
            "parity": "N",
            "stopbits": 1,
            "poll_interval": 15,
            "inter_command_delay": 0.05,
            "mac_address": "",
        },
        "config_schema": {
            "host": {
                "type": "string",
                "required": True,
                "label": "IP Address",
                "description": "Use the display’s own address for TCP or UDP.",
            },
            "port": {
                "type": "integer",
                "label": "Network Port",
                "default": 6688,
                "description": "TCP or UDP control port.",
            },
            "baudrate": {
                "type": "integer",
                "label": "Baud Rate",
                "default": 19200,
                "description": "Match the display’s serial port.",
            },
            "mac_address": {
                "type": "string",
                "label": "Wired MAC Address",
                "default": "",
                "description": "Required for network power on, including while "
                "offline. Enter the display’s Ethernet address, "
                "such as 02:00:5E:00:53:01. Leave blank for serial "
                "control.",
            },
            "poll_interval": {
                "type": "integer",
                "label": "Poll Interval (seconds)",
                "default": 15,
                "min": 5,
                "description": "How often to check for changes made at the display.",
            },
        },
        "state_variables": {
            "power": {
                "type": "boolean",
                "label": "Power",
                "help": "Last reported display power. A network connection may close "
                "before the display reports off.",
                "control": True,
            },
            "input": {
                "type": "enum",
                "label": "Input",
                "help": "Source selected on the display.",
                "values": ["HDMI 1", "HDMI 2", "HDMI 3", "Other"],
                "control": True,
            },
            "volume": {
                "type": "integer",
                "label": "Volume",
                "help": "Speaker volume from 0 to 100.",
                "min": 0,
                "max": 100,
                "step": 1,
                "control": True,
            },
            "mute": {"type": "boolean", "label": "Mute", "help": "The speakers are muted.", "control": True},
            "backlight": {
                "type": "boolean",
                "label": "Backlight",
                "help": "The backlight is on. The display can keep running with the backlight off.",
                "control": True,
            },
            "brightness": {
                "type": "integer",
                "label": "Backlight Brightness",
                "help": "Backlight level from 1 to 100.",
                "min": 1,
                "max": 100,
                "step": 1,
                "control": True,
            },
            "display_mode": {
                "type": "enum",
                "label": "Display Mode",
                "help": "Current picture preset.",
                "values": ["Standard", "Eco", "Custom"],
                "control": True,
            },
            "sleep": {
                "type": "boolean",
                "label": "Sleep Mode",
                "help": "The display is asleep. Use Exit Sleep to resume.",
                "control": True,
            },
        },
        "commands": {
            "refresh": {
                "label": "Refresh Status",
                "help": "Read the current display settings without changing them.",
                "params": {},
            },
            "power_on": {
                "label": "Power On",
                "help": "Wake the display using its wired MAC address over the network, or "
                "send Power On over serial.",
                "params": {},
                "available_offline": True,
                "sets": {"power": True},
            },
            "power_off": {
                "label": "Power Off",
                "help": "Turn off the display. Network control may disconnect until the next wake.",
                "params": {},
                "sets": {"power": False},
            },
            "sleep_on": {
                "label": "Enter Sleep",
                "help": "Put the display into sleep mode.",
                "params": {},
                "sets": {"sleep": True},
            },
            "sleep_off": {
                "label": "Exit Sleep",
                "help": "Bring the display out of sleep mode.",
                "params": {},
                "sets": {"sleep": False},
            },
            "set_input": {
                "label": "Set Input",
                "help": "Switch to the selected source.",
                "params": {
                    "input": {
                        "type": "enum",
                        "values": ["HDMI 1", "HDMI 2", "HDMI 3"],
                        "label": "Input",
                        "required": True,
                    }
                },
                "sets": {"input": "{input}"},
            },
            "set_volume": {
                "label": "Set Volume",
                "help": "Set the speaker level from 0 to 100.",
                "params": {
                    "level": {"type": "integer", "min": 0, "max": 100, "label": "Volume", "required": True}
                },
                "sets": {"volume": "{level}"},
            },
            "volume_up": {"label": "Volume Up", "help": "Raise the speaker volume one step.", "params": {}},
            "volume_down": {
                "label": "Volume Down",
                "help": "Lower the speaker volume one step.",
                "params": {},
            },
            "mute_on": {
                "label": "Mute On",
                "help": "Silence the speakers.",
                "params": {},
                "sets": {"mute": True},
            },
            "mute_off": {
                "label": "Mute Off",
                "help": "Restore speaker audio.",
                "params": {},
                "sets": {"mute": False},
            },
            "mute_toggle": {
                "label": "Toggle Mute",
                "help": "Switch speaker audio between muted and unmuted.",
                "params": {},
            },
            "backlight_on": {
                "label": "Backlight On",
                "help": "Light the screen.",
                "params": {},
                "sets": {"backlight": True},
            },
            "backlight_off": {
                "label": "Backlight Off",
                "help": "Blank the picture while keeping the display powered.",
                "params": {},
                "sets": {"backlight": False},
            },
            "backlight_toggle": {
                "label": "Toggle Backlight",
                "help": "Switch the backlight on or off.",
                "params": {},
            },
            "set_display_mode": {
                "label": "Set Display Mode",
                "help": "Apply a picture preset. The backlight level can change with the preset.",
                "params": {
                    "mode": {
                        "type": "enum",
                        "values": ["Standard", "Eco", "Custom"],
                        "label": "Display Mode",
                        "required": True,
                    }
                },
                "sets": {"display_mode": "{mode}"},
            },
            "set_brightness": {
                "label": "Set Backlight Brightness",
                "help": "Set the backlight level from 1 to 100.",
                "params": {
                    "level": {
                        "type": "integer",
                        "min": 1,
                        "max": 100,
                        "label": "Backlight Brightness",
                        "required": True,
                    }
                },
                "sets": {"brightness": "{level}"},
            },
            "brightness_up": {
                "label": "Brightness Up",
                "help": "Raise the backlight one step.",
                "params": {},
            },
            "brightness_down": {
                "label": "Brightness Down",
                "help": "Lower the backlight one step.",
                "params": {},
            },
            "cast_open": {
                "label": "Open Newline Cast",
                "help": "Open Newline Cast on the display.",
                "params": {},
            },
            "cast_close": {
                "label": "Close Newline Cast",
                "help": "Close Newline Cast on the display.",
                "params": {},
            },
            "broadcast_open": {
                "label": "Open Newline Broadcast",
                "help": "Open Newline Broadcast on the display.",
                "params": {},
            },
            "broadcast_close": {
                "label": "Close Newline Broadcast",
                "help": "Close Newline Broadcast on the display.",
                "params": {},
            },
            "input_menu": {"label": "Input Menu", "help": "Show the source picker.", "params": {}},
            "show_status": {
                "label": "Show Status",
                "help": "Show status information on the display.",
                "params": {},
            },
            "menu": {"label": "Menu", "help": "Show the on-screen menu.", "params": {}},
            "settings": {"label": "Settings", "help": "Open the display settings.", "params": {}},
            "home": {"label": "Home", "help": "Show the home screen.", "params": {}},
            "back": {"label": "Back", "help": "Return to the previous screen.", "params": {}},
            "ok": {"label": "OK", "help": "Accept the highlighted item.", "params": {}},
            "left": {"label": "Left", "help": "Move the selection left.", "params": {}},
            "right": {"label": "Right", "help": "Move the selection right.", "params": {}},
            "up": {"label": "Up", "help": "Move the selection up.", "params": {}},
            "down": {"label": "Down", "help": "Move the selection down.", "params": {}},
        },
        "device_settings": {
            "display_mode": {
                "type": "enum",
                "label": "Display Mode",
                "help": "Current picture preset.",
                "values": ["Standard", "Eco", "Custom"],
                "state_key": "display_mode",
                "default": "Standard",
                "setup": False,
            },
            "brightness": {
                "type": "integer",
                "label": "Backlight Brightness",
                "help": "Backlight level from 1 to 100.",
                "min": 1,
                "max": 100,
                "state_key": "brightness",
                "default": 50,
                "setup": False,
            },
        },
        "quick_actions": [
            "power_on",
            "power_off",
            "set_input",
            "set_volume",
            "mute_on",
            "mute_off",
            "backlight_off",
            "backlight_on",
        ],
        "protocols": ["newline_rs232_ip"],
    }

    def __init__(self, device_id: str, config: dict, state: Any, events: Any):
        super().__init__(device_id, config, state, events)
        # A serial port can be carried over TCP by a bridge or redirected
        # to the simulator after construction. It still takes a serial wake.
        self._serial_control = self._effective_transport() == "serial" or bool(config.get("bridge"))
        self._exchange_lock = asyncio.Lock()
        self._waiting: dict[tuple[int, int], asyncio.Future[int]] = {}
        self._true_codes = TRUE_CODES.copy()

    def _create_frame_parser(self) -> CallableFrameParser:
        return CallableFrameParser(parse_reply)

    def _resolve_delimiter(self) -> None:
        return None

    async def _exchange(self, group: int, key: int) -> int:
        async with self._exchange_lock:
            if not self.transport or not self.transport.connected:
                raise ConnectionError("Connect the display first.")
            reply = asyncio.get_running_loop().create_future()
            self._waiting[group, key] = reply
            # Broadcast open and close can report 1F in place of 0F.
            if group in (0, 1) and key == 0x0F:
                self._waiting[group, 0x1F] = reply
            try:
                await self.transport.send(request(group, key))
                return await asyncio.wait_for(reply, 1.5)
            finally:
                self._waiting.clear()

    async def on_data_received(self, data: bytes) -> None:
        # UDP delivers a whole datagram without the stream parser.
        if len(data) != 12:
            return
        if not data.startswith(REPLY) or data[-1] != 0xCF:
            return
        reply = self._waiting.get((data[8], data[9]))
        if reply is not None and not reply.done():
            reply.set_result(data[10])

    async def _close_session(self) -> None:
        for reply in self._waiting.values():
            if not reply.done():
                reply.set_exception(ConnectionError("Display disconnected."))

    def _decode(self, name: str, raw: int) -> Any:
        if name in self._true_codes:
            return raw == self._true_codes[name] if raw in (0, 1) else None
        if name == "input":
            return INPUT_NAMES.get(raw, "Other")
        if name == "display_mode":
            return MODES[raw] if raw < len(MODES) else None
        spec = self.DRIVER_INFO["state_variables"][name]
        return raw if spec["min"] <= raw <= spec["max"] else None

    async def _read(self, name: str) -> Any:
        value = self._decode(name, await self._exchange(1, QUERIES[name]))
        if value is not None:
            self.set_state(name, value)
        return value

    async def _liveness_probe(self) -> None:
        if await self._read("power") is None:
            raise ConnectionError("Invalid display power reply.")

    async def _post_connect(self) -> None:
        await self._liveness_probe()

    async def _initial_sync(self) -> None:
        if self.config.get("poll_interval", 0) <= 0:
            await self._read_picture()

    async def _read_picture(self) -> None:
        for name in QUERIES:
            if not self.get_state("power"):
                break
            if name != "power":
                await self._read_optional(name)

    async def _read_optional(self, name: str) -> None:
        try:
            await self._read(name)
        except TimeoutError:
            # A panel entering standby may stop answering picture queries.
            return

    async def poll(self) -> None:
        await self._liveness_probe()
        await self._read_picture()

    async def _write(self, command: str, code: tuple[int, int]) -> None:
        result = await self._exchange(*code)
        if command == "backlight_toggle" and result == 0:
            return
        if result != 1:
            raise CommandRefusedError(
                f"The display refused {self.DRIVER_INFO['commands'][command]['label']}."
            )

    async def send_command(self, command: str, params: dict[str, Any] | None = None) -> bool:
        if command == "refresh":
            await self.poll()
            return True
        if command == "power_on" and not self._serial_control:
            await self.wake_on_lan(self.config.get("mac_address") or "")
            return True
        await self._write(command, write_code(command, params or {}))
        await self._read_back(command)
        return True

    async def _read_back(self, command: str) -> None:
        for name in READ_BACK.get(command, ()):
            try:
                await self._read_optional(name)
            except ConnectionError:
                if command != "power_off":
                    raise

    async def set_device_setting(self, key: str, value: Any) -> bool:
        param = {"display_mode": "mode", "brightness": "level"}.get(key)
        if not param:
            raise ValueError(f"Unknown display setting '{key}'.")
        return await self.send_command(f"set_{key}", {param: value})

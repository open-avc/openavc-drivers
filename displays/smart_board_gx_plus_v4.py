"""SMART Board GX (V4) Plus room control.

Python serializes requests until both the reply and the unterminated prompt
arrive. A # change report updates the board state but never completes a
request. Periodic reads recover missed reports on the same serial link.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from openavc.drivers.base import BaseDriver

try:
    from openavc.drivers.base import CommandRefusedError
except ImportError:  # OpenAVC before 0.37.1

    class CommandRefusedError(RuntimeError):
        """A command the board cannot accept."""


_READINGS = {
    "powerstate": "power",
    "input": "input",
    "volume": "volume",
    "brightness": "brightness",
    "mute": "mute",
    "videofreeze": "video_freeze",
    "screenshade": "screen_shade",
    "modelnum": "model",
    "serialnum": "serial_number",
    "fwversion": "firmware",
    "partnum": "part_number",
}
_IDENTITY = ("modelnum", "serialnum", "fwversion", "partnum")
_PICTURE = ("input", "volume", "mute", "brightness", "videofreeze", "screenshade")
_SWITCHES = ("mute", "videofreeze", "screenshade")
_FIXED = {
    "power_on": "powerstate=on",
    "power_off": "powerstate=ready",
    "power_save": "powerstate=powersave",
    "mute_on": "mute=on",
    "mute_off": "mute=off",
    "freeze_on": "videofreeze=on",
    "freeze_off": "videofreeze=off",
    "screen_shade_on": "screenshade=on",
    "screen_shade_off": "screenshade=off",
}
_LEVELS = {
    "set_volume": ("volume", "="),
    "volume_up": ("volume", "+"),
    "volume_down": ("volume", "-"),
    "set_brightness": ("brightness", "="),
    "brightness_up": ("brightness", "+"),
    "brightness_down": ("brightness", "-"),
}


class SmartBoardGXPlusV4Driver(BaseDriver):
    DRIVER_INFO = {
        "id": "smart_board_gx_plus_v4",
        "name": "SMART Board GX Plus V4",
        "manufacturer": "SMART Technologies",
        "category": "display",
        "version": "1.0.0",
        "author": "OpenAVC",
        "description": "Control SMART Board GX (V4) Plus displays over RS-232. Select a source, adjust sound and "
        "brightness, freeze or shade the picture, and follow changes made at the display. Wake-on-LAN is "
        "available with Network standby enabled.",
        "source_url": "https://support.smarttech.com/docs/hardware/displays/smart-board-gx-plus/na/en/managing-using-rs-232/default.cshtml",
        "tags": [
            "display",
            "smart",
            "smart-board",
            "gx-plus",
            "gx-v4",
            "interactive-display",
            "interactive-flat-panel",
            "education",
            "rs232",
        ],
        "verified": False,
        "simulated": True,
        "ports": [],
        "min_platform_version": "0.36.0",
        "compatible_models": [
            {
                "manufacturer": "SMART Technologies",
                "models": ["SBID-GX065N-V4", "SBID-GX075N-V4", "SBID-GX086N-V4"],
                "confidence": "untested",
                "notes": "U.S. SMART Board GX (V4) Plus, 65, 75 and 86 inches. Use a null-modem cable or "
                "converter at 19200 8N1. The front inputs are HDMI 3 and USB-C 1. Tested in "
                "simulation.",
            }
        ],
        "protocols": ["smart_board_rs232"],
        "transport": "serial",
        "delimiter": "",
        "help": {
            "overview": "Serial control and live feedback from the display, its remote and the Settings app. Use "
            "Power Off (Ready) for a screen that needs to turn on again by serial command.",
            "setup": "1. Connect RS-232 In to a local serial port or serial bridge with a null-modem cable or "
            "converter. Set 19200 baud, 8 data bits, no parity and 1 stop bit.\n"
            "\n"
            "2. Turn the board on for setup. Check its model under Read Display Information. No login is "
            "required.\n"
            "\n"
            "3. For network wake, connect the board to the same local network as OpenAVC. In Power, enable "
            "Network standby and enter the board's network MAC address in OpenAVC. Test wake before using "
            "Power Save.",
            "connection": "If the board does not answer, check the null-modem wiring and serial port. From Power "
            "Save, try the Power button or an active video source. Enable Wake on input source if "
            "using a video signal. The network connection is for wake only.",
        },
        "default_config": {
            "port": "",
            "baudrate": 19200,
            "parity": "N",
            "bytesize": 8,
            "stopbits": 1,
            "poll_interval": 15,
            "model": "SBID-GX075N-V4",
            "mac_address": "",
        },
        "config_schema": {
            "port": {
                "type": "string",
                "required": True,
                "label": "Serial Port",
                "description": "Serial port connected to RS-232 In, such as COM3 or /dev/ttyUSB0.",
            },
            "baudrate": {
                "type": "integer",
                "default": 19200,
                "label": "Baud Rate",
                "description": "The GX Plus V4 uses 19200 baud.",
            },
            "poll_interval": {
                "type": "integer",
                "default": 15,
                "min": 0,
                "label": "Poll Interval (sec)",
                "description": "Zero keeps live change reports, manual refresh and connection "
                "checks.",
            },
            "model": {
                "type": "enum",
                "label": "Display Model",
                "default": "SBID-GX075N-V4",
                "values": ["SBID-GX065N-V4", "SBID-GX075N-V4", "SBID-GX086N-V4"],
                "learned_from": "model",
                "description": "Select a size for simulation. The connected display supplies its own "
                "model number.",
            },
            "mac_address": {
                "type": "string",
                "label": "MAC Address (for Wake-on-LAN)",
                "default": "",
                "description": "Enter the board's network MAC address for network wake. Serial "
                "control does not require it.",
            },
        },
        "state_variables": {
            "power": {
                "type": "enum",
                "values": ["on", "ready", "powersave"],
                "label": "Power",
                "control": True,
                "help": "Ready leaves the screen off and accepts Power On. Power Save may require "
                "the Power button, a video signal or network wake.",
                "cloud_priority": "high",
            },
            "input": {
                "type": "enum",
                "values": [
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
                "label": "Input",
                "control": True,
                "help": "Selected source. USB-C 1 and HDMI 3 are on the front.",
            },
            "volume": {
                "type": "integer",
                "label": "Volume",
                "min": 0,
                "max": 100,
                "step": 1,
                "control": True,
            },
            "mute": {
                "type": "boolean",
                "label": "Mute",
                "control": True,
                "help": "The speakers are muted.",
            },
            "brightness": {
                "type": "integer",
                "label": "Brightness",
                "min": 0,
                "max": 100,
                "step": 1,
                "control": True,
            },
            "video_freeze": {
                "type": "boolean",
                "label": "Freeze",
                "control": True,
                "help": "The picture is frozen.",
            },
            "screen_shade": {
                "type": "boolean",
                "label": "Screen Shade",
                "control": True,
                "help": "The screen shade is covering the picture.",
            },
            "model": {
                "type": "string",
                "label": "Model",
                "help": "Model number reported by the display.",
            },
            "serial_number": {"type": "string", "label": "Serial Number"},
            "firmware": {"type": "string", "label": "Firmware"},
            "part_number": {"type": "string", "label": "Part Number"},
            "last_error": {
                "type": "string",
                "label": "Last Error",
                "help": "Last command the display rejected. A successful control command "
                "clears this message.",
            },
        },
        "commands": {
            "power_on": {
                "label": "Power On",
                "help": "Turn on the screen from Ready. Use Wake over the network if Power Save has "
                "stopped serial control.",
                "sets": {"power": "on"},
            },
            "power_off": {
                "label": "Power Off (Ready)",
                "help": "Turn off the screen and keep Power On available over RS-232.",
                "sets": {"power": "ready"},
            },
            "power_save": {
                "label": "Power Save",
                "help": "Use the lowest power mode. Use Ready for routine classroom shutdown.",
                "sets": {"power": "powersave"},
                "confirm": "Power On over RS-232 may be unavailable in Power Save. Make sure you can "
                "reach the Power button, supply a video signal or use network wake.",
            },
            "wake_on_lan": {
                "label": "Wake (Wake-on-LAN)",
                "help": "Send a wake packet to the configured MAC address. Enable Network standby on "
                "the board and connect it to the local network. Check Power for "
                "confirmation.",
                "available_offline": True,
            },
            "set_input": {
                "label": "Select Input",
                "help": "Choose a source. The slot-in PC requires an installed OPS module. The board "
                "can disable individual inputs.",
                "sets": {"input": "{input}"},
                "params": {
                    "input": {
                        "type": "enum",
                        "required": True,
                        "label": "Input",
                        "values": [
                            {"value": "hdmi1", "label": "HDMI 1"},
                            {"value": "hdmi2", "label": "HDMI 2"},
                            {"value": "hdmi3", "label": "HDMI 3 (front)"},
                            {"value": "usbc1", "label": "USB-C 1 (front)"},
                            {"value": "usbc2", "label": "USB-C 2"},
                            {"value": "dp1", "label": "DisplayPort"},
                            {"value": "vga1", "label": "VGA"},
                            {"value": "ops1", "label": "Slot-in PC (OPS)"},
                            {"value": "android", "label": "Android"},
                        ],
                    }
                },
            },
            "set_volume": {
                "label": "Set Volume",
                "help": "Sets the speaker volume.",
                "sets": {"volume": "{level}"},
                "params": {
                    "level": {
                        "type": "integer",
                        "required": True,
                        "label": "Volume",
                        "min": 0,
                        "max": 100,
                    }
                },
            },
            "volume_up": {
                "label": "Volume Up",
                "help": "Raises the volume by the step given.",
                "params": {
                    "step": {
                        "type": "integer",
                        "required": True,
                        "label": "Step",
                        "default": 1,
                        "min": 1,
                        "max": 100,
                    }
                },
            },
            "volume_down": {
                "label": "Volume Down",
                "help": "Lowers the volume by the step given.",
                "params": {
                    "step": {
                        "type": "integer",
                        "required": True,
                        "label": "Step",
                        "default": 1,
                        "min": 1,
                        "max": 100,
                    }
                },
            },
            "mute_on": {
                "label": "Mute On",
                "help": "Mutes the speakers.",
                "sets": {"mute": True},
            },
            "mute_off": {
                "label": "Mute Off",
                "help": "Unmutes the speakers.",
                "sets": {"mute": False},
            },
            "set_brightness": {
                "label": "Set Brightness",
                "help": "Sets the screen brightness.",
                "sets": {"brightness": "{level}"},
                "params": {
                    "level": {
                        "type": "integer",
                        "required": True,
                        "label": "Brightness",
                        "min": 0,
                        "max": 100,
                    }
                },
            },
            "brightness_up": {
                "label": "Brightness Up",
                "help": "Raises the brightness by the step given.",
                "params": {
                    "step": {
                        "type": "integer",
                        "required": True,
                        "label": "Step",
                        "default": 5,
                        "min": 1,
                        "max": 100,
                    }
                },
            },
            "brightness_down": {
                "label": "Brightness Down",
                "help": "Lowers the brightness by the step given.",
                "params": {
                    "step": {
                        "type": "integer",
                        "required": True,
                        "label": "Step",
                        "default": 5,
                        "min": 1,
                        "max": 100,
                    }
                },
            },
            "freeze_on": {
                "label": "Freeze On",
                "help": "Freezes the picture on screen.",
                "sets": {"video_freeze": True},
            },
            "freeze_off": {
                "label": "Freeze Off",
                "help": "Unfreezes the picture.",
                "sets": {"video_freeze": False},
            },
            "screen_shade_on": {
                "label": "Screen Shade On",
                "help": "Covers the picture with the screen shade.",
                "sets": {"screen_shade": True},
            },
            "screen_shade_off": {
                "label": "Screen Shade Off",
                "help": "Removes the screen shade.",
                "sets": {"screen_shade": False},
            },
            "refresh": {
                "label": "Refresh Status",
                "query_for": "power",
                "help": "Read power and, when on, input, volume, mute, brightness, freeze and screen "
                "shade.",
            },
            "read_info": {
                "label": "Read Display Information",
                "query_for": "model",
                "help": "Read the model, serial number, firmware and part number from the board.",
            },
        },
        "device_settings": {
            "brightness": {
                "type": "integer",
                "label": "Brightness",
                "help": "Screen brightness, 0 to 100.",
                "state_key": "brightness",
                "default": 100,
                "setup": False,
                "min": 0,
                "max": 100,
            }
        },
        "quick_actions": ["power_on", "power_off", "mute_on", "mute_off"],
        "actions": [
            {"id": "power_on"},
            {"id": "power_off"},
            {"id": "mute_on"},
            {"id": "mute_off"},
            {"id": "freeze_on"},
            {"id": "freeze_off"},
            {"id": "screen_shade_on"},
            {"id": "screen_shade_off"},
            {"id": "refresh"},
            {"id": "read_info"},
        ],
    }

    HEALTH_INTERVAL_S = 30
    HEALTH_TIMEOUT_S = 8
    HEALTH_MAX_FAILURES = 2
    HEALTH_FAULT_MESSAGE = (
        "The SMART Board stopped answering. Check power and the RS-232 connection."
    )

    def __init__(self, device_id: str, config: dict[str, Any], state, events):
        super().__init__(device_id, config, state, events)
        self._wire = asyncio.Lock()
        self._prompt = asyncio.Event()
        self._line = bytearray()
        self._expected = ""
        self._reply = None
        self._active = False
        self._lost = False
        self._wake_task = None

    async def _pre_connect(self):
        self._line.clear()
        self._prompt.clear()
        self._lost = False
        self._active = False
        self._expected = ""
        self._reply = None

    async def _post_connect(self):
        await self._exchange("", "")
        await self._read("powerstate")

    async def _initial_sync(self):
        await self._read_info()
        if self.get_state("power") == "on":
            await self._read_picture()
        self._active = True

    async def _close_session(self):
        self._active = False
        self._lost = True
        self._prompt.set()
        task, self._wake_task = self._wake_task, None
        if task and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def on_data_received(self, data: bytes):
        # The prompt has no terminator. A single serial read may hold a
        # partial line, several change notices, or the prompt alone.
        for byte in data:
            if byte in (10, 13):
                self._finish_line()
            elif byte == 62 and not self._line.strip():
                self._line.clear()
                self._prompt.set()
            elif len(self._line) < 512:
                self._line.append(byte)

    def _finish_line(self):
        if not self._line:
            return
        line = self._line.decode("ascii", "replace").strip()
        self._line.clear()
        if line.lower().startswith("invalid cmd"):
            self.set_state("last_error", line)
            self._reply = line
            return
        notice = line.startswith("#")
        name, separator, raw = line.removeprefix("#").partition("=")
        name = name.strip().lower()
        if not separator or name not in _READINGS:
            return
        value = self._reading(name, raw.strip())
        if value is None:
            return
        self._publish(name, value)
        if not notice and name == self._expected:
            self._reply = True

    def _reading(self, name, raw):
        if name in _IDENTITY:
            return raw or None
        value = raw.lower()
        if name in _SWITCHES:
            return {"on": True, "off": False}.get(value)
        if name in ("volume", "brightness"):
            return (
                int(value)
                if re.fullmatch(r"[0-9]{1,3}", value) and int(value) <= 100
                else None
            )
        if name == "input":
            value = _input_name(value)
        choices = self.DRIVER_INFO["state_variables"][_READINGS[name]]["values"]
        return value if value in choices else None

    def _publish(self, name, value):
        key = _READINGS[name]
        previous = self.get_state(key)
        self.set_state(key, value)
        if key != "power" or value == previous:
            return
        if value == "on" and self._active:
            self._schedule_picture()

    def _schedule_picture(self):
        if self._wake_task and not self._wake_task.done():
            return
        spawn = getattr(self, "spawn_task", asyncio.create_task)
        self._wake_task = spawn(self._refresh_after_wake())

    async def _refresh_after_wake(self):
        try:
            await self._read_picture()
        except ConnectionError:
            # The request that lost the link has already ended the session.
            return

    def _require_link(self):
        if self._lost or not getattr(self.transport, "connected", False):
            raise ConnectionError("The SMART Board is disconnected.")

    def _drop(self, message):
        self._lost = True
        if self._active:
            self._force_disconnect("no_response", message)

    async def _wait_prompt(self):
        try:
            await asyncio.wait_for(self._prompt.wait(), 2)
        except TimeoutError:
            # A bare CR asks for a missing prompt. Never repeat a set or
            # mistake the new prompt for the answer to an unanswered command.
            self._require_link()
            await self.transport.send(b"\r")
            await asyncio.wait_for(self._prompt.wait(), 1)

    async def _exchange(self, line, expected):
        async with self._wire:
            self._require_link()
            self._expected = expected
            self._reply = None
            self._prompt.clear()
            try:
                await self.transport.send((line + "\r").encode("ascii"))
                await self._wait_prompt()
                self._require_link()
                self._check_reply(expected)
            except TimeoutError as exc:
                message = "No SMART Board prompt. Check power, the null-modem cable and 19200 8N1."
                self._drop(message)
                raise ConnectionError(message) from exc
            except asyncio.CancelledError:
                if self._active and not self._lost:
                    self._drop(
                        "An interrupted command left the serial response incomplete."
                    )
                raise
            finally:
                self._expected = ""

    def _check_reply(self, expected):
        if not expected or self._reply is True:
            return
        if isinstance(self._reply, str):
            raise CommandRefusedError(f"The board refused the command ({self._reply}).")
        message = f"The SMART Board did not return {expected}. Check the model and serial settings."
        self._drop(message)
        raise ConnectionError(message)

    async def _read(self, name):
        await self._exchange("get " + name, name)

    async def _read_group(self, fields):
        for name in fields:
            if name in _PICTURE and self.get_state("power") != "on":
                return
            try:
                await self._read(name)
            except CommandRefusedError:
                # A disabled feature does not prevent the other reads.
                continue

    async def _read_info(self):
        await self._read_group(_IDENTITY)

    async def _read_picture(self):
        await self._read_group(_PICTURE)

    async def _liveness_probe(self):
        # A refusal is still an answer from the board.
        await self._read_group(("powerstate",))

    async def poll(self):
        was_on = self.get_state("power") == "on"
        await self._read("powerstate")
        # A wake detected here already schedules its own refresh.
        if was_on:
            await self._read_picture()

    async def set_device_setting(self, key, value):
        if key != "brightness":
            raise ValueError("Choose Brightness to adjust this display.")
        return await self.send_command("set_brightness", {"level": value})

    def _control(self, command, params):
        if command in _FIXED:
            return _FIXED[command]
        if command == "set_input":
            source = _input_name(str(params.get("input", "")).lower())
            if source not in self.DRIVER_INFO["state_variables"]["input"]["values"]:
                raise CommandRefusedError("Choose an input listed for the GX Plus V4.")
            return "input=" + source
        if command in _LEVELS:
            return _level_command(command, params)
        raise CommandRefusedError("Unknown SMART Board command.")

    async def send_command(
        self, command: str, params: dict[str, Any] | None = None
    ) -> bool:
        if command == "refresh":
            await self.poll()
        elif command == "read_info":
            await self._read_info()
        elif command == "wake_on_lan":
            await self.wake_on_lan(self.config.get("mac_address") or "")
        else:
            control = self._control(command, params or {})
            await self._exchange("set " + control, re.split("[=+-]", control, 1)[0])
            self.set_state("last_error", "")
        return True


def _input_name(value):
    return {"typec1": "usbc1", "typec2": "usbc2"}.get(value, value)


def _level_command(command, params):
    name, operator = _LEVELS[command]
    key, minimum = ("level", 0) if operator == "=" else ("step", 1)
    field = SmartBoardGXPlusV4Driver.DRIVER_INFO["commands"][command]["params"][key]
    value = str(params.get(key, field.get("default", "")))
    if not re.fullmatch(r"[0-9]{1,3}", value) or not minimum <= int(value) <= 100:
        raise CommandRefusedError(f"Enter a whole number from {minimum} to 100.")
    return f"{name}{operator}{int(value)}"

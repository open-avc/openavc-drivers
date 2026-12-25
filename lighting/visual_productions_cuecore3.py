"""Visual Productions CueCore3 lighting controller, over its OSC API.

Source: CueCore3 Manual, firmware 1.30.25, Appendix E. The commands work with no
show programming on the controller, at the default API prefix ``core`` and the
OSC Input Port of the Settings page (8000).

The controller remembers its last four OSC clients, counted by the messages it
gets, and tells them when a playback or a master changes. Nothing asks for the
values it holds now, so a reading stays unknown until it changes once, and is
named as what was last reported. ``/core/hello`` is answered with the same
message: it registers this client, proves the controller is there before the
device is shown connected, and is asked again as the liveness check.

DMX channels are numbered 1 to 2048, and to 16384 with every universe unlocked:
channel 513 is the first of the second universe. Setting one is not reported
back, so no reading holds a color.

Why Python: an RGB fixture takes one color as three messages, one for each of
its channels, and a definition file sends one message for each command.
"""

from __future__ import annotations

import asyncio
from typing import Any

from openavc.drivers.base import BaseDriver, ConnectionFaultError
from openavc.transport.osc_codec import osc_decode_bundle, osc_encode_message
from openavc.utils.logger import get_logger

log = get_logger(__name__)

HELLO = "/core/hello"
HELLO_TIMEOUT_S = 4.0
PLAYBACKS = 16

# Command -> its address, and the one typed argument it carries as (OSC type,
# parameter). A command with none sends the address alone.
_COMMANDS: dict[str, tuple[str, tuple[str, str] | None]] = {
    "next_cue": ("/core/pb/{playback}/go+", None),
    "previous_cue": ("/core/pb/{playback}/go-", None),
    "jump_to_cue": ("/core/pb/{playback}/jump", ("i", "cue")),
    "release_playback": ("/core/pb/{playback}/release", None),
    "set_intensity": ("/core/pb/{playback}/intensity", ("f", "value")),
    "set_rate": ("/core/pb/{playback}/rate", ("f", "value")),
    "set_master_intensity": ("/core/pb/intensity", ("f", "value")),
    "set_master_rate": ("/core/pb/rate", ("f", "value")),
    "set_master_fade": ("/core/pb/fade", ("s", "duration")),
    "release_all": ("/core/pb/release", None),
    "set_channel": ("/core/dmx/{channel}", ("i", "value")),
    "identify": ("/core/blink", None),
    "check_connection": (HELLO, None),
}
_AS_OSC = {"i": int, "f": float, "s": str}

# What the controller reports, by the last part of the address: of one playback
# (/core/pb/3/cue), and of all of them (/core/pb/intensity).
_PLAYBACK_READINGS = {"active": bool, "cue": int, "intensity": float, "rate": float}
_MASTER_READINGS = {"intensity": float, "rate": float, "fade": str}


class CueCore3Driver(BaseDriver):
    """A CueCore3's playbacks, masters and DMX channels."""

    HEALTH_INTERVAL_S = 15.0
    HEALTH_TIMEOUT_S = HELLO_TIMEOUT_S
    HEALTH_MAX_FAILURES = 2
    HEALTH_FAULT_MESSAGE = "The lighting controller stopped answering."

    DRIVER_INFO = {
        "id": "visual_productions_cuecore3",
        "name": "Visual Productions CueCore3",
        "manufacturer": "Visual Productions",
        "category": "lighting",
        "version": "2.0.0",
        "author": "OpenAVC",
        "description": (
            "Run installed lighting cues across sixteen playbacks, and set a "
            "fixture's color or any DMX channel. Follow playback activity, cue "
            "number, intensity and speed changes, with master controls and a "
            "reachability check."
        ),
        "source_url": "https://api.visualproductions.nl/api/download/6332f4f7ae10192bdec2bd0c",
        "verified": False,
        "simulated": True,
        "min_platform_version": "0.36.0",
        "tags": ["lighting", "osc", "playback", "show-control", "dmx"],
        "compatible_models": [
            {
                "manufacturer": "Visual Productions",
                "models": ["CueCore3"],
                "confidence": "untested",
                "notes": "CueCore3 Manual, firmware 1.30.25, Appendix E.",
            },
        ],
        "transport": "osc",
        "ports": [8000],
        "web_ui": "http://{host}",
        "help": {
            "overview": (
                "Use Next Cue, Previous Cue or Jump to Cue on a programmed "
                "playback. CueCore3 sends change notifications to its four most "
                "recent OSC clients. Values show the last report from the "
                "controller. After a network outage the current cue or intensity "
                "can remain unknown or show the previous report until that "
                "property changes. Set Color and Set Channel set DMX channels "
                "directly, and the controller does not report them back."
            ),
            "setup": (
                "Use the default API prefix core, and match the OSC Input Port on "
                "the Settings page (Figure 5.6 shows 8000). Disable OSC Forward so "
                "incoming control messages do not echo as feedback. Enter the "
                "unicast device address. Each playback number corresponds to the "
                "same number on the Playback page. DMX channels are numbered "
                "across the universes: channel 513 is the first of the second."
            ),
            "connection": (
                "OpenAVC registers by sending /core/hello and repeats it "
                "periodically. Reserve one of the four OSC client slots for "
                "OpenAVC. Use Identify to blink the controller LED when "
                "commissioning."
            ),
        },
        "discovery": {"manufacturer_alias": ["visual productions"]},
        "default_config": {"host": "", "port": 8000, "listen_port": 0, "verify_timeout": 0, "poll_interval": 0},
        "config_schema": {
            "host": {"type": "string", "label": "Device Address", "required": True},
            "port": {"type": "integer", "label": "Control Port", "default": 8000, "min": 1, "max": 65535},
        },
        "state_variables": {
            "master_intensity": {
                "type": "number", "label": "Last Reported Master Intensity",
                "min": 0, "max": 1, "step": 0.01, "control": True,
            },
            "master_rate": {
                "type": "number", "label": "Last Reported Master Rate",
                "min": -1, "max": 1, "step": 0.01, "control": True,
            },
            "master_fade": {"type": "string", "label": "Last Reported Master Fade"},
        },
        "child_entity_types": {
            "playback": {
                "label": "Playback",
                "label_plural": "Playbacks",
                "id_format": {"type": "integer", "min": 1, "max": 16},
                "summary_fields": ["active", "cue", "intensity"],
                "state_variables": {
                    "active": {
                        "type": "boolean", "label": "Last Reported Active",
                        "control": True, "cloud_priority": "high",
                    },
                    "cue": {
                        "type": "integer", "label": "Last Reported Cue",
                        "control": True, "cloud_priority": "high",
                    },
                    "intensity": {
                        "type": "number", "label": "Last Reported Intensity",
                        "min": 0, "max": 1, "step": 0.01, "control": True,
                    },
                    "rate": {
                        "type": "number", "label": "Last Reported Rate",
                        "min": -1, "max": 1, "step": 0.01, "control": True,
                    },
                },
            },
        },
        "commands": {
            "next_cue": {
                "label": "Next Cue",
                "params": {
                    "playback": {"type": "child_id", "label": "Playback", "child_type": "playback", "required": True},
                },
            },
            "previous_cue": {
                "label": "Previous Cue",
                "params": {
                    "playback": {"type": "child_id", "label": "Playback", "child_type": "playback", "required": True},
                },
            },
            "jump_to_cue": {
                "label": "Jump to Cue",
                "params": {
                    "playback": {"type": "child_id", "label": "Playback", "child_type": "playback", "required": True},
                    "cue": {"type": "integer", "label": "Cue", "min": 1, "max": 128, "required": True},
                },
            },
            "release_playback": {
                "label": "Release Playback",
                "params": {
                    "playback": {"type": "child_id", "label": "Playback", "child_type": "playback", "required": True},
                },
            },
            "set_intensity": {
                "label": "Set Playback Intensity",
                "params": {
                    "playback": {"type": "child_id", "label": "Playback", "child_type": "playback", "required": True},
                    "value": {"type": "number", "required": True, "label": "Intensity", "min": 0, "max": 1},
                },
                "sets": {"intensity": "{value}"},
            },
            "set_rate": {
                "label": "Set Playback Rate",
                "params": {
                    "playback": {"type": "child_id", "label": "Playback", "child_type": "playback", "required": True},
                    "value": {"type": "number", "required": True, "label": "Rate", "min": -1, "max": 1},
                },
                "sets": {"rate": "{value}"},
            },
            "set_master_intensity": {
                "label": "Set Master Intensity",
                "params": {
                    "value": {"type": "number", "required": True, "label": "Intensity", "min": 0, "max": 1},
                },
                "sets": {"master_intensity": "{value}"},
            },
            "set_master_rate": {
                "label": "Set Master Rate",
                "params": {
                    "value": {"type": "number", "required": True, "label": "Rate", "min": -1, "max": 1},
                },
                "sets": {"master_rate": "{value}"},
            },
            "set_master_fade": {
                "label": "Set Master Fade",
                "params": {
                    "duration": {
                        "type": "string", "label": "Fade Time", "required": True,
                        "help": "Controller time string, for example 3s.",
                    },
                },
                "sets": {"master_fade": "{duration}"},
            },
            "release_all": {
                "label": "Release All Playbacks",
                "params": {},
                "confirm": "Release all playbacks on this controller?",
            },
            "set_color": {
                "label": "Set Color",
                "params": {
                    "red_channel": {
                        "type": "integer", "required": True, "min": 1, "max": 16382,
                        "label": "Red Channel",
                        "help": "The fixture's red channel. Green and blue go to the two channels after it.",
                    },
                    "color": {
                        "type": "string", "required": True, "pattern": "^#?[0-9A-Fa-f]{6}$",
                        "color_form": "code", "label": "Color",
                        "help": "Such as #FF8000 for orange.",
                    },
                },
                "help": (
                    "Sets an RGB fixture's red, green and blue channels to one color. "
                    "For a fixture that puts them in another order, use Set Channel "
                    "for each."
                ),
            },
            "set_channel": {
                "label": "Set Channel",
                "params": {
                    "channel": {
                        "type": "integer", "required": True, "min": 1, "max": 16384,
                        "label": "DMX Channel",
                        "help": "Channel 513 is the first of the second universe.",
                    },
                    "value": {"type": "integer", "required": True, "min": 0, "max": 255, "label": "Value (0-255)"},
                },
                "help": "Sets one DMX channel.",
            },
            "identify": {"label": "Identify Controller", "params": {}},
            "check_connection": {
                "label": "Check Connection",
                "params": {},
                "help": "The controller echoes Hello without altering a playback.",
            },
        },
        "actions": [
            {"id": "next_cue", "icon": "skip-forward"},
            {"id": "jump_to_cue", "icon": "play"},
            {"id": "release_playback", "icon": "stop-circle"},
            {"id": "identify", "icon": "search"},
        ],
    }

    def __init__(self, device_id: str, config: dict[str, Any], state, events) -> None:
        super().__init__(device_id, config, state, events)
        self._hello_waiters: list[asyncio.Future] = []

    # ── Connection lifecycle ──

    async def _post_connect(self) -> None:
        """Hear from the controller before the device is reported connected."""
        try:
            await asyncio.wait_for(self._hello(), HELLO_TIMEOUT_S)
        except asyncio.TimeoutError as exc:
            raise ConnectionFaultError(
                "The lighting controller did not answer. Check its IP address, "
                "and that the port is the OSC Input Port on its Settings page.",
                code="no_response",
            ) from exc

    async def _initial_sync(self) -> None:
        for number in range(1, PLAYBACKS + 1):
            self.register_child("playback", number, initial_state={"label": f"Playback {number}"})

    async def _liveness_probe(self) -> None:
        await self._hello()

    async def _hello(self) -> None:
        """Say hello and wait for the controller to say it back."""
        answered: asyncio.Future = asyncio.get_running_loop().create_future()
        self._hello_waiters.append(answered)
        try:
            await self._send(HELLO)
            await answered
        finally:
            if answered in self._hello_waiters:
                self._hello_waiters.remove(answered)

    async def _close_session(self) -> None:
        waiters, self._hello_waiters = self._hello_waiters, []
        for answered in waiters:
            if not answered.done():
                answered.set_exception(ConnectionError("The connection to the lighting controller closed."))

    # ── Sending ──

    async def _send(self, address: str, *args: tuple[str, Any]) -> None:
        if not self.transport or not self.transport.connected:
            raise ConnectionError(f"[{self.device_id}] Not connected")
        await self.transport.send(osc_encode_message(address, list(args)))

    async def send_command(self, command: str, params: dict[str, Any] | None = None) -> Any:
        params = params or {}
        if command == "set_color":
            return await self._set_color(int(params["red_channel"]), str(params["color"]))
        if command not in _COMMANDS:
            raise ValueError(f"Unknown command: {command}")
        address, argument = _COMMANDS[command]
        args = [(argument[0], _AS_OSC[argument[0]](params[argument[1]]))] if argument else []
        await self._send(address.format(**params), *args)
        return True

    async def _set_color(self, red_channel: int, color: str) -> bool:
        for channel, level in enumerate(bytes.fromhex(color.strip().lstrip("#")), start=red_channel):
            await self._send(f"/core/dmx/{channel}", ("i", level))
        return True

    # ── Receiving ──

    async def on_data_received(self, data: bytes) -> None:
        try:
            messages = osc_decode_bundle(bytes(data))
        except Exception as exc:  # a malformed packet from the network
            log.debug(f"[{self.device_id}] Undecodable OSC packet: {exc}")
            return
        for address, args in messages:
            if address == HELLO:
                self._heard()
            elif address.startswith("/core/pb/") and args:
                self._report(address.split("/")[3:], args[0][1])

    def _heard(self) -> None:
        for answered in self._hello_waiters:
            if not answered.done():
                answered.set_result(None)

    def _report(self, path: list[str], value: Any) -> None:
        """Store one change notice: ``["3", "cue"]``, or ``["intensity"]``."""
        *playback, name = path
        try:
            if playback:
                self._report_playback(int(playback[0]), name, value)
            elif name in _MASTER_READINGS:
                self.set_state(f"master_{name}", _MASTER_READINGS[name](value))
        except (TypeError, ValueError):
            log.debug(f"[{self.device_id}] OSC not read: {'/'.join(path)} {value!r}")

    def _report_playback(self, number: int, name: str, value: Any) -> None:
        if name in _PLAYBACK_READINGS and number in self.list_children("playback"):
            self.set_child_state("playback", number, name, _PLAYBACK_READINGS[name](value))

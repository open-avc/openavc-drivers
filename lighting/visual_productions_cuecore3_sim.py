"""CueCore3 simulator, from the OSC tables of the CueCore3 Manual, Appendix E.

Sixteen playbacks with their masters, the DMX channels a client sets, Hello and
the LED blink. A change is told to the client that made it, or from the
Simulator UI to the last one heard from. The real controller tells its last
four clients.
"""

from __future__ import annotations

from typing import Any

from openavc.simulator.osc_simulator import OSCSimulator
from openavc.transport.osc_codec import osc_encode_message

PLAYBACKS = range(1, 17)
LAST_CUE = 128
_TAGS = {"active": "i", "cue": "i", "intensity": "f", "rate": "f", "fade": "s"}
Message = tuple[str, list[tuple[str, Any]]]


class CueCore3Simulator(OSCSimulator):
    """A CueCore3 with every playback idle."""

    SIMULATOR_INFO = {
        "driver_id": "visual_productions_cuecore3",
        "name": "CueCore3 Simulator",
        "category": "lighting",
        "transport": "osc",
        "default_port": 8000,
        "initial_state": {
            "master_intensity": 1.0,
            "master_rate": 0.0,
            "master_fade": "0s",
            "dmx": "",
            "identify_count": 0,
            **{f"playback.{n}.{name}": value for n in PLAYBACKS
               for name, value in (("active", False), ("cue", 0), ("intensity", 1.0), ("rate", 0.0))},
        },
        "controls": [
            {"type": "slider", "key": "master_intensity", "label": "Master Intensity", "min": 0, "max": 1, "step": 0.01},
            {"type": "slider", "key": "master_rate", "label": "Master Rate", "min": -1, "max": 1, "step": 0.01},
            {"type": "toggle", "key": "playback.1.active", "label": "Playback 1 Active"},
            {"type": "slider", "key": "playback.1.intensity", "label": "Playback 1 Intensity", "min": 0, "max": 1, "step": 0.01},
            {"type": "indicator", "key": "dmx", "label": "DMX Channels Set"},
        ],
        "error_modes": {
            "no_response": {"description": "Stops answering", "behavior": "no_response"},
        },
    }

    def __init__(self, device_id: str, config: dict | None = None) -> None:
        # True while a message is being answered: its reply tells the changes.
        self._answering = True
        super().__init__(device_id, config)
        self._answering = False
        self._channels: dict[int, int] = {}

    # ── What the controller reports ──

    def set_state(self, key: str, value: Any) -> None:
        """A change made in the Simulator UI is told to the last client."""
        before = self.state.get(key)
        super().set_state(key, value)
        if self._answering or before == value:
            return
        for notice in self._notices([key]):
            self.push_datagram(osc_encode_message(*notice))

    def _notices(self, keys: list[str]) -> list[Message]:
        """The message that reports each of ``keys`` the controller reports."""
        return [self._notice(key) for key in keys if key.startswith(("master_", "playback."))]

    def _notice(self, key: str) -> Message:
        path = key.replace("master_", "").replace("playback.", "").split(".")
        tag, value = _TAGS[path[-1]], self.state.get(key)
        return "/core/pb/" + "/".join(path), [(tag, int(value) if tag == "i" else value)]

    # ── What a client asks ──

    def handle_message(self, address: str, args: list[tuple[str, Any]]) -> list[Message] | None:
        _, prefix, *path = address.split("/")
        kind = path.pop(0) if prefix == "core" and path else ""
        value = args[0][1] if args else None
        if kind == "hello":
            return [(address, [])]
        asked = {"pb": self._playbacks, "dmx": self._dmx, "blink": self._blink}.get(kind)
        if asked is None:
            return None
        self._answering = True
        try:
            return self._notices(asked(path, value))
        finally:
            self._answering = False

    def _blink(self, path: list[str], value: Any) -> list[str]:
        return self._keep("identify_count", self.state["identify_count"] + 1)

    def _dmx(self, path: list[str], value: Any) -> list[str]:
        self._channels[int(path[0])] = int(value)
        return self._keep("dmx", ", ".join(f"{channel}={level}" for channel, level in sorted(self._channels.items())))

    def _playbacks(self, path: list[str], value: Any) -> list[str]:
        """One playback (``["3", "go+"]``), or the masters (``["intensity"]``)."""
        *number, action = path
        if number:
            return self._playback(f"playback.{int(number[0])}.", action, value)
        if action == "release":
            return [key for n in PLAYBACKS for key in self._playback(f"playback.{n}.", action, None)]
        return self._keep(f"master_{action}", value)

    def _playback(self, playback: str, action: str, value: Any) -> list[str]:
        if action == "release":
            return self._keep(playback + "active", False)
        if action in ("intensity", "rate"):
            return self._keep(playback + action, value)
        now = int(self.state[playback + "cue"])
        cue = {"go+": min(LAST_CUE, now + 1), "go-": max(1, now - 1), "jump": value}[action]
        return self._keep(playback + "active", True) + self._keep(playback + "cue", int(cue))

    def _keep(self, key: str, value: Any) -> list[str]:
        self.set_state(key, value)
        return [key]

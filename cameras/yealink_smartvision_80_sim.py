"""Simulate one SmartVision 80 over Socket or HTTPS.

Preset 1 holds the starting shot. Adjust the position and microphone
controls to simulate an external change. The password "invalid" fails.
"""

from __future__ import annotations

import json
import math
import time

from openavc.simulator.http_simulator import HTTPSimulator
from openavc.simulator.tcp_simulator import TCPSimulator

_SOCKET = {
    "camera get position": ("GET", "camera/position"),
    "audio get mic-mute": ("GET", "audio/mute"),
    "audio set mute": ("POST", "audio/mute"),
    "camera move": ("POST", "camera/move"),
    "camera zoom": ("POST", "camera/zoom"),
    "camera set position": ("POST", "camera/position"),
    "camera recall preset": ("POST", "camera/preset/recall"),
    "camera set preset": ("POST", "camera/preset"),
    "camera set ai-mode": ("POST", "camera/ai-mode"),
}
_MODES = ("ptz", "auto-frame", "speaker-tracking", "presenter-tracking", "intellifocus")
_KEYS = {"x": "pan", "y": "tilt", "z": "zoom"}
_MOTION = {
    "up": ("y", 1),
    "down": ("y", -1),
    "left": ("x", -1),
    "right": ("x", 1),
    "in": ("z", -1),
    "out": ("z", 1),
}
_LIMITS = {"x": (0, 3360), "y": (0, 1890), "z": (-1890, 1890)}


def _error(code):
    return 200, {"status": 500 if code in (10007, 10009) else 404, "data": {"error-code": code}}


def _success(data=None):
    return 200, {"status": 200, "data": data} if data is not None else {"status": 200}


def _parameters(body):
    params = json.loads(body or "{}")
    if not isinstance(params, dict):
        raise TypeError("Expected a JSON object")
    return params


class YealinkSmartVision80Simulator(HTTPSimulator, TCPSimulator):
    """Only the API chosen in the device settings listens."""

    SIMULATOR_INFO = {  # noqa: RUF012 - read from the literal
        "driver_id": "yealink_smartvision_80",
        "name": "Yealink SmartVision 80 Simulator",
        "category": "camera",
        "transport": "tcp",
        "default_port": 6024,
        "delimiter": "\r\n",
        "initial_state": {
            "pan": 1050.5,
            "tilt": 500.0,
            "zoom": -280.0,
            "move": "stop",
            "lens": "stop",
            "mode": "ptz",
            "mic_muted": False,
            "last_preset": "",
            "last_action": "",
            "socket_auth": False,
            "expire_token": False,
            "busy": False,
        },
        "controls": [
            {"type": "slider", "key": "pan", "label": "Pan (X)", "min": 0, "max": 3360, "step": 0.5},
            {"type": "slider", "key": "tilt", "label": "Tilt (Y)", "min": 0, "max": 1890, "step": 0.5},
            {"type": "slider", "key": "zoom", "label": "Zoom (Z)", "min": -1890, "max": 1890, "step": 0.5},
            {"type": "toggle", "key": "mic_muted", "label": "Microphone muted"},
            {"type": "indicator", "key": "move", "label": "Pan and tilt"},
            {"type": "indicator", "key": "lens", "label": "Zoom direction"},
            {"type": "indicator", "key": "mode", "label": "Framing mode"},
            {"type": "indicator", "key": "last_preset", "label": "Last preset action"},
            {"type": "indicator", "key": "last_action", "label": "Last change"},
            {"type": "toggle", "key": "busy", "label": "Refuse changes while busy"},
            {"type": "toggle", "key": "socket_auth", "label": "Require password on next Socket connection"},
            {"type": "toggle", "key": "expire_token", "label": "Expire HTTPS session on next request"},
        ],
        "delays": {"command_response": 0.01},
    }

    def __init__(self, device_id, config=None):
        cfg = dict(config or {})
        self._socket = (cfg.get("transport") or self.SIMULATOR_INFO["transport"]) == "tcp"
        cfg["tls"] = not self._socket
        super().__init__(device_id, cfg)
        self.set_state("socket_auth", bool(cfg.get("password")))
        self._sessions = 0
        self._token = ""
        self._motion = {}
        self._presets = {1: self._position()}

    @property
    def transport(self):
        return "tcp" if self._socket else "http"

    async def start(self, port):
        if self._socket:
            await TCPSimulator.start(self, port)
        else:
            await self.start_http_server(port)

    async def stop(self):
        if self._socket:
            await TCPSimulator.stop(self)
        else:
            await self.stop_http_server()

    def log_protocol(self, direction, data, client_id=""):
        if "/authentication" in str(data) or '"token"' in str(data):
            data = "SmartVision 80 authentication"
        super().log_protocol(direction, data, client_id)

    def _accept(self, password):
        expected = self.config.get("password")
        return (
            isinstance(password, str)
            and bool(password)
            and password != "invalid"
            and (not expected or expected == password)
        )

    async def authenticate_client(self, reader, writer, client_id):
        if self.get_state("socket_auth"):
            writer.write(b"Password:\r\n")
            await writer.drain()
            raw = await reader.readline()
            if not self._accept(raw.rstrip(b"\r\n").decode("utf-8", "replace")):
                writer.write(b"Invalid Password!\r\nPassword:\r\n")
                await writer.drain()
                return False
        writer.write(b"welcome yealink centralcontrol\r\n")
        await writer.drain()
        return True

    def handle_command(self, data):
        text = data.decode("utf-8", "replace").strip()
        prefix, opening, payload = text.partition("{")
        command = prefix.strip()
        if command not in _SOCKET:
            return b"Unknown command\r\n"
        try:
            params = json.loads(opening + payload) if opening else {}
            method, path = _SOCKET[command]
            result = self._dispatch(method, path, params)
        except (KeyError, TypeError, ValueError, OverflowError):
            return b"Invalid parameter\r\n"
        reply = params if method == "POST" else result
        return (command + " " + json.dumps(reply) + "\r\n").encode()

    def handle_request(self, method, path, headers, body):
        if not path.startswith("/centralcontrol/"):
            return 404, {}
        try:
            params = _parameters(body)
            route = path.removeprefix("/centralcontrol/")
            if route == "authentication" and method == "POST":
                return self._login(params)
            if not self._authorized(headers):
                return _error(10009)
            return self._authenticated_request(method, route, params)
        except (KeyError, ValueError, TypeError):
            return _error(10003)

    def _authenticated_request(self, method, route, params):
        if self.get_state("busy") and method == "POST":
            return _error(10004)
        return _success(self._dispatch(method, route, params))

    def _authorized(self, headers):
        if self.get_state("expire_token"):
            self._token = ""
            self.set_state("expire_token", False)
        return self._token and headers.get("Authorization") == "Bearer " + self._token

    def _login(self, params):
        if not self._accept(params.get("password")):
            return _error(10007)
        self._sessions += 1
        self._token = f"simulation-{self._sessions}"
        return _success({"token": self._token})

    def _read(self, path, params):
        if params:
            raise ValueError("Unexpected query parameters")
        if path == "camera/position":
            return self._position()
        if path == "audio/mute":
            return {"status": "on" if self.get_state("mic_muted") else "off"}
        raise ValueError("No such query")

    def _position(self):
        now = time.monotonic()
        for key, ((axis, sign), started) in self._motion.items():
            low, high = _LIMITS[axis]
            value = self.get_state(_KEYS[axis]) + (now - started) * sign * 300
            self.set_state(_KEYS[axis], round(min(high, max(low, value)), 3))
            self._motion[key] = ((axis, sign), now)
        return {axis: float(self.get_state(key)) for axis, key in _KEYS.items()}

    def _motion_command(self, path, direction):
        self._position()
        if direction == "stop":
            self._motion.pop(path, None)
        else:
            movement = _MOTION[direction]
            if (movement[0] == "z") != (path == "camera/zoom"):
                raise ValueError("Wrong direction for this control")
            self._motion[path] = (movement, time.monotonic())
        self.set_state("lens" if path == "camera/zoom" else "move", direction)

    def _preset(self, path, slot):
        if type(slot) is not int or not 1 <= slot <= 99:
            raise ValueError("Invalid preset")
        if path == "camera/preset":
            self._presets[slot] = self._position()
            self.set_state("last_preset", f"Saved {slot}")
        else:
            self._set_position(self._presets[slot])
            self.set_state("last_preset", f"Recalled {slot}")

    def _set_position(self, params):
        values = {key: params[axis] for axis, key in _KEYS.items()}
        if not all(isinstance(n, float) and math.isfinite(n) for n in values.values()):
            raise ValueError("Expected decimal coordinates")
        self._motion.clear()
        self.set_state("move", "stop")
        self.set_state("lens", "stop")
        for key, value in values.items():
            self.set_state(key, value)

    def _change(self, path, p):
        if path == "audio/mute":
            self.set_state("mic_muted", {"on": True, "off": False}[p["status"]])
        elif path in ("camera/move", "camera/zoom"):
            self._motion_command(path, p["direction"])
        elif path == "camera/position":
            self._set_position(p)
        elif path in ("camera/preset", "camera/preset/recall"):
            self._preset(path, p["id"])
        elif path == "camera/ai-mode":
            self._set_mode(p["type"])
        else:
            raise ValueError("Unknown camera control")

    def _set_mode(self, mode):
        if mode not in _MODES:
            raise ValueError("Unknown tracking mode")
        self.set_state("mode", mode)

    def _dispatch(self, method, path, p):
        if not isinstance(p, dict) or "sn" in p:
            raise ValueError("Use direct camera commands")
        if method == "GET":
            return self._read(path, p)
        if method != "POST" or self.get_state("busy"):
            raise ValueError("Request not accepted")
        self._change(path, p)
        self.set_state("last_action", path)

"""Yealink AVHub with up to nine cameras and one saved shot per camera.

The selected API determines the server. Set a password to enable the
Socket prompt or to sign in over HTTPS. The password "invalid" always
fails. The simulator can expire HTTPS sessions and refuse writes.
"""

from __future__ import annotations

import json
import math
import time

from openavc.simulator.http_simulator import HTTPSimulator
from openavc.simulator.tcp_simulator import TCPSimulator

_CAMERAS = ["806009E070000512", "806007D120000442", *[f"AVHCAM{n:02d}" for n in range(3, 10)]]
_SOCKET = {
    "camera get list": ("GET", "camera/list"),
    "camera get position": ("GET", "camera/position"),
    "audio get mic-mute": ("GET", "audio/mute"),
    "audio set mute": ("POST", "audio/mute"),
    "camera move": ("POST", "camera/move"),
    "camera zoom": ("POST", "camera/zoom"),
    "camera set position": ("POST", "camera/position"),
    "camera recall preset": ("POST", "camera/preset/recall"),
    "camera set preset": ("POST", "camera/preset"),
    "camera set ai-mode": ("POST", "camera/ai-mode"),
    "camera set multi-camera-tracking-function": ("POST", "camera/multi-camera-tracking-function"),
    "camera set active": ("POST", "camera/active"),
    "camera-layout set position": ("POST", "camera-layout/position"),
}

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


class YealinkAVHubSimulator(HTTPSimulator, TCPSimulator):
    """Serve only the protocol chosen for the simulated hub."""

    SIMULATOR_INFO = {  # noqa: RUF012 - the catalog reads this literal
        "driver_id": "yealink_avhub",
        "name": "Yealink AVHub Simulator",
        "category": "video",
        "transport": "tcp",
        "default_port": 6024,
        "delimiter": "\r\n",
        "initial_state": {
            "mic_muted": False,
            "tracking": "close",
            "expire_token": False,
            "busy": False,
            "last_camera": "",
            "last_action": "",
            "last_preset": "",
            "socket_auth": False,
            "camera_count": 2,
            "active_camera": "",
            "layout": "",
            "camera_mode": "",
        },
        "controls": [
            {"type": "toggle", "key": "mic_muted", "label": "Microphone muted"},
            {
                "type": "slider",
                "key": "camera_count",
                "label": "Connected cameras",
                "min": 0,
                "max": 9,
                "step": 1,
            },
            {"type": "toggle", "key": "expire_token", "label": "Expire HTTPS session on next request"},
            {"type": "toggle", "key": "socket_auth", "label": "Require password on next Socket connection"},
            {"type": "toggle", "key": "busy", "label": "Refuse changes while busy"},
            {"type": "indicator", "key": "last_camera", "label": "Last camera controlled"},
            {"type": "indicator", "key": "last_action", "label": "Last change"},
            {"type": "indicator", "key": "last_preset", "label": "Last preset"},
            {"type": "indicator", "key": "tracking", "label": "Tracking"},
            {"type": "indicator", "key": "active_camera", "label": "Active camera"},
            {"type": "indicator", "key": "camera_mode", "label": "Last framing choice"},
            {"type": "indicator", "key": "layout", "label": "Camera positions (left, top, width, height)"},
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
        self._positions = {
            sn: {"x": 1050.5 + i * 100, "y": 500.0, "z": 50.5} for i, sn in enumerate(_CAMERAS)
        }
        self._motion = {}
        self._presets = {(sn, 1): dict(pos) for sn, pos in self._positions.items()}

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
            data = "AVHub authentication"
        super().log_protocol(direction, data, client_id)

    def _accept(self, password):
        expected = self.config.get("password")
        return bool(password) and password != "invalid" and (not expected or expected == password)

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
        except (KeyError, TypeError, ValueError):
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

    def _cameras(self):
        return _CAMERAS[: int(self.get_state("camera_count"))]

    def _named(self, p):
        serial = p["sn"]
        if serial not in self._cameras():
            raise ValueError("Camera not connected")
        return serial

    def _read(self, path, p):
        if path == "camera/list":
            return {"sn-list": self._cameras()}
        if path == "camera/position":
            return self._position(self._named(p))
        if path == "audio/mute":
            return {"status": "on" if self.get_state("mic_muted") else "off"}
        raise ValueError("Unknown query")

    def _position(self, sn):
        pos = self._positions[sn]
        now = time.monotonic()
        for key in ("camera/move", "camera/zoom"):
            moving = self._motion.get((sn, key))
            if moving:
                (axis, sign), started = moving
                low, high = _LIMITS[axis]
                delta = (now - started) * sign * 300
                pos[axis] = round(min(high, max(low, pos[axis] + delta)), 3)
                self._motion[sn, key] = ((axis, sign), now)
        return dict(pos)

    def _motion_command(self, sn, path, direction):
        self._position(sn)
        if direction == "stop":
            self._motion.pop((sn, path), None)
            return
        movement = _MOTION[direction]
        if (movement[0] == "z") != (path == "camera/zoom"):
            raise ValueError("Wrong axis")
        self._motion[sn, path] = (movement, time.monotonic())

    def _preset(self, sn, path, slot):
        if not 1 <= slot <= 9:
            raise ValueError("Invalid preset")
        if path == "camera/preset":
            self._presets[sn, slot] = self._position(sn)
        else:
            self._set_position(sn, self._presets[sn, slot])
        self.set_state("last_preset", f"{sn} {slot}")

    def _set_position(self, sn, p):
        position = {axis: p[axis] for axis in _LIMITS}
        if not all(isinstance(v, float) and math.isfinite(v) for v in position.values()):
            raise ValueError("Coordinates must include decimal points")
        for key in ("camera/move", "camera/zoom"):
            self._motion.pop((sn, key), None)
        self._positions[sn] = position

    def _camera_change(self, path, p):
        sn = self._named(p)
        if path in ("camera/move", "camera/zoom"):
            self._motion_command(sn, path, p["direction"])
        elif path == "camera/position":
            self._set_position(sn, p)
        elif path in ("camera/preset", "camera/preset/recall"):
            self._preset(sn, path, p["id"])
        elif path == "camera/active":
            self.set_state("active_camera", sn)
        elif path == "camera/ai-mode":
            self.set_state("camera_mode", f"{sn} {p['type']}")
        else:
            raise ValueError("Unknown camera command")
        self.set_state("last_camera", sn)

    def _layout(self, positions):
        if not positions:
            raise ValueError("Missing camera positions")
        frames = {}
        for rect in positions:
            serial = self._named(rect)
            if serial in frames:
                raise ValueError("Duplicate camera")
            frames[serial] = self._frame(rect)
        self.set_state("layout", " | ".join(f"{sn} {frame}" for sn, frame in frames.items()))

    def _frame(self, rect):
        width, height = (3840, 2160) if self.config.get("layout_canvas") == "4k" else (1920, 1080)
        coords = [rect[k] for k in ("left", "top", "width", "height")]
        if not all(type(value) is int for value in coords):
            raise ValueError("Use integer pixels")
        x, y, w, h = coords
        if not (0 <= x < x + w <= width and 0 <= y < y + h <= height):
            raise ValueError("Outside the canvas")
        return ", ".join(map(str, coords))

    def _tracking(self, p):
        mode = p["type"]
        if mode == "mic-camera-linkage":
            return p["miccamlinkage-program"]
        if mode == "multi-camera-intellifocus" and "multi-camera-intellifocus-info" in p:
            info = p["multi-camera-intellifocus-info"]
            orientation = info["layout_ornt"]
            key = {"horizontal": "hor_display_number", "vertical": "ver_display_number"}[orientation]
            choices = (1, 4) if orientation == "horizontal" else (1, 2, 3, 4)
            if info[key] not in choices:
                raise ValueError("Unsupported speaker count")
            return f"IntelliFocus {orientation} {info[key]}"
        return mode

    def _dispatch(self, method, path, p):
        if method == "GET":
            return self._read(path, p)
        if method != "POST" or self.get_state("busy"):
            raise ValueError("Request not accepted")
        self._change(path, p)
        self.set_state("last_action", path)

    def _change(self, path, p):
        if path == "audio/mute":
            self.set_state("mic_muted", {"on": True, "off": False}[p["status"]])
        elif path == "camera-layout/position":
            self._layout(p["position-list"])
        elif path == "camera/multi-camera-tracking-function":
            self.set_state("tracking", self._tracking(p))
        else:
            self._camera_change(path, p)

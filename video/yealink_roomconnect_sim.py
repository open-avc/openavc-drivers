"""RoomConnect with two cameras, an AVHub and a BYOD extender.

Choose the control API in the device settings. HTTPS sessions can be
expired from the simulator. Socket starts without a prompt when no
password is configured. Its switch applies at the next connection. A configured
password must match, and "invalid" always fails.
"""

from __future__ import annotations

import json
import math
import time

from openavc.simulator.http_simulator import HTTPSimulator
from openavc.simulator.tcp_simulator import TCPSimulator

_FRONT = "YRC0001"
_REAR = "YRC0002"
_EXTENDER = "YRC0003"
_HUB = "YRC0004"
_CAMERA = {
    _FRONT: ("UVC86", "Front", "192.0.2.11"),
    _REAR: ("SmartVision 80", "Rear", "192.0.2.12"),
}

# Socket replies repeat the command before the JSON object.
_SOCKET = {
    "system get devices": ("GET", "system/devices"),
    "camera get list": ("GET", "camera/list"),
    "camera get detail": ("GET", "camera/detail"),
    "camera get position": ("GET", "camera/position"),
    "audio get volume": ("GET", "audio/volume"),
    "audio get mic-mute": ("GET", "audio/mute"),
    "byod get extender-status": ("GET", "byod/extender-status"),
    "audio set mute": ("POST", "audio/mute"),
    "audio set volume": ("POST", "audio/volume"),
    "camera move": ("POST", "camera/move"),
    "camera zoom": ("POST", "camera/zoom"),
    "camera set position": ("POST", "camera/position"),
    "camera recall preset": ("POST", "camera/preset/recall"),
    "camera set preset": ("POST", "camera/preset"),
    "camera set ai-mode": ("POST", "camera/ai-mode"),
    "camera keep-alive set switch": ("POST", "camera/keep-alive/switch"),
    "camera video-fence set switch": ("POST", "camera/video-fence/switch"),
    "camera set multi-camera-tracking-function": ("POST", "camera/multi-camera-tracking-function"),
    "camera-layout set type": ("POST", "camera-layout/type"),
    "camera-layout set position": ("POST", "camera-layout/position"),
    "audio input set gain": ("POST", "audio/input/gain"),
    "audio output set gain": ("POST", "audio/output/gain"),
    "audio input set noise-reduction": ("POST", "audio/input/noise-reduction"),
    "audio external-input set noise-reduction": ("POST", "audio/external-input/noise-reduction"),
    "audio input set echo-cancellation": ("POST", "audio/input/echo-cancellation"),
    "audio input set equalizer": ("POST", "audio/input/equalizer"),
    "audio output set equalizer": ("POST", "audio/output/equalizer"),
    "system get sys-info": ("GET", "get_system_info"),
    "network get info": ("GET", "get_network_info"),
    "bluetooth set": ("POST", "set_bluetooth"),
    "splitroom set status": ("POST", "splitroom/status"),
}

_AUDIO_PATHS = (
    "audio/input/gain",
    "audio/output/gain",
    "audio/input/noise-reduction",
    "audio/external-input/noise-reduction",
    "audio/input/echo-cancellation",
    "audio/input/equalizer",
    "audio/output/equalizer",
)

_MOTION = {
    "up": ("y", 1),
    "down": ("y", -1),
    "left": ("x", -1),
    "right": ("x", 1),
    "in": ("z", -1),
    "out": ("z", 1),
}
_LIMITS = {"x": (0, 3360), "y": (0, 1890), "z": (-1890, 0)}


def _error(code):
    return 200, {"status": 500 if code in (10007, 10009) else 404, "data": {"error-code": code}}


def _success(data=None):
    return 200, {"status": 200, "data": data} if data is not None else {"status": 200}


def _parameters(body):
    params = json.loads(body or "{}")
    if not isinstance(params, dict):
        raise TypeError("Expected a JSON object")
    return params


class YealinkRoomConnectSimulator(HTTPSimulator, TCPSimulator):
    """Serve only the protocol chosen for the simulated PC."""

    SIMULATOR_INFO = {  # noqa: RUF012 - the catalog reads this literal
        "driver_id": "yealink_roomconnect",
        "name": "Yealink RoomConnect Simulator",
        "category": "video",
        "transport": "tcp",
        "default_port": 6024,
        "delimiter": "\r\n",
        "initial_state": {
            "mic_muted": False,
            "volume": 35,
            "byod_status": "available",
            "rear_connected": True,
            "layout": "div2",
            "tracking": "close",
            "room_mode": 1,
            "expire_token": False,
            "busy": False,
            "last_camera": "",
            "last_action": "",
            "hub_connected": True,
            "bluetooth": False,
            "ring_volume": 25,
            "talk_volume": 35,
            "audio_change": "",
            "intellifocus": "",
            "last_preset": "",
            "socket_auth": False,
            "main_view": "",
            "inset_view": "",
        },
        "controls": [
            {"type": "toggle", "key": "mic_muted", "label": "Microphone muted"},
            {"type": "slider", "key": "volume", "label": "Volume", "min": 0, "max": 100, "step": 1},
            {
                "type": "select",
                "key": "byod_status",
                "label": "BYOD extender",
                "options": ["available", "in_use", "disconnected", "unknown"],
            },
            {"type": "toggle", "key": "hub_connected", "label": "AVHub connected"},
            {"type": "toggle", "key": "rear_connected", "label": "Rear camera connected"},
            {"type": "toggle", "key": "expire_token", "label": "Expire HTTPS session on next request"},
            {"type": "toggle", "key": "socket_auth", "label": "Require password on next Socket connection"},
            {"type": "toggle", "key": "busy", "label": "Refuse changes while busy"},
            {"type": "indicator", "key": "last_camera", "label": "Last camera controlled"},
            {"type": "indicator", "key": "last_action", "label": "Last change"},
            {"type": "indicator", "key": "last_preset", "label": "Last preset"},
            {"type": "indicator", "key": "layout", "label": "Layout"},
            {"type": "indicator", "key": "main_view", "label": "Main view"},
            {"type": "indicator", "key": "inset_view", "label": "Inset view"},
            {"type": "indicator", "key": "tracking", "label": "Tracking"},
            {"type": "indicator", "key": "ring_volume", "label": "Ring volume"},
            {"type": "indicator", "key": "talk_volume", "label": "Talk volume"},
            {"type": "indicator", "key": "audio_change", "label": "Last audio settings"},
            {"type": "indicator", "key": "bluetooth", "label": "Bluetooth"},
            {"type": "indicator", "key": "intellifocus", "label": "Speaker arrangement"},
            {"type": "indicator", "key": "room_mode", "label": "Room mode"},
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
            _FRONT: {"x": 1050.5, "y": 500.0, "z": -280.0},
            _REAR: {"x": 1680.0, "y": 945.0, "z": -150.0},
        }
        self._motion = {}
        self._presets = {(sn, 1): dict(pos) for sn, pos in self._positions.items()}
        self._slots = {0: _FRONT, 1: _REAR}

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
            data = "RoomConnect authentication"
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
        return [_FRONT, _REAR] if self.get_state("rear_connected") else [_FRONT]

    def _audio_devices(self):
        return self._cameras() + ([_HUB] if self.get_state("hub_connected") else [])

    def _device(self, sn):
        peripherals = {_HUB: "AVHub", _EXTENDER: "MVC-BYOD-Extender"}
        return {
            "model": peripherals[sn] if sn in peripherals else _CAMERA[sn][0],
            "serialnumber": sn,
            "hardware": "1.0",
            "firmware": "1.0.0",
            "macaddress": f"02:00:00:00:00:0{sn[-1]}",
        }

    def _named(self, p):
        serial = p["sn"]
        if serial not in self._cameras():
            raise ValueError("Camera not connected")
        return serial

    def _read(self, path, p):
        if path == "camera/list":
            return {"sn-list": self._cameras()}
        if path == "system/devices":
            return {"device-list": [self._device(sn) for sn in self._audio_devices() + [_EXTENDER]]}
        if path == "camera/detail":
            sn = self._named(p)
            return {"sn": sn, "name": _CAMERA[sn][1], "ip": _CAMERA[sn][2], "model": _CAMERA[sn][0]}
        if path == "camera/position":
            return self._position(self._named(p))
        if path in ("get_system_info", "get_network_info") and self._socket:
            return self._diagnostic(path)
        return self._audio_status(path, p)

    def _diagnostic(self, path):
        if path == "get_system_info":
            return {
                "model": "RoomConnect",
                "hardware": "1.0",
                "firmware": "2.40.0.25",
                "vendor": "Yealink",
                "macaddress": "02:00:00:00:00:10",
                "serialnumber": "YRC0010",
                "cc-version": "1.0.0.16",
            }
        return {
            "network-list": [
                {
                    "type": 0,
                    "port-type": 0,
                    "mode": 0,
                    "ip": "192.0.2.10",
                    "mask": "255.255.255.0",
                    "gateway": "192.0.2.1",
                    "primary-dns": "192.0.2.2",
                    "second-dns": "192.0.2.3",
                },
                {
                    "type": 0,
                    "port-type": 2,
                    "mode": 0,
                    "ip": "",
                    "mask": "",
                    "gateway": "",
                    "primary-dns": "",
                    "second-dns": "",
                },
            ]
        }

    def _audio_status(self, path, p):
        if path == "audio/mute":
            return {"status": "on" if self.get_state("mic_muted") else "off"}
        if path == "audio/volume":
            return {"value": self.get_state("volume")}
        if path == "byod/extender-status" and p["sn"] == _EXTENDER:
            return {"status": self.get_state("byod_status")}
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
        if not 1 <= slot <= (9 if sn == _FRONT else 99):
            raise ValueError("Invalid preset")
        if path == "camera/preset":
            self._presets[sn, slot] = self._position(sn)
        else:
            self._set_position(sn, self._presets[sn, slot])
        self.set_state("last_preset", f"{_CAMERA[sn][1]} {slot}")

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
        elif path == "camera-layout/position":
            self._slots[p["position"]] = sn
        else:
            self._mode(sn, path, p)
        self.set_state("last_camera", _CAMERA[sn][1])

    def _mode(self, sn, path, p):
        if path == "camera/ai-mode":
            self.set_state(f"{sn}.mode", p["type"])
        elif path in ("camera/keep-alive/switch", "camera/video-fence/switch"):
            self.set_state(f"{sn}.{path}", p["status"])
        else:
            raise ValueError("Unknown camera command")

    def _dispatch(self, method, path, p):
        if method == "GET":
            return self._read(path, p)
        if method != "POST" or self.get_state("busy"):
            raise ValueError("Request not accepted")
        self._change(path, p)
        self.set_state("last_action", path)

    def _change(self, path, p):
        if path in ("audio/mute", "set_bluetooth"):
            self._switch(path, p)
        elif path == "audio/volume":
            self._volume(p)
        elif path in _AUDIO_PATHS:
            self._tune_audio(path, p)
        elif path == "splitroom/status":
            self._room_change(p)
        else:
            self._video_change(path, p)

    def _switch(self, path, p):
        if path == "set_bluetooth" and not self._socket:
            raise ValueError("Socket required")
        key = {"audio/mute": "mic_muted", "set_bluetooth": "bluetooth"}[path]
        self.set_state(key, {"on": True, "off": False}[p["status"]])

    def _volume(self, p):
        if not 0 <= p["value"] <= 100:
            raise ValueError("Invalid volume")
        key = {None: "volume", "idle": "ring_volume", "talk": "talk_volume"}[p.get("type")]
        self.set_state(key, p["value"])

    def _tune_audio(self, path, p):
        serial = p["sn"]
        if serial not in self._audio_devices():
            raise ValueError("Audio device is disconnected")
        analog = {"line-value", "rca-value"}.intersection(p) if path == "audio/input/gain" else set()
        if analog and serial != _HUB:
            raise ValueError("Analog inputs require AVHub")
        key = f"{serial}.{path}"
        previous = self.get_state(key, {})
        self.set_state(key, {**previous, **p})
        self.set_state("audio_change", f"{path} {json.dumps(p)}")

    def _room_change(self, p):
        if not p["sn"] or p["value"] not in (1, 2, 3):
            raise ValueError("Invalid room mode")
        self.set_state("room_mode", p["value"])

    def _video_change(self, path, p):
        if path == "camera-layout/type":
            if p["type"] == "pip":
                self._slots[1] = self._named(p)
            views = p.get("pip-param", {})
            self.set_state("main_view", views.get("main-screen-type", ""))
            self.set_state("inset_view", views.get("second-screen-type", ""))
            self.set_state("layout", p["type"])
        elif path == "camera/multi-camera-tracking-function":
            self._tracking(p)
        else:
            self._camera_change(path, p)

    def _tracking(self, p):
        mode = p["type"]
        if mode == "mic-camera-linkage":
            self.set_state("microphone_program", p["miccamlinkage-program"])
        info = p.get("multi-camera-intellifocus-info")
        if info:
            orientation = info["layout_ornt"]
            field = {"horizontal": "hor_display_number", "vertical": "ver_display_number"}[orientation]
            self.set_state("intellifocus", f"{orientation} {info[field]}")
        self.set_state("tracking", mode)

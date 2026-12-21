"""Simulate one MeetingBar on the selected Socket or HTTPS connection.

Change call state to test automation, and adjust audio, HDMI or the
camera from outside the driver. Preset 1 starts with the initial shot.
The password "invalid" fails.
"""

from __future__ import annotations

import json
import math
import time

from openavc.simulator.http_simulator import HTTPSimulator
from openavc.simulator.tcp_simulator import TCPSimulator

_SOCKET = {
    "camera get position": ("GET", "camera/position"),
    "audio get mic-mute": ("GET", "audio/mic-mute"),
    "button": ("POST", "button"),
    "camera move": ("POST", "camera/move"),
    "camera zoom": ("POST", "camera/zoom"),
    "camera set position": ("POST", "camera/position"),
    "camera recall preset": ("POST", "camera/preset/recall"),
    "camera set preset": ("POST", "camera/preset"),
    "camera set ai-mode": ("POST", "camera/ai-mode"),
    "system get version": ("GET", "system/version"),
    "system get status": ("GET", "system/status"),
    "call get state": ("GET", "system/call-state"),
    "system get devices": ("GET", "system/devices"),
    "system get uptime": ("GET", "system/uptime"),
    "system get cpu-info": ("GET", "system/cpu-info"),
    "system get memory-info": ("GET", "system/memory-info"),
    "diagnostics get alert": ("GET", "diagnostics/alert"),
    "audio get volume": ("GET", "audio/volume"),
    "audio get source-info": ("GET", "audio/source-info"),
    "camera get list": ("GET", "camera/list"),
    "camera get detail": ("GET", "camera/detail"),
    "meeting-platform get current-mode": ("GET", "meeting-platform/current-mode"),
    "meeting-platform get mode-list": ("GET", "meeting-platform/mode-list"),
    "app info": ("GET", "app/info"),
    "app get foreground": ("GET", "app/foreground"),
    "phiysical-interface get list": ("GET", "phiysical-interface/list"),
    "system set status": ("POST", "system/status"),
    "audio set volume": ("POST", "audio/volume"),
    "audio set input-source": ("POST", "audio/input-source"),
    "audio set output-source": ("POST", "audio/output-source"),
    "bluetooth set": ("POST", "bluetooth"),
    "meeting-platform set": ("POST", "meeting-platform"),
    "app start": ("POST", "app/start"),
    "phiysical-interface set enable": ("POST", "phiysical-interface/enable"),
}
_MODES = (
    "ptz",
    "auto-frame",
    "speaker-tracking",
    "view-cropping",
    "multi-screen",
    "pip",
    "smart-gallery",
    "multi-pip",
    "presenter-tracking",
    "intellifocus",
    "virtual-background",
    "multi-stream-intelliframe",
)
_APPS = {"com.yealink.byod": "BYOD", "us.zoom.zoompresence": "Zoom Rooms"}
_PLATFORMS = ["zoom", "byod", "general"]
_INPUTS = ["AUTO", "LINE", "WIRED_MIC", "BUILT_IN"]
_OUTPUTS = ["AUTO", "HDMI", "BUILT_IN"]
_SN = "803032E070000031"


def _app(key):
    return {"id": key, "name": _APPS[key], "version": "1.0"}


def _require(choice, available):
    if choice not in available:
        raise ValueError("Unsupported option")
    return choice


def _switch(value):
    return {"on": True, "off": False}[value]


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


class YealinkMeetingBarSimulator(HTTPSimulator, TCPSimulator):
    """Only the API chosen in the device settings listens."""

    SIMULATOR_INFO = {  # noqa: RUF012 - read from the literal
        "driver_id": "yealink_meetingbar",
        "name": "Yealink MeetingBar Simulator",
        "category": "video",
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
            "model": "A40",
            "call_state": "idle",
            "platform": "zoom",
            "volume": 5,
            "talk_volume": 8,
            "awake": True,
            "hdmi_connected": False,
            "hdmi_enabled": True,
            "app": "us.zoom.zoompresence",
            "audio_input": "AUTO",
            "audio_output": "AUTO",
            "bluetooth": "off",
        },
        "controls": [
            {
                "key": "model",
                "type": "select",
                "label": "Model at connect",
                "options": ["A10", "A25", "A30", "A40", "A50"],
            },
            {
                "key": "call_state",
                "type": "select",
                "label": "Call state",
                "options": ["idle", "incoming", "incall"],
            },
            {
                "key": "platform",
                "type": "select",
                "label": "Meeting platform",
                "options": ["zoom", "byod", "general"],
            },
            {"key": "volume", "type": "slider", "label": "Volume", "min": 0, "max": 15, "step": 1},
            {
                "key": "talk_volume",
                "type": "slider",
                "label": "Call volume (HTTPS)",
                "min": 0,
                "max": 15,
                "step": 1,
            },
            {"key": "awake", "type": "toggle", "label": "Awake"},
            {"key": "hdmi_connected", "type": "toggle", "label": "HDMI input connected"},
            {"key": "hdmi_enabled", "type": "toggle", "label": "HDMI input enabled"},
            {"key": "app", "type": "indicator", "label": "Foreground package"},
            {"key": "audio_input", "type": "indicator", "label": "Audio input"},
            {"key": "audio_output", "type": "indicator", "label": "Audio output"},
            {"key": "bluetooth", "type": "indicator", "label": "Bluetooth"},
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
            data = "MeetingBar authentication"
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
            params = _parameters(opening + payload)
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

    def _call(self):
        state = self.get_state("call_state")
        app = _app(self.get_state("app")) if state != "idle" else {"id": "", "name": "", "version": ""}
        key = "call-status" if self._socket else "call-state"
        return {key: state, "app-info": app}

    def _ports(self, p):
        _require(p["type"], ["ALL"])
        port = {
            "id": 0,
            "name": "HDMI_IN",
            "type": "VIDEO",
            "connected": self.get_state("hdmi_connected"),
            "status": "on" if self.get_state("hdmi_enabled") else "off",
        }
        return {"interface-list": [port]}

    def _version(self):
        return {
            "model": "MeetingBar " + self.get_state("model"),
            "firmware": "1.0",
            "hardware": "1.0",
            "serialnumber": "SIM01",
            "cc-version": "1.0",
        }

    def _volume_key(self, p):
        if "type" not in p:
            return "volume"
        if self._socket:
            raise ValueError("Use default volume")
        return {"idle": "volume", "talk": "talk_volume"}[p["type"]]

    def _detail(self, p):
        _require(p["sn"], [_SN])
        return {"name": "Front", "model": "Camera", "sn": _SN, "firmware": "1.0"}

    def _read(self, path, p):
        queries = {
            "camera/position": self._position,
            "camera/list": lambda: {"sn-list": _SN if self._socket else [_SN]},
            "camera/detail": lambda: self._detail(p),
            "system/version": self._version,
            "system/status": lambda: {"status": "wake-up" if self.get_state("awake") else "sleeping"},
            "system/devices": lambda: {
                "device-list": [{"model": "Camera", "serialnumber": _SN, "firmware": "1.0"}]
            },
            "system/call-state": self._call,
            "system/uptime": lambda: {"value": 840},
            "system/cpu-info": lambda: {"cpu-usage": 25, "cpu-temp": 42},
            "system/memory-info": lambda: {"memory-usage": 20},
            "diagnostics/alert": lambda: {"alert-list": []},
            "audio/mic-mute": lambda: {"status": "on" if self.get_state("mic_muted") else "off"},
            "audio/volume": lambda: {"value": self.get_state(self._volume_key(p))},
            "audio/source-info": lambda: {"input-source": _INPUTS, "output-source": _OUTPUTS},
            "app/info": lambda: {"app-list": [_app(key) for key in _APPS]},
            "app/foreground": lambda: _app(self.get_state("app")),
            "meeting-platform/mode-list": lambda: {"mode-list": _PLATFORMS},
            "meeting-platform/current-mode": lambda: {"name": self.get_state("platform")},
            "phiysical-interface/list": lambda: self._ports(p),
        }
        return queries[path]()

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

    def _set_mode(self, mode):
        choices = _MODES[:6] if self.get_state("model") == "A10" else _MODES
        if self._socket:
            choices = [v.replace("intellifocus", "intelli-focus") for v in choices if v not in _MODES[10:]]
        self.set_state("mode", _require(mode, choices))

    def _set_volume(self, p):
        value = p["value"]
        if type(value) is not int or not 0 <= value <= 15:
            raise ValueError("Level out of range")
        self.set_state(self._volume_key(p), value)

    def _button(self, p):
        _require(p["key"], ["mute"])
        self.set_state("mic_muted", not self.get_state("mic_muted"))

    def _set_port(self, p):
        _require((p["name"], p["id"]), [("HDMI_IN", 0)])
        self.set_state("hdmi_enabled", _switch(p["status"]))

    def _power(self, status):
        self.set_state("awake", {"wake-up": True, "sleeping": False, "reboot": True}[status])

    def _change(self, path, p):
        writes = {
            "system/status": lambda: self._power(p["status"]),
            "button": lambda: self._button(p),
            "audio/volume": lambda: self._set_volume(p),
            "audio/input-source": lambda: self.set_state("audio_input", _require(p["type"], _INPUTS)),
            "audio/output-source": lambda: self.set_state("audio_output", _require(p["type"], _OUTPUTS)),
            "camera/move": lambda: self._motion_command(path, p["direction"]),
            "camera/zoom": lambda: self._motion_command(path, p["direction"]),
            "camera/position": lambda: self._set_position(p),
            "camera/preset": lambda: self._preset(path, p["id"]),
            "camera/preset/recall": lambda: self._preset(path, p["id"]),
            "camera/ai-mode": lambda: self._set_mode(p["type"]),
            "meeting-platform": lambda: self.set_state("platform", _require(p["type"], _PLATFORMS)),
            "app/start": lambda: self.set_state("app", _require(p["id"], _APPS)),
            "bluetooth": lambda: self.set_state("bluetooth", _require(p["status"], ["on", "off"])),
            "phiysical-interface/enable": lambda: self._set_port(p),
        }
        writes[path]()

    def _permitted(self, method, path):
        if self._socket or self.get_state("model") != "A50":
            return True
        return (method, path) not in (
            ("POST", "system/status"),
            ("GET", "system/memory-info"),
            ("GET", "app/info"),
        )

    def _dispatch(self, method, path, p):
        if not self._permitted(method, path):
            raise ValueError("Unavailable operation")
        if "sn" in p:
            _require(p["sn"], [_SN])
        if method == "GET":
            return self._read(path, p)
        if method != "POST" or self.get_state("busy"):
            raise ValueError("Request not accepted")
        self._change(path, p)
        self.set_state("last_action", path)

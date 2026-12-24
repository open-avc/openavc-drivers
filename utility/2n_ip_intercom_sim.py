"""2N IP station simulator with separate contacts, relay outputs and calls.

One internal camera offers a test frame. IP Verso 2.0 simulates an installed
display module. The physical door changes only from the operator controls.
"""

import asyncio
import base64
import hashlib
import secrets
import time
from typing import ClassVar
from urllib.parse import parse_qsl
from urllib.request import parse_http_list, parse_keqv_list

from aiohttp import web
from openavc.simulator.http_simulator import HTTPSimulator

_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDABgREhUSDxgVFBUbGhgdJDwnJCEhJEo1OCw8WE1cW1ZNVVNhbYt2YWeDaFNV"
    "eaV6g4+UnJ2cXnSrt6mXtYuZnJX/2wBDARobGyQgJEcnJ0eVZFVklZWVlZWVlZWVlZWVlZWVlZWVlZWVlZWVlZWVlZWV"
    "lZWVlZWVlZWVlZWVlZWVlZWVlZX/wAARCAB4AKADASIAAhEBAxEB/8QAFgABAQEAAAAAAAAAAAAAAAAAAAIG/8QAFRAB"
    "AQAAAAAAAAAAAAAAAAAAABH/xAAXAQEBAQEAAAAAAAAAAAAAAAAAAQIF/8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAwD"
    "AQACEQMRAD8AzUIqEdNhMIqEBMIqEBMIqEBMIqEBMIqEBMIqEBMIqEBMIqEBMIqEBUIqEBMIqEBMIqEBMIqEBMIqEBMI"
    "qEBMIqEBMIqEBMIqEBMIqEBUIuEFRCLhARCLhARCLhARCLhARCLhARCLhARCLhARCLhARCLhAVCKhEEwioQEwioQEwio"
    "QEwioQEwioQEwioQEwioQEwioQEwioQFQioQEwioQEwioQEwioQEwioQEwioQEwioQEwioQEwioQEwioQFQioQVMIqEB"
    "MIqEBMIqEBMIqEBMIqEBMIqEBMIqEBMIqEBMIqEBUIqEQTCKhATCKhATCKhATCKhATCKhATCKhATCKhATCKhATCKhAVC"
    "AKQgAQgAQgAQgAQgAQgAQgAQgAQgA//Z"
)
_CHANGES = {"door": "DoorStateChanged", "held_alarm": "DoorOpenTooLong",
            "alarm": "UnauthorizedDoorOpen", "tamper": "TamperSwitchActivated",
            "motion": "MotionDetected", "noise": "NoiseDetected", "call": "CallStateChanged",
            "registered": "RegistrationStateChanged", "input": "InputChanged", "output": "OutputChanged",
            "active": "SwitchStateChanged"}
_EVENTS = [*_CHANGES.values(), "AudioLoopTest"]


def _error(code):
    return {"success": False, "error": {"code": code}}


def _ok(result=None):
    return {"success": True} if result is None else {"success": True, "result": result}


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _digest(auth, request, config, nonce):
    username, password = config.get('username', ''), config['password']
    method, uri = request.method, request.raw_path
    fields = parse_keqv_list(parse_http_list(auth[7:]))
    expected = {"username": username, "nonce": nonce, "realm": "2N", "uri": uri, "qop": "auth"}
    if any(fields.get(k) != v for k, v in expected.items()):
        return False
    a1 = _sha(f"{username}:2N:{password}")
    a2 = _sha(f"{method}:{uri}")
    answer = _sha(f"{a1}:{nonce}:{fields['nc']}:{fields['cnonce']}:auth:{a2}")
    return secrets.compare_digest(fields["response"], answer)


def _authorize(config, request, nonce):
    password = config.get("password")
    if not password or request.path == "/api/system/info":
        return None
    username = config.get("username", "")
    auth = request.headers.get("Authorization", "")
    if config.get("auth_type") == "basic":
        expected = base64.b64encode(f"{username}:{password}".encode()).decode()
        return None if auth == "Basic " + expected else 'Basic realm="2N"'
    if auth.startswith("Digest ") and _digest(auth, request, config, nonce):
        return None
    return f'Digest realm="2N", nonce="{nonce}", algorithm=SHA-256, qop="auth"'


class TwoNIntercomSimulator(HTTPSimulator):
    SIMULATOR_INFO: ClassVar[dict] = {
        "driver_id": "2n_ip_intercom", "name": "2N IP Intercom Simulator", "category": "utility",
        "transport": "http", "default_port": 443,
        "initial_state": {
            "model": "IP Verso 2.0", "door": "closed", "held_alarm": False, "alarm": False,
            "tamper": False, "motion": False, "noise": False, "active": False, "locked": False,
            "held": False, "input": False, "output": False, "call": "idle", "registered": True,
            "allow_grant": False, "read_only": False, "logging": True, "image": False,
            "entry": False, "exit": False, "last_trigger": "", "restarts": 0,
        },
        "controls": [
            {"type": "select", "key": "model", "label": "Model (reconnect after changing)",
             "options": ["IP Verso 2.0", "IP Force 2.0", "IP Style"]},
            {"type": "select", "key": "call", "label": "Call",
             "options": ["idle", "incoming", "outgoing", "connected"]},
            {"type": "toggle", "key": "registered", "label": "SIP Registered"},
            {"type": "select", "key": "door", "label": "Door Contact", "options": ["opened", "closed"]},
            {"type": "toggle", "key": "held_alarm", "label": "Door Open Too Long"},
            {"type": "toggle", "key": "alarm", "label": "Unauthorized Door Opening"},
            {"type": "toggle", "key": "tamper", "label": "Cover Removed"},
            {"type": "toggle", "key": "motion", "label": "Motion"},
            {"type": "toggle", "key": "noise", "label": "Noise"},
            {"type": "toggle", "key": "input", "label": "Input 1"},
            {"type": "toggle", "key": "output", "label": "Relay 1"},
            {"type": "toggle", "key": "active", "label": "Switch 1"},
            {"type": "toggle", "key": "allow_grant", "label": "Allow User Access Requests"},
            {"type": "toggle", "key": "read_only", "label": "Monitoring Rights Only"},
            {"type": "toggle", "key": "logging", "label": "Logging Enabled"},
        ],
    }

    def __init__(self, device_id, config=None):
        settings = dict(config or {})
        settings.setdefault("tls", settings.get("ssl", True))
        super().__init__(device_id, settings)
        self._nonce = secrets.token_hex(16)
        self._timer = None
        self._sequence = 0
        self._subscriptions = {}
        self._session_id = 0
        self._direction = "incoming"
        self._peer = "sip:100@example.invalid"
        self.set_state("model", settings.get("model", self.state["model"]))

    async def stop(self):
        self._cancel_timer()
        self._subscriptions.clear()
        await super().stop()

    def set_state(self, key, value):
        before = self.get_state(key)
        super().set_state(key, value)
        if before != value and key in _CHANGES:
            self._notify_event(key, value)

    def _notify_event(self, key, value):
        if key == "call" and value in ("incoming", "outgoing"):
            self._session_id += 1
            self._direction = value
        if key == "call" and value == "connected":
            self._session_id = max(self._session_id, 1)
        state = value
        if key in ("held_alarm", "alarm", "tamper", "motion", "noise"):
            state = "in" if value else "out"
        target = {"input": {"port": "in1"}, "output": {"port": "relay1"}, "active": {"switch": 1}}
        self._emit(_CHANGES[key], {"state": state, **target.get(key, {})})

    def _emit(self, event, params):
        self._sequence += 1
        row = {"id": self._sequence, "event": event, "utcTime": int(time.time()), "params": params}
        for names, queue in self._subscriptions.values():
            if event in names and not queue.full():
                queue.put_nowait(row)

    async def _handle_http_request(self, request):
        if request.content_type != "multipart/form-data":
            return await super()._handle_http_request(request)
        # The normal simulator preamble decodes the entire body as UTF-8.
        return await self.respond_http(request, request.method, request.path, request.headers, "")

    async def respond_http(self, request, *args):
        body = args[-1]
        try:
            challenge = _authorize(self.config, request, self._nonce)
            if challenge:
                return web.json_response(_error(9), status=401, headers={"WWW-Authenticate": challenge})
            result = await self._answer(request, body)
        except (KeyError, IndexError, TypeError, ValueError):
            result = _error(12)
        if isinstance(result, bytes):
            return web.Response(body=result, content_type="image/jpeg")
        self.log_protocol("out", str(result)[:160])
        return web.json_response(result)

    async def _answer(self, request, body):
        service = request.path.removeprefix("/api/")
        params = {**dict(request.query), **dict(parse_qsl(body))}
        if service.startswith("log/"):
            return await self._log(service, params)
        if request.method != "GET" and self.state["read_only"]:
            return _error(10)
        if service == "display/image":
            return await self._image(request)
        return self.handle_request(request.method, service, request.headers, params)[1]

    async def _log(self, service, params):
        if not self.state["logging"]:
            return _error(4)
        if service == "log/caps":
            return _ok({"events": _EVENTS})
        if service == "log/subscribe":
            token = str(secrets.randbits(30))
            self._subscriptions[token] = (params["filter"].split(","), asyncio.Queue(maxsize=128))
            return _ok({"id": int(token)})
        if service == "log/unsubscribe":
            self._subscriptions.pop(params["id"], None)
            return _ok()
        return await self._pull(params)

    async def _pull(self, params):
        queue = self._subscriptions[params["id"]][1]
        try:
            first = await asyncio.wait_for(queue.get(), timeout=min(int(params["timeout"]), 15))
        except TimeoutError:
            return _ok({"events": []})
        return _ok({"events": [first] + [queue.get_nowait() for _ in range(queue.qsize())]})

    def handle_request(self, method, path, headers, body):
        if method == "GET":
            return 200, self._read(path, body)
        if method != "POST":
            return 200, _error(3)
        return 200, self._command(path, body)

    def _read(self, path, params):
        caps = {
            "system/info": self._identity, "system/status": lambda: {"upTime": 321},
            "switch/caps": lambda: {"switches": [{"switch": 1, "enabled": True, "mode": "monostable",
                                                  "type": "normal", "switchOnDuration": 3},
                                                 {"switch": 2, "enabled": False}]},
            "switch/status": self._switch_status, "io/caps": self._io_caps, "io/status": self._io_status,
            "call/status": self._calls, "phone/status": self._accounts, "camera/caps": self._camera,
            "display/caps": self._displays, "accesspoint/blocking/status": self._access,
        }
        if path == "camera/snapshot":
            return _JPEG if params["source"] == "internal" else _error(12)
        return _ok(caps[path]()) if path in caps else _error(2)

    def _identity(self):
        return {"variant": "2N " + self.state["model"], "swVersion": "2.50.0.1", "hwVersion": "SIM",
                "serialNumber": "SIM-2N", "macAddr": "02:00:00:00:00:02", "deviceName": "Lobby"}

    def _switch_status(self):
        return {"switches": [{"switch": 1, "active": self.state["active"], "locked": self.state["locked"],
                              "held": self.state["held"]}]}

    def _io_caps(self):
        return {"ports": [{"port": "in1", "type": "input"}, {"port": "relay1", "type": "output"}]}

    def _io_status(self):
        return {"ports": [{"port": "relay1", "state": int(self.state["output"])},
                          {"port": "in1", "state": int(self.state["input"])}]}

    def _calls(self):
        current = self.state["call"]
        if current == "idle":
            return {"sessions": []}
        state = "connected" if current == "connected" else "ringing"
        return {"sessions": [{"session": self._session_id, "state": state, "direction": self._direction,
                              "calls": [{"id": 1, "peer": self._peer, "state": state}]}]}

    def _accounts(self):
        return {"accounts": [{"account": 1, "accountType": "general", "enabled": True, "sipNumber": "101",
                              "registrationEnabled": True, "registered": self.state["registered"]}]}

    def _camera(self):
        return {"sources": [{"source": "internal"}], "jpegResolution": [{"width": 160, "height": 120}]}

    def _displays(self):
        if self.state["model"] == "IP Force 2.0":
            return {"displays": []}
        if self.state["model"] == "IP Style":
            return {"displays": [{"display": "internal", "resolution": {"width": 1280, "height": 800}}]}
        return {"displays": [{"display": "ext1", "resolution": {"width": 320, "height": 214}}]}

    def _access(self):
        return {"accessPoints": [{"id": 0, "blocked": self.state["entry"]}, {"id": 1, "blocked": self.state["exit"]}]}


    async def _image(self, request):
        if not self._displays()["displays"]:
            return _error(1)
        if request.method == "DELETE":
            self.set_state("image", False)
            return _ok()
        reader = await request.multipart()
        part = await reader.next()
        if not part or part.name != "blob-image":
            return _error(12)
        if not await part.read():
            return _error(12)
        self.set_state("image", True)
        return _ok()

    def _command(self, path, params):
        if path.startswith("call/"):
            return self._call_command(path, params)
        if path.startswith("accesspoint/"):
            return self._access_command(path, params)
        if path == "switch/ctrl":
            return self._operate(params)
        if path == "io/ctrl":
            return self._output(params)
        return self._misc(path, params)

    def _misc(self, path, params):
        if path == "audio/test":
            self._emit("AudioLoopTest", {"result": "passed"})
        elif path == "automation/trigger":
            self.set_state("last_trigger", params["triggerId"])
        elif path == "system/restart":
            self.set_state("restarts", self.state["restarts"] + 1)
        else:
            return _error(2)
        return _ok()

    def _output(self, params):
        if params["port"] != "relay1":
            return _error(12)
        self.set_state("output", params["action"] == "on")
        return _ok()

    def _call_command(self, path, params):
        if path == "call/dial":
            if self.state["call"] != "idle":
                return _error(18)
            self._peer = params.get("number") or params["users"]
            self.set_state("call", "outgoing")
            return _ok({"session": self._session_id})
        if int(params["session"]) != self._session_id:
            return _error(12)
        if path == "call/answer" and self.state["call"] != "incoming":
            return _error(18)
        self.set_state("call", "connected" if path == "call/answer" else "idle")
        return _ok()

    def _access_command(self, path, params):
        key = {"0": "entry", "1": "exit"}[params["id"]]
        if path == "accesspoint/blocking/ctrl":
            self.set_state(key, params["action"] == "on")
            return _ok()
        if self.state[key] or not self.state["allow_grant"]:
            return _ok({"accessGranted": False, "reason": "accessBlocked"})
        self._operate({"switch": "1", "action": "trigger"})
        return _ok({"accessGranted": True})

    def _operate(self, params):
        if params["switch"] != "1":
            return _error(12)
        action = params["action"]
        if action in ("lock", "unlock"):
            self.set_state("locked", action == "lock")
        elif action in ("hold", "release"):
            self._hold(action, params)
        else:
            return self._pulse(action)
        self.set_state("active", self.state["held"] and not self.state["locked"])
        return _ok()

    def _hold(self, action, params):
        self._cancel_timer()
        self.set_state("held", action == "hold")
        if action == "hold":
            self._timer = asyncio.get_running_loop().call_later(int(params["timeout"]), self._expire)

    def _pulse(self, action):
        if self.state["locked"] or self.state["held"]:
            return _error(18)
        self._cancel_timer()
        self.set_state("active", action != "off")
        if action != "off":
            self._timer = asyncio.get_running_loop().call_later(3, self._expire)
        return _ok()

    def _expire(self):
        self.set_state("held", False)
        self.set_state("active", False)

    def _cancel_timer(self):
        if self._timer:
            self._timer.cancel()
            self._timer = None

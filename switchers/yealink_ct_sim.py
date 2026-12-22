"""Yealink CT200 and CT300 controller with two encoders and two decoders.

Use a nonempty client ID and secret. A configured pair must match exactly.
The simulator serves HTTPS with its own certificate. Set the controller's
certificate verification off for this simulation.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from urllib.parse import parse_qs, urlsplit

from aiohttp import web
from openavc.simulator.http_simulator import HTTPSimulator

_PREFIX = "/open/api/v1/"
_DESK = "020000000101"
_TABLE = "020000000102"
_SCREEN = "020000000201"
_CONFIDENCE = "020000000202"
_PAGES = {"spaces": "space", "macros": "macro", "monitors": "monitor", "autoRoutings": "autoRouting"}
_ROOM = "training-room"
_AV = "routing/av/real"
_USB = "routing/usb"
_AUDIO = "devices/audio"
_VIDEO = "devices/video/input"
_HOST = "devices/advanced/usb"
_DISPLAY = "devices/advanced/displayControl/test"


def _ok(data=None):
    return 200, {"ret": 1 if data else 0, "data": data, "error": None}


def _error(status=400):
    return status, {"ret": -1, "data": None, "error": {"errorCode": status, "msg": "Request refused"}}


def _require(valid):
    if not valid:
        raise ValueError("Invalid controller request")


def _device(mac, name, model, n):
    role = "encoder" if model == "EN300" else "decoder"
    return {
        "id": model + "_" + mac.lower(),
        "type": role,
        "name": name,
        "model": model,
        "macAddress": mac,
        "ipAddress": f"192.0.2.{n}",
        "firmwareVersion": "1.0.0",
        "status": "online",
    }


def _video(encoder):
    if encoder:
        return {"lanOut": "usb-c", "loopOut": "usb-c", "lanOutSwitching": 1, "loopOutSwitching": 1}
    return {"hdmiOut": "lan in", "videoCaptureOut": "none", "autoSwitching": 0}


def _options(device):
    encoder = device["type"] == "encoder"
    return {
        _HOST: {
            "usbMode": "transmitter" if encoder else "receiver",
            "usbSwitch": "manual",
            "usbHost": "usb_c",
        },
        _VIDEO: _video(encoder),
        _AUDIO: {"analogAudioOut": 1, "audioOutVolume": 30},
    }


def _route(tx, rx):
    return {"transmitterMac": tx, "receiverMac": rx}


def _params(body, path):
    data = json.loads(body or "{}")
    _require(isinstance(data, dict))
    data.update({k: v[0] for k, v in parse_qs(urlsplit(path).query).items()})
    return data


def _serial(serial):
    _require(serial["dataBits"] in (7, 8))
    _require(serial["baudRate"] in (300, 600, 1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200))
    _require(serial["stopBits"] in (1, 2))
    _require(serial["parity"] in ("none", "odd", "even"))
    _require(serial["flowControl"] in ("none", "dtr_dsr", "rts_cts", "xon_xoff"))


def _planes(signal):
    if signal == "Audio/Video":
        return ["Audio", "Video"]
    _require(signal in ("Audio", "Video"))
    return [signal]


class YealinkCTSimulator(HTTPSimulator):
    """HTTPS controller with independent room notifications and delayed reads."""

    SIMULATOR_INFO = {  # noqa: RUF012 - the catalog reads this literal
        "driver_id": "yealink_ct",
        "name": "Yealink CT200 and CT300 Simulator",
        "category": "switcher",
        "transport": "http",
        "default_port": 443,
        "tls": True,
        "initial_state": {
            "table_online": True,
            "automation": False,
            "lecture": False,
            "auto_routing": True,
            "group": False,
            "preset": "desk",
            "table_video": False,
            "screen_volume": 30,
            "expire_token": False,
            "refuse": False,
            "last_action": "",
            "last_display": "",
            "last_route": "",
        },
        "controls": [
            {"type": "toggle", "key": "table_online", "label": "Table encoder online"},
            {"type": "toggle", "key": "table_video", "label": "Show table video on main screen"},
            {
                "type": "slider",
                "key": "screen_volume",
                "label": "Main screen volume",
                "min": 0,
                "max": 100,
                "step": 1,
            },
            {"type": "toggle", "key": "lecture", "label": "Rename Start presentation to Start lecture"},
            {"type": "toggle", "key": "automation", "label": "Room automation enabled"},
            {"type": "toggle", "key": "auto_routing", "label": "Room auto routing enabled"},
            {"type": "toggle", "key": "expire_token", "label": "Expire session on next request"},
            {"type": "toggle", "key": "refuse", "label": "Refuse changes"},
            {"type": "indicator", "key": "last_route", "label": "Last route"},
            {"type": "indicator", "key": "last_action", "label": "Last preset action"},
            {"type": "indicator", "key": "last_display", "label": "Last display command"},
        ],
    }

    def __init__(self, device_id, config=None):
        super().__init__(device_id, config)
        self._devices = {
            _DESK: _device(_DESK, "Lectern", "EN300", 11),
            _TABLE: _device(_TABLE, "Table", "EN300", 12),
            _SCREEN: _device(_SCREEN, "Main screen", "DE300", 21),
            _CONFIDENCE: _device(_CONFIDENCE, "Confidence monitor", "DE300", 22),
        }
        self._options = {mac: _options(row) for mac, row in self._devices.items()}
        self._av = {(_SCREEN, "Audio"): _DESK, (_SCREEN, "Video"): _DESK, (_CONFIDENCE, "Video"): _TABLE}
        self._usb = {_SCREEN: _DESK}
        self._token = ""
        self._jobs = {}
        self._changed = {kind: asyncio.Event() for kind in ("macro", "monitor", "autoRouting")}

    def log_protocol(self, direction, data, client_id=""):
        if '"token"' in str(data):
            data = "Controller sign-in"
        super().log_protocol(direction, data, client_id)

    def set_state(self, key, value):
        super().set_state(key, value)
        if not hasattr(self, "_devices"):
            return
        if key == "table_online":
            self._devices[_TABLE]["status"] = {True: "online", False: "offline"}[bool(value)]
        if key == "table_video":
            self._av[_SCREEN, "Video"] = _TABLE if value else _DESK
            super().set_state("preset", "")
        if key == "screen_volume":
            self._options[_SCREEN][_AUDIO]["audioOutVolume"] = int(value)
        self._notify(key)

    def _notify(self, key):
        feed = {"lecture": "macro", "automation": "monitor", "auto_routing": "autoRouting"}.get(key)
        if feed:
            self._changed[feed].set()

    async def respond_http(self, request, method, path, *payload):
        if path.endswith("/longPolling") and method == "POST":
            return await self._listen(path, request.headers)
        return await super().respond_http(request, method, path, *payload)

    async def _listen(self, path, headers):
        feed = self._changed.get(path.split("/")[-2])
        if not feed or not self._authorized(headers):
            return web.Response(status=401)
        try:
            await asyncio.wait_for(feed.wait(), timeout=15)
        except TimeoutError:
            return web.Response(status=204)
        feed.clear()
        return web.json_response(_ok({"list": [_ROOM]})[1])

    def _authorized(self, headers):
        if self.get_state("expire_token"):
            self.set_state("expire_token", False)
            self._token = ""
        return bool(
            self._token
            and headers.get("Token") == self._token
            and headers.get("timestamp")
            and headers.get("nonce")
        )

    def _issue(self):
        self._token = uuid.uuid4().hex
        return _ok({"token": self._token, "expireTime": int(time.time() * 1000) + 3600000})

    def _login(self, encoded):
        pair = base64.b64decode(encoded, validate=True).decode()
        client, _, secret = pair.partition(":")
        if not client or secret in ("", "invalid"):
            return _error(401)
        if self.config.get("client_id") not in (None, "", client):
            return _error(401)
        if self.config.get("client_secret") not in (None, "", secret):
            return _error(401)
        return self._issue()

    def handle_request(self, method, path, headers, body):
        if not path.startswith(_PREFIX):
            return _error(404)
        route = urlsplit(path).path.removeprefix(_PREFIX)
        try:
            if method == "POST" and route == "auth/clientToken":
                return self._login(headers.get("Authorization", ""))
            if not self._authorized(headers):
                return _error(401)
            if method == "PUT" and route == "auth/token":
                return self._issue()
            return self._dispatch(method, route, _params(body, path))
        except (KeyError, ValueError, TypeError, IndexError):
            return _error()

    def _dispatch(self, method, path, p):
        if method == "GET":
            return self._read(path, p)
        if method == "POST" and path != "ctrl/macro/invoke":
            return self._query(path, p)
        if self.get_state("refuse"):
            return _error(200)
        if method == "POST":
            return self._macro(p)
        if method == "PUT":
            return self._change(path, p)
        return _error(404)

    def _query(self, path, p):
        if path == "devices/filter":
            return _ok({"list": list(self._devices.values())})
        if path.startswith("ctrl/") and path.endswith("/page"):
            return self._page(_PAGES[path.split("/")[1]], p)
        _require(path in (_VIDEO, _AUDIO))
        job = uuid.uuid4().hex
        self._jobs[job] = (path, self._targets(p["list"]), False)
        if len(self._jobs) > 100:
            del self._jobs[next(iter(self._jobs))]
        return _ok({"handleId": job})

    def _page(self, kind, p):
        rows = {
            "space": [{"id": _ROOM, "name": "Training room"}],
            "macro": [
                {
                    "id": "present",
                    "name": "Start lecture" if self.get_state("lecture") else "Start presentation",
                },
                {"id": "end", "name": "End presentation"},
            ],
            "monitor": [
                {"id": "occupancy", "name": "Start on occupancy", "enable": self.get_state("automation")}
            ],
            "autoRouting": [
                {"id": "laptop", "name": "Laptop priority", "enable": self.get_state("auto_routing")}
            ],
        }
        start = p["skip"]
        page = {
            "skip": start,
            "limit": p["limit"],
            "total": len(rows[kind]),
            "list": rows[kind][start : start + p["limit"]],
        }
        if kind != "space":
            page["spaceId"] = _ROOM
        return _ok(page)

    def _read(self, path, p):
        if path == _AV:
            return _ok(
                {"routing": [{**_route(tx, rx), "signal": signal} for (rx, signal), tx in self._av.items()]}
            )
        if path == _USB:
            return _ok({"mode": "Manual", "routing": [_route(tx, rx) for rx, tx in self._usb.items()]})
        if path == "routing/av/preset":
            return _ok(
                {
                    "presetList": [
                        {"presetId": key, "name": key.title(), "enable": int(self.get_state("preset") == key)}
                        for key in ("desk", "table")
                    ]
                }
            )
        if path == "routing/av/auto":
            return _ok(
                {
                    "autoList": [
                        {"autoId": "inputs", "name": "New inputs", "enable": int(self.get_state("group"))}
                    ]
                }
            )
        if path == _HOST:
            return _ok(self._options[self._targets([p])[0]][path])
        return self._result(path, p["handleId"])

    def _result(self, path, job):
        expected, targets, ready = self._jobs[job]
        _require(expected == path)
        if not ready:
            self._jobs[job] = (path, targets, True)
            return _ok({"reqFinish": 0, "list": []})
        del self._jobs[job]
        rows = []
        for mac in targets:
            row = self._devices[mac]
            rows.append({**{k: row[k] for k in ("id", "type", "model", "name")}, **self._options[mac][path]})
        return _ok({"reqFinish": 1, "list": rows})

    def _targets(self, rows):
        _require(rows)
        for row in rows:
            device = self._devices[row["mac"]]
            _require(device["model"] == row["model"] and device["status"] == "online")
        return [row["mac"] for row in rows]

    def _macro(self, p):
        key = p["macroId"]
        _require(key in ("present", "end"))
        self.set_state("last_action", key)
        self._options[_SCREEN][_AUDIO]["analogAudioOut"] = int(key == "present")
        return _ok()

    def _change(self, path, p):
        if path == _AV:
            return self._tie(p)
        if path == _USB:
            return self._usb_tie(p)
        if path.startswith("routing/av/"):
            return self._apply(path, p)
        if path.startswith("ctrl/"):
            return self._room(path, p)
        if path == _DISPLAY:
            return self._display(p)
        return self._configure(path, p)

    def _apply(self, path, p):
        if path == "routing/av/preset/enable":
            key = p["presetId"]
            _require(key in ("desk", "table"))
            self.set_state("table_video", key == "table")
            self.set_state("preset", key)
            self._av[_SCREEN, "Audio"] = self._av[_SCREEN, "Video"]
            return _ok({"presetId": key})
        _require(p["autoId"] == "inputs")
        _require(path in ("routing/av/auto/enable", "routing/av/auto/disable"))
        self.set_state("group", path.endswith("/enable"))
        return _ok({"autoId": p["autoId"]})

    def _room(self, path, p):
        _require(isinstance(p["enable"], bool))
        if path == "ctrl/monitor":
            _require(p["monitorId"] == "occupancy")
            self.set_state("automation", p["enable"])
        else:
            _require(path == "ctrl/autoRouting" and p["autoRoutingId"] == "laptop")
            self.set_state("auto_routing", p["enable"])
        return _ok()

    def _pair(self, p):
        tx, rx = p["transmitterMac"], p["receiverMac"]
        _require(self._devices[tx]["ipAddress"] == p["transmitterIp"])
        _require(self._devices[rx]["ipAddress"] == p["receiverIp"])
        _require(tx != rx)
        self.set_state("last_route", f"{self._devices[tx]['name']} to {self._devices[rx]['name']}")
        return tx, rx

    def _tie(self, p):
        tx, rx = self._pair(p)
        _require(p["action"] in ("open", "close"))
        for plane in _planes(p["signal"]):
            if p["action"] == "open":
                self._av[rx, plane] = tx
            elif self._av.get((rx, plane)) == tx:
                del self._av[rx, plane]
        self.set_state("preset", "")
        super().set_state("table_video", self._av.get((_SCREEN, "Video")) == _TABLE)
        return _ok()

    def _usb_tie(self, p):
        _require(p["mode"] == "Manual")
        for row in p["routing"]:
            tx, rx = self._pair(row)
            if row["signal"] == "Audio/Video":
                self._usb[rx] = tx
            elif row["signal"] == "None" and self._usb.get(rx) == tx:
                del self._usb[rx]
        return _ok()

    def _writes(self, path, p):
        _require(path in (_VIDEO, _AUDIO, _HOST))
        if path == _HOST:
            writes = [(mac, p) for mac in self._targets(p["list"])]
        elif "batchList" in p:
            targets = self._targets(p["batchList"])
            _require(len({self._devices[m]["type"] for m in targets}) == 1)
            writes = [(mac, p["batchConfig"]) for mac in targets]
        else:
            writes = list(zip(self._targets(p["singleList"]), p["singleList"], strict=True))
        return writes

    def _configure(self, path, p):
        for mac, row in self._writes(path, p):
            fields = self._options[mac][path]
            fields.update({key: row[key] for key in fields})
        self.set_state("screen_volume", self._options[_SCREEN][_AUDIO]["audioOutVolume"])
        return _ok()

    def _display(self, p):
        self._targets(p["list"])
        _require(p["controlType"] in ("Off", "CEC", "IR", "RS232"))
        _require(p["commandType"] in ("hex", "ascii"))
        if p["controlType"] == "RS232":
            _serial(p["serial"])
        self.set_state("last_display", p["controlType"] + " " + p["commandString"])
        return _ok()

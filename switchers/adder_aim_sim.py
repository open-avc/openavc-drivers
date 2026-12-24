"""A small AIM system with independent station, session and access controls."""

import secrets
from typing import ClassVar
from urllib.parse import parse_qsl, urlsplit
from xml.etree.ElementTree import Element, SubElement, tostring

from aiohttp import web
from openavc.simulator.http_simulator import HTTPSimulator

_RX = "02:00:00:00:00:31"
_TX = "02:00:00:00:00:41"
_LISTS = {
    "get_devices": ("devices", "device"),
    "get_channels": ("channels", "channel"),
    "get_presets": ("presets", "connection_preset"),
    "get_servers": ("servers", "server"),
    "get_all_c_usb": ("c_usbs", "c_usb"),
}
_MODES = {"v": "1", "e": "2", "s": "3", "p": "2"}
_BUTTONS = {"v": "view_button", "e": "control_button", "s": "shared_button", "p": "exclusive_button"}
_NOW = "2026-01-10 13:30:00"


def _fill(root, fields):
    for key, value in fields.items():
        SubElement(root, key).text = str(value)


def _response(success=1, **fields):
    root = Element("api_response")
    _fill(root, dict(version=14, timestamp=_NOW, success=success, **fields))
    return root


def _error(code=9):
    root = _response(0)
    _fill(SubElement(SubElement(root, "errors"), "error"), {"code": code, "msg": "Request denied"})
    return root


def _list(method, rows, params):
    plural, tag = _LISTS[method]
    page = int(params.get("page", 1))
    limit = int(params.get("results_per_page", 1000))
    chunk = rows[(page - 1) * limit : page * limit]
    root = _response(page=page, results_per_page=limit)
    _fill(root, {"count_" + plural: len(chunk), "total_" + plural: len(rows)})
    parent = SubElement(root, {"c_usbs": "c_usb_lan_extenders"}.get(plural, plural))
    for index, row in enumerate(chunk, 1):
        _fill(SubElement(parent, tag, item=str(index)), row)
    return root


def _buttons(allowed):
    return {field: "enabled" if key in allowed else "hidden" for key, field in _BUTTONS.items()}


def _device(key, name, kind, configured=1):
    return {
        "d_id": key,
        "d_name": name,
        "d_type": kind,
        "d_online": 1,
        "d_online2": 0,
        "d_ip_address": f"192.0.2.{key}",
        "d_mac_address": f"02:00:00:00:01:{key}",
        "d_status": 1,
        "d_location": "Studio",
        "d_configured": configured,
        "d_firmware": "5.10",
        "d_valid_firmware": 1,
        "d_description": "",
    }


def _channel(key, name, **p):
    result = dict(
        c_id=key,
        c_name=name,
        c_location=p.get("loc", ""),
        c_description=p.get("desc", ""),
        c_channel_type="ALIF",
        c_tx_id=p.get("video1", ""),
        c_favourite="true" if key == "101" else "false",
        channel_online=1,
        **_buttons(p.get("allowed", "vsep")),
    )
    for k in ("video1", "video2", "usb", "audio", "serial"):
        result["c_" + k] = p.get(k, "")
    for k in ("video1", "video2"):
        if k in p:
            result["c_" + k + "_head"] = p.get(k + "head", "1")
    return result


def _matches(row, p, prefix):
    for key in ("name", "description", "location"):
        field = prefix + "_" + key
        if p.get("filter_" + field, "").casefold() not in row.get(field, "").casefold():
            return False
    return True


def _document():
    return "<html><title>AIM API</title><body>get_devices get_channels connect_channel connect_preset</body></html>"


def _changes(p):
    fields = {"desc": "d_description", "loc": "d_location"}
    return {tag: "" if p[key] == "_" else p[key] for key, tag in fields.items() if key in p}


def _params_ok(config, p):
    if config.get("anonymous"):
        return "username" not in p and "password" not in p
    if not config.get("username"):
        return bool(p.get("username") and p.get("password"))
    return all(p.get(k) == config.get(k) for k in ("username", "password"))


class AdderAimSimulator(HTTPSimulator):
    SIMULATOR_INFO: ClassVar[dict] = {
        "driver_id": "adder_aim",
        "name": "ADDERLink INFINITY Manager Simulator",
        "category": "switcher",
        "transport": "http",
        "default_port": 443,
        "initial_state": {
            "station": "Graphics",
            "second_online": True,
            "read_only": False,
            "expire": False,
            "reject_login": False,
            "acting_primary": False,
            "identified": "",
            "rebooted": "",
            "paired": False,
        },
        "controls": [
            {
                "type": "select",
                "key": "station",
                "label": "Control desk channel",
                "options": ["Graphics", "Replay", "Disconnected"],
            },
            {"type": "toggle", "key": "second_online", "label": "Second receiver online"},
            {"type": "toggle", "key": "read_only", "label": "Read-only access"},
            {"type": "toggle", "key": "expire", "label": "Expire current sessions"},
            {"type": "toggle", "key": "reject_login", "label": "Reject sign-in"},
            {"type": "toggle", "key": "acting_primary", "label": "Backup acting as primary"},
            {"type": "toggle", "key": "paired", "label": "C-USB link connected"},
        ],
    }

    def __init__(self, device_id, config=None):
        settings = dict(config or {})
        settings.setdefault("tls", settings.get("ssl", True))
        super().__init__(device_id, settings)
        self._tokens = set()
        self._devices = {
            k: _device(k, name, kind, configured)
            for k, name, kind, configured in [
                ("11", "Control desk", "rx", 1),
                ("12", "Producer", "rx", 1),
                ("13", "Spare receiver", "rx", 0),
                ("21", "Graphics PC", "tx", 1),
                ("22", "Replay PC", "tx", 1),
                ("23", "Spare transmitter", "tx", 0),
            ]
        }
        self._channels = {
            "101": _channel("101", "Graphics", video1="21", audio="21", usb="21"),
            "102": _channel("102", "Replay", video1="22", usb="22"),
        }
        self._presets = {"1": {"name": "Live show", "pairs": "101-11,102-12"}}
        self._usb = {
            _RX: {"mac": _RX, "name": "Keyboard", "type": "rx", "online": 1, "ip": "192.0.2.31"},
            _TX: {"mac": _TX, "name": "USB host", "type": "tx", "online": 1, "ip": "192.0.2.41"},
        }
        self._routes = {"11": ("101", "s")}
        self._last = {}
        self._next = 110

    def set_state(self, key, value):
        super().set_state(key, value)
        if key == "expire" and value:
            self._tokens.clear()
            super().set_state("expire", False)
        if key == "station":
            self._route("11", {"Graphics": "101", "Replay": "102"}.get(value), "s")
        if key == "second_online":
            self._devices["12"].update(d_status=int(value), d_online=int(value))

    def _route(self, rx, ch, mode):
        if ch:
            self._routes[rx] = (ch, mode)
        elif rx in self._routes:
            self._last[rx] = self._routes.pop(rx)
        if rx == "11":
            super().set_state("station", self._channels.get(ch, {}).get("c_name", "Disconnected"))

    def _connection(self, rx):
        ch, mode = self._routes.get(rx, self._last.get(rx, ("", "s")))
        return {
            "con_c_id": ch,
            "c_name": self._channels.get(ch, {}).get("c_name", ""),
            "con_control": _MODES[mode],
            "con_exclusive": int(mode == "p"),
            "con_end_time": "" if rx in self._routes else _NOW,
            "con_start_time": _NOW,
            "u_username": "Operator" if ch else "",
        }

    def _endpoints(self, p):
        role = p.get("device_type", "rx")
        rows = [d.copy() for d in self._devices.values() if d["d_type"] == role and _matches(d, p, "d")]
        if role == "rx":
            for row in rows:
                row.update(self._connection(row["d_id"]))
        flags = {"offline": "d_online", "unconfigured": "d_configured"}
        if p.get("status"):
            rows = [r for r in rows if r.get(flags.get(p["status"])) == 0]
        field = "d_" + p.get("sort", "name")
        return sorted(rows, key=lambda item: item.get(field, ""), reverse=p.get("sort_dir") == "desc")

    def _sources(self, p):
        rows = [c.copy() for c in self._channels.values() if _matches(c, p, "c")]
        if p.get("filter_favourites"):
            rows = [r for r in rows if r["c_favourite"] == "true"]
        if p.get("device_id") == "12":
            for row in rows:
                row["exclusive_button"] = "hidden"
        return rows

    def _preset(self, key, p):
        pairs = [pair.split("-") for pair in p["pairs"].split(",")]
        count = sum(self._routes.get(rx, ("",))[0] == ch for ch, rx in pairs)
        bad = sum(not self._available(ch, rx) for ch, rx in pairs)
        active = "full" if count == len(pairs) else ("partial" if count else "none")
        return dict(
            cp_id=key,
            cp_name=p["name"],
            cp_pairs=len(pairs),
            problem_cp_pairs=bad,
            connected_rx_count=count,
            cp_active=active,
            **_buttons(p.get("allowed", "vsep")),
        )

    def _servers(self):
        return [
            {
                "name": "Studio AIM",
                "mac": "02:00:01:01:00:01",
                "ip": "192.0.2.1",
                "status": "active",
                "role": "backup" if self.state["acting_primary"] else "primary",
            }
        ]

    def _usb_list(self):
        pairs = {_RX: _TX, _TX: _RX} if self.state["paired"] else {}
        return [dict(row, connectedTo=pairs.get(key, "")) for key, row in self._usb.items()]

    def _read(self, method, p):
        if method == "disk_usage":
            return _response(mainusedpercent=25, backupusedpercent=44, dbsize=2608)
        if method == "get_devices":
            rows = self._endpoints(p)
        elif method == "get_channels":
            rows = self._sources(p)
        elif method == "get_presets":
            rows = [self._preset(k, v) for k, v in self._presets.items()]
        elif method == "get_servers":
            rows = self._servers()
        else:
            rows = self._usb_list()
        return _list(method, rows, p)

    def _available(self, ch, rx):
        return ch in self._channels and self._devices.get(rx, {}).get("d_online")

    def _switch(self, p):
        rx, ch, mode = p["rx_id"], p["c_id"], p.get("mode", "s")
        if not self._available(ch, rx):
            return _error()
        if rx == "12" and mode == "p":
            return _error(231)
        if self._channels[ch][_BUTTONS[mode]] != "enabled":
            return _error(231)
        self._route(rx, ch, mode)
        return _response()

    def _recall(self, p, connect):
        preset = self._presets[p["id"]]
        pairs = [pair.split("-") for pair in preset["pairs"].split(",")]
        enabled = [(ch, rx) for ch, rx in pairs if self._available(ch, rx)]
        if len(enabled) != len(pairs) and p.get("force") != "1":
            return _error(210)
        for ch, rx in enabled:
            self._route(rx, ch if connect else None, p.get("mode", "s"))
        return _response()

    def _switching(self, method, p):
        if method == "connect_channel":
            return self._switch(p)
        if method.endswith("_preset"):
            return self._recall(p, method == "connect_preset")
        targets = p["rx_id"].split(",") if "rx_id" in p else list(self._routes)
        for rx in targets:
            self._route(rx, None, "s")
        return _response()

    def _save(self, method, p):
        self._next += 1
        key = str(self._next)
        if method == "create_channel":
            self._channels[key] = _channel(key, **p)
        else:
            self._presets[key] = p
        return _response(id=key)

    def _usb_action(self, method, p):
        if method == "connect_c_usb":
            if self.state["paired"] or (p["rx"], p["tx"]) != (_RX, _TX):
                return _error()
            self.set_state("paired", True)
        elif method == "update_c_usb":
            self._usb[p["mac"]]["name"] = p["name"]
        elif method == "delete_c_usb":
            del self._usb[p["mac"]]
            self.set_state("paired", False)
        else:
            self.set_state("paired", False)
        return _response()

    def _admin(self, method, p):
        if method == "promote":
            if not self.state["acting_primary"]:
                return _error(17)
            self.set_state("acting_primary", False)
        elif method == "reboot_devices":
            self.set_state("rebooted", p["ids"])
        elif method == "identify_device":
            self.set_state("identified", p["id"])
        elif method == "delete_preset":
            del self._presets[p["id"]]
        elif method == "delete_channel":
            del self._channels[p["id"]]
        else:
            return self._edit(method, p)
        return _response()

    def _edit(self, method, p):
        if method == "replace_device":
            new = self._devices[p["r_d_id"]]
            if new["d_configured"]:
                return _error()
            self._devices[p["d_id"]]["d_mac_address"] = new["d_mac_address"]
            del self._devices[p["r_d_id"]]
        elif method == "update_device":
            self._devices[p["id"]].update(_changes(p))
        else:
            return _error()
        return _response()

    def _dispatch(self, method, p):
        if method in _LISTS or method == "disk_usage":
            return self._read(method, p)
        if self.state["read_only"]:
            return _error(210)
        if method.endswith("c_usb"):
            return self._usb_action(method, p)
        if method.startswith(("connect_", "disconnect_", "logout_")):
            return self._switching(method, p)
        if method.startswith("create_"):
            return self._save(method, p)
        return self._admin(method, p)

    def _api(self, method, p):
        if method == "login":
            if self.state["reject_login"] or not _params_ok(self.config, p):
                return _error(2)
            token = secrets.token_hex(16)
            self._tokens.add(token)
            return _response(token=token)
        if p.get("token") not in self._tokens:
            return _error(10)
        if method == "logout":
            self._tokens.discard(p["token"])
            return _response()
        return self._dispatch(method, p)

    def request_path(self, request):
        return request.path

    async def respond_http(self, request, *args):
        status, data = self.handle_request(request.method, request.raw_path, {}, "")
        self.log_protocol("out", f"AIM {request.query.get('method', 'reference')} HTTP {status}")
        return web.Response(status=status, text=data, content_type="text/xml" if request.query else "text/html")

    def handle_request(self, method, path, headers, body):
        url = urlsplit(path)
        if method != "GET" or url.path.rstrip("/") != "/api":
            return 404, ""
        if not url.query:
            return 200, _document()
        p = dict(parse_qsl(url.query, keep_blank_values=True))
        try:
            result = self._api(p.pop("method"), p)
        except (KeyError, ValueError):
            result = _error()
        return 200, tostring(result, encoding="unicode")

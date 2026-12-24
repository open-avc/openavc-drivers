"""An isolated Infinity server for exercising displays, layouts and insets."""

import copy
import json
import secrets
from typing import ClassVar

from openavc.simulator.http_simulator import HTTPSimulator

_API = "/sdk/v1.0/"
_AUTH = "/aether/open/kc/user/authorizesdk"
_GROUP = {"value": "ops-1"}
_TYPES = {"canvases": "canvas", "mappercollections": "collection", "layouts": "layout"}
_CONTENT = ("sources", "playlists")
_INITIAL = {
    "apps": [{"id": "decisions", "name": "Decisions"}],
    "mappercollections": [
        {"id": _GROUP, "name": "Operations", "appID": "decisions", "description": "Control room"}
    ],
    "layouts": [
        {"id": "briefing", "name": "Briefing", "description": "Full screen"},
        {"id": "split", "name": "Two windows", "description": "Side by side"},
    ],
    "destinations": [{"id": "north", "name": "North display"}, {"id": "south", "name": "South display"}],
    "sources": [
        {"id": "camera", "name": "Entrance camera", "appID": "decisions"},
        {"id": "map", "name": "Site map", "appID": "decisions"},
    ],
    "playlists": [{"id": "news", "name": "Headlines", "appID": "decisions"}],
}
_BASE = {
    "width": 1920,
    "height": 1080,
    "frameRate": 30,
    "appID": "decisions",
    "videoEngineID": "video-1",
    "gpuSlotID": "gpu-1",
    "mapperCollectionID": _GROUP,
    "uclientLatency": "PT0.25S",
    "description": "",
}


def _window(content, x=0, width=100):
    return {
        "contentID": content,
        "positionInfo": {"xPosition": x, "yPosition": 0, "zPosition": 0},
        "width": width,
        "height": 100,
        "audioLevel": 50,
        "muted": False,
    }


def _ok(data=None):
    return 200, {"responseCode": "SUCCESS", "payload": data, "errorMsg": ""}


def _error(status):
    return status, {"responseCode": "ERROR", "errorMsg": "Check the request."}


def _row(items, key):
    for row in items:
        if row["id"] == key:
            return row
    raise KeyError("Missing item")


def _matches(config, credentials):
    if not all(credentials.get(k) for k in ("username", "password")):
        return False
    if not config.get("username"):
        return True
    return all(credentials.get(k) == config.get(k) for k in ("username", "password"))


def _system():
    return {
        "serverName": "Infinity demo",
        "version": "12.10.3",
        "videoEngines": [
            {
                "videoEngineID": "video-1",
                "name": "Main engine",
                "gpuSlots": [{"gpuSlotID": "gpu-1", "name": "GPU 1"}],
            }
        ],
    }


class UserfulInfinitySimulator(HTTPSimulator):
    SIMULATOR_INFO: ClassVar[dict] = {
        "driver_id": "userful_infinity",
        "name": "Userful Infinity Platform Simulator",
        "category": "video",
        "transport": "http",
        "default_port": 443,
        "tls": True,
        "initial_state": {
            "scene": "Briefing",
            "north": "Operations",
            "muted": False,
            "level": 50,
            "expire": False,
            "read_only": False,
            "reject": False,
            "missing_insets": False,
        },
        "controls": [
            {
                "type": "select",
                "key": "scene",
                "label": "Operations layout",
                "options": ["Briefing", "Two windows"],
            },
            {
                "type": "select",
                "key": "north",
                "label": "North display",
                "options": ["Operations", "Overflow", "Unmapped"],
            },
            {"type": "toggle", "key": "muted", "label": "First window muted"},
            {"type": "slider", "key": "level", "label": "First window level", "min": 0, "max": 100, "step": 1},
            {"type": "toggle", "key": "read_only", "label": "Read-only account"},
            {"type": "toggle", "key": "expire", "label": "Expire active tokens"},
            {"type": "toggle", "key": "reject", "label": "Reject sign-in"},
            {"type": "toggle", "key": "missing_insets", "label": "Incomplete window list"},
        ],
    }

    def __init__(self, device_id, config=None):
        super().__init__(device_id, config)
        self._tokens = set()
        if self.config.get("api_token"):
            self._tokens.add(self.config["api_token"])
        self._items = copy.deepcopy(_INITIAL)
        self._items["canvases"] = [
            {**_BASE, "id": "wall-1", "name": "Operations"},
            {**_BASE, "id": "wall-2", "name": "Overflow"},
        ]
        self._layouts = {
            "briefing": [_window("camera")],
            "split": [_window("camera", 0, 50), _window("map", 50, 50)],
        }
        self._windows = {}
        self._dest = {"north": "wall-1", "south": "wall-2"}
        self._serial = 0
        self._recall("wall-1", "briefing")
        self._recall("wall-2", "split")

    def log_protocol(self, direction, data, client_id=""):
        summary = str(data).split(" | ", 1)[0] if direction == "in" else "SDK response"
        super().log_protocol(direction, summary, client_id)

    def set_state(self, key, value):
        if key == "expire":
            self._tokens.clear()
            value = False
        if key == "scene":
            self._recall("wall-1", "briefing" if value == "Briefing" else "split")
        if key == "north":
            self._dest["north"] = {"Operations": "wall-1", "Overflow": "wall-2"}.get(value)
        if key in ("level", "muted"):
            self._first_audio(key, value)
        super().set_state(key, value)

    def _first_audio(self, key, value):
        rows = self._windows.get("wall-1")
        if rows:
            rows[0]["audioLevel" if key == "level" else "muted"] = value

    def _show(self):
        first = self._windows.get("wall-1")
        if first:
            super().set_state("level", first[0]["audioLevel"])
            super().set_state("muted", first[0]["muted"])

    def _recall(self, key, layout):
        canvas = _row(self._items["canvases"], key)
        rows = copy.deepcopy(self._layouts[layout])
        for n, entry in enumerate(rows, 1):
            entry.update(id="inset-" + str(n), canvasID=key)
        canvas["layoutID"] = layout
        self._windows[key] = rows

    def _login(self, p):
        if self.state["reject"] or not _matches(self.config, p):
            return _error(401)
        token = secrets.token_hex(20)
        self._tokens.add(token)
        return _ok({"token": token})

    def _listing(self, path, p):
        if path in _CONTENT:
            return _ok([x for x in self._items[path] if not p or x["appID"] == p])
        if path == "mappercollections/canvases":
            return _ok([row for row in self._items["canvases"] if row.get("mapperCollectionID") == p])
        return self._on_canvas(path, p)

    def _on_canvas(self, path, p):
        _row(self._items["canvases"], p)
        if path == "canvas/destinations":
            return _ok([row for row in self._items["destinations"] if self._dest.get(row["id"]) == p])
        if self.state["missing_insets"]:
            return _ok({"insets": None})
        return _ok(self._windows[p])

    def _read(self, path):
        if path == "systeminfo":
            return _ok(_system())
        return _ok(self._items[path])

    def _edit(self, method, path, p):
        rows = self._items[path]
        if method == "POST":
            return self._create(path, p, rows)
        if method == "PUT":
            _row(rows, p["id"]).update(p)
            return _ok()
        if method != "DELETE":
            return _error(405)
        rows.remove(_row(rows, p))
        if path == "canvases":
            self._windows.pop(p, None)
            self._dest = {d: c for d, c in self._dest.items() if c != p}
        if path == "layouts":
            self._layouts.pop(p, None)
        return _ok()

    def _create(self, path, p, rows):
        self._serial += 1
        key = _TYPES[path] + "-" + str(self._serial)
        if path == "layouts":
            self._layouts[key] = copy.deepcopy(self._windows[p["canvasID"]])
        if path == "canvases":
            self._windows[key] = []
        if path == "mappercollections":
            key = {"value": key}
        rows.append({**p, "id": key})
        return _ok({"id": key})

    def _layout(self, path, key, p):
        target = p["layoutID"]
        layout = _row(self._items["layouts"], target)
        if path == "layouts/apply":
            self._recall(key, target)
            if key == "wall-1" and target in ("split", "briefing"):
                super().set_state("scene", layout["name"])
        else:
            self._layouts[target] = copy.deepcopy(self._windows[key])
        return _ok()

    def _display(self, path, key, p):
        dest = p["destinationID"]
        _row(self._items["destinations"], dest)
        if path == "canvas/map/destination":
            self._dest[dest] = key
        elif self._dest.get(dest) == key:
            self._dest.pop(dest)
        else:
            return _error(409)
        if dest == "north":
            label = {"wall-1": "Operations", "wall-2": "Overflow"}.get(self._dest.get(dest), "Unmapped")
            super().set_state("north", label)
        return _ok()

    def _window_action(self, path, key, p):
        windows = self._windows[key]
        if path == "canvas/map/source":
            self._serial += 1
            uid = f"new-{self._serial}"
            windows.append({**p, "id": uid, "audioLevel": 50, "muted": False})
            return _ok({"id": uid})
        inset = _row(windows, p["insetID"])
        if path == "canvas/unmap/source":
            windows.remove(inset)
        elif path == "insets/position":
            inset.update({k: p[k] for k in ("positionInfo", "width", "height")})
        elif path == "insets/audio":
            inset.update(muted=p["muted"], audioLevel=p["audioLevel"])
        else:
            return _error(404)
        return _ok()

    def _change(self, method, path, p):
        if self.state["read_only"]:
            return _error(403)
        if path in _TYPES:
            return self._edit(method, path, p)
        key = p["canvasID"]
        canvas = _row(self._items["canvases"], key)
        if path == "canvas/attach":
            canvas["mapperCollectionID"] = p["mapperCollectionID"]
            return _ok()
        if path.startswith("layouts/"):
            return self._layout(path, key, p)
        if path.endswith("/destination"):
            return self._display(path, key, p)
        return self._window_action(path, key, p)

    def _dispatch(self, method, path, p):
        if method == "GET":
            return self._read(path)
        if method == "POST" and path in (
            *_CONTENT,
            "mappercollections/canvases",
            "insets",
            "canvas/destinations",
        ):
            return self._listing(path, p)
        result = self._change(method, path, p)
        self._show()
        return result

    def handle_request(self, method, path, headers, body):
        try:
            data = json.loads(body) if body else None
            if path == _AUTH and method == "POST":
                return self._login(data)
            if headers.get("Authorization", "").removeprefix("Bearer ") not in self._tokens:
                return _error(401)
            if path == "/sdk/ping":
                return _ok("OK")
            return self._dispatch(method, path.removeprefix(_API), data)
        except (KeyError, ValueError, TypeError, AttributeError):
            return _error(400)

"""Drive Userful Infinity walls through the server's HTTPS SDK.

Python keeps the bearer session, joins each canvas's separate window and
display lists, and preserves the other audio setting on single-field edits.
An accepted layout request does not establish which layout is visible.
"""

import asyncio
import hashlib
import json
import re
import ssl
from typing import ClassVar

import httpx
from openavc.drivers.base import (
    BaseDriver,
    CommandParamError,
    CommandPartialError,
    CommandRefusedError,
    ConnectionFaultError,
)

_BASE = "/sdk/v1.0/"
_LOGIN = "/aether/open/kc/user/authorizesdk"
_REJECT = "Infinity refused access. Check the account or replace the SDK token, then reconnect."
_BAD = "Infinity returned an incomplete or unexpected SDK reply. Refresh the affected list."
_LIMIT = 8 * 1024 * 1024
_PATHS = {
    "canvas": "canvases",
    "destination": "destinations",
    "layout": "layouts",
    "source": "sources",
    "playlist": "playlists",
    "collection": "mappercollections",
    "app": "apps",
    "inset": "insets",
}
_INDEX = {"get_" + path: key for key, path in _PATHS.items()}
_INDEX["get_collections"] = "collection"
_CONTENT = ("source", "playlist")
_CORE = ("canvas", "destination", "layout")
_EXTRA = ("app", "collection", *_CONTENT)
_ROSTERS = (*_CORE, *_EXTRA)
_ID_FIELDS = {
    "collection": "mapperCollectionID",
    "inset": "insetID",
    "source": "sourceID",
    "playlist": "playlistID",
}
_GEOMETRY = {"x": "xPosition", "y": "yPosition", "layer": "zPosition"}
_AUDIO = {"level": "audioLevel", "muted": "muted"}
_FULL = {"x": 0, "y": 0, "layer": 0, "width": 100, "height": 100}
_DELETES = {"delete_" + k: k for k in ("canvas", "layout", "collection")}
_EDITS = {
    verb + "_" + kind: kind for verb in ("create", "update") for kind in ("canvas", "layout", "collection")
}
_AFTER = {
    "apply_layout": "canvas",
    "override_layout": "layout",
    "attach_canvas": "collection",
    "map_destination": "destination",
    "unmap_destination": "destination",
}
_ACK = {"SUCCESS", "OK", "200", "200 / SUCCESS", "201", "204"}
_INVALID_ROUTE = {"source": "", "canvas": "", "status": "Unknown", "current": False}


class _Incomplete(CommandRefusedError):
    pass


def _require(condition):
    if not condition:
        raise _Incomplete(_BAD)


def _check(condition, reason):
    if not condition:
        raise CommandParamError(reason)


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def _invalid_number(value):
    raise ValueError("Invalid number")


def _parse(data):
    try:
        return json.loads(data, parse_constant=_invalid_number)
    except (ValueError, RecursionError):
        raise _Incomplete(_BAD) from None


def _payload(data):
    if not isinstance(data, dict):
        return data
    code = str(data.get("responseCode", "SUCCESS")).strip().upper()
    if any((code not in _ACK, data.get("errorMsg"), data.get("success") is False, data.get("error"))):
        raise CommandRefusedError(
            "Infinity reported an SDK error. Check IDs, permissions and canvas availability."
        )
    return data.get("payload", data)


def _endpoint(config):
    host = str(config["host"] or "").strip().strip("[]")
    if not host or re.search(r"[/@?#\\\s\[\]]", host):
        raise ConnectionFaultError(
            "Enter the Infinity server name without a path or port.", code="invalid_config"
        )
    address = f"[{host}]" if ":" in host else host
    return host, f"https://{address}:{int(config['port'])}"


def _credentials(config):
    token = str(config.get("api_token") or "").strip()
    user = config["username"]
    password = config["password"]
    if token and any((user, password)):
        raise ConnectionFaultError("Choose either a token or account sign-in.", code="invalid_config")
    if token:
        return {}, token
    if not all((user, password)):
        raise ConnectionFaultError(
            "Enter an Infinity account and password or an SDK token.", code="auth_failed"
        )
    return {"username": user, "password": password}, ""


def _token(value):
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]+", value):
        raise ConnectionFaultError(
            "Check the SDK token. Enter just the token without the Bearer prefix.", code="auth_failed"
        )
    return value


async def _bounded(response):
    data = bytearray()
    async for chunk in response.aiter_bytes(65536):
        data.extend(chunk)
        if len(data) > _LIMIT:
            raise _Incomplete("Infinity returned more than 8 MB in one reply.")
    return bytes(data)


_DENIED = {
    403: "The Infinity account lacks permission for this operation.",
    404: "Check the server address, SDK v1.0 support and selected IDs.",
    405: "Check whether this operation is enabled on the server.",
}


def _status(status):
    if 200 <= status < 300:
        return
    if status >= 500 or status in (408, 429):
        raise _Incomplete(f"Infinity returned HTTP {status}. Check the server before retrying.")
    raise CommandRefusedError(
        _DENIED.get(
            status, f"Infinity returned HTTP {status}. Check the server address, selected items and settings."
        )
    )


class _Session:
    def __init__(self, driver):
        host, self.url = _endpoint(driver.config)
        self.account, self.bearer = _credentials(driver.config)
        self.refused = False
        self.record = driver.record_traffic
        tls = ssl.create_default_context() if driver.config["verify_ssl"] else False
        # Use the selected device adapter and capture only operation names and
        # statuses. The sign-in body and even successful replies can carry secrets.
        self.http = httpx.AsyncHTTPTransport(
            local_address=driver.local_address(host),
            verify=tls,
            trust_env=False,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
        )

    async def close(self):
        self.bearer = ""
        await self.http.aclose()

    async def _exchange(self, method, path, body, headers):
        req = httpx.Request(
            method,
            self.url + path,
            headers=headers,
            json=body,
            extensions={"timeout": httpx.Timeout(8, connect=4).as_dict()},
        )
        self.record("tx", method + " " + path)
        try:
            async with asyncio.timeout(12):
                response = await self.http.handle_async_request(req)
                try:
                    self.record("rx", f"HTTP {response.status_code} {path}")
                    return response.status_code, await _bounded(response)
                finally:
                    await response.aclose()
        except (httpx.HTTPError, OSError):
            raise ConnectionError(
                "No complete HTTPS reply. Check the Infinity server name, port and TLS certificate."
            ) from None

    async def _signin(self):
        self.bearer = ""
        status, raw = await self._exchange("POST", _LOGIN, self.account, {})
        if status in (400, 401, 403):
            raise ConnectionFaultError(_REJECT, code="auth_failed")
        _status(status)
        try:
            reply = _payload(_parse(raw))
        except CommandRefusedError as exc:
            raise ConnectionFaultError(
                "Check the Infinity sign-in and SDK v1.0 access.", code="auth_failed"
            ) from exc
        if not isinstance(reply, dict) or not reply.get("token"):
            raise ConnectionFaultError(_REJECT, code="auth_failed")
        self.bearer = _token(reply["token"])

    async def call(self, path, method="GET", body=None):
        if self.refused:
            raise ConnectionFaultError(_REJECT, code="auth_failed")
        try:
            return await self._authorized(path, method, body)
        except ConnectionFaultError:
            self.refused = True
            raise

    async def _authorized(self, path, method, body):
        renewing = bool(self.bearer and self.account)
        if not self.bearer:
            await self._signin()
        url = "/sdk/ping" if path == "ping" else _BASE + path
        for attempt in range(2):
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": "Bearer " + _token(self.bearer),
            }
            status, raw = await self._exchange(method, url, body, headers)
            if status != 401:
                _status(status)
                return None if status == 204 else _payload(_parse(raw))
            if attempt or not renewing:
                raise ConnectionFaultError(_REJECT, code="auth_failed")
            await self._signin()


def _first(row, *fields):
    return next((row[k] for k in fields if row.get(k) is not None), None)


def _scalar(value):
    if isinstance(value, dict):
        return _json(value)
    return "" if value is None else str(value)


def _label(row, default):
    value = _first(row, "name", "displayName", "title")
    return str(value or default)


def _local(value):
    if re.fullmatch(r"(?!sdk_)[A-Za-z0-9_-]{1,120}", value):
        return value
    return "sdk_" + hashlib.sha256(value.encode()).hexdigest()[:32]


def _id(kind, row):
    field = _ID_FIELDS.get(kind, kind + "ID")
    value = _first(row, "id", field, "contentID" if kind in _CONTENT else field)
    if isinstance(value, dict) and kind != "collection":
        value = value.get("value")
    _require(isinstance(value, (str, dict)) and value)
    return _scalar(value)


def _items(data, kind):
    if isinstance(data, dict):
        data = _first(
            data, _PATHS[kind], "mapperCollections" if kind == "collection" else kind + "s", "items", "results"
        )
    _require(isinstance(data, list))
    return data


def _records(data, kind):
    items = _items(data, kind)
    rows = {}
    for item in items:
        row = {"id": item} if isinstance(item, str) else item
        _require(isinstance(row, dict))
        key = _id(kind, row)
        _require(key not in rows)
        rows[key] = row
    return rows


def _number(value):
    if value is None:
        return None
    _require(type(value) in (int, float) and -1e308 <= value <= 1e308)
    return value


def _inset(row):
    pos = row.get("positionInfo") or {}
    _require(isinstance(pos, dict))
    fields = {k: _number(pos.get(v)) for k, v in _GEOMETRY.items()}
    fields.update(
        width=_number(row.get("width")),
        height=_number(row.get("height")),
        level=_number(row.get("audioLevel")),
        muted=row.get("muted"),
        content=_scalar(row.get("contentID")),
        current=True,
    )
    _require(fields["muted"] is None or type(fields["muted"]) is bool)
    _require(fields["level"] is None or fields["level"] in range(101))
    return fields


def _canvas(row):
    latency = row.get("uclientLatency")
    collection = _scalar(row.get("mapperCollectionID"))
    return {
        "app": _scalar(row.get("appID")),
        "collection": _local(collection) if collection else "",
        "collection_id": collection,
        "width": _number(row.get("width")),
        "height": _number(row.get("height")),
        "frame_rate": _number(row.get("frameRate")),
        "engine": _scalar(row.get("videoEngineID")),
        "gpu": _scalar(row.get("gpuSlotID")),
        "latency": "" if latency is None else _json(latency),
        "layout": _scalar(row.get("layoutID")),
    }


def _fields(kind, row):
    if kind == "canvas":
        return _canvas(row)
    if kind == "layout":
        return {"canvas": _scalar(row.get("canvasID"))}
    if kind == "collection":
        return {"app": _scalar(row.get("appID"))}
    if kind in _CONTENT:
        return {"app": _scalar(row.get("appID")), "kind": _scalar(row.get("type"))}
    return {}


def _roster(kind, rows):
    result = {}
    for key, row in rows.items():
        props = {"name": _label(row, key), "sdk_id": key, "description": str(row.get("description") or "")}
        props.update(_fields(kind, row))
        result[_local(key)] = props
    _require(len(result) == len(rows))
    return result


def _options(entries):
    return _json([{"value": key, "label": f"{v['name']} ({v['sdk_id']})"} for key, v in entries.items()])


def _equipment(data):
    choices = {"engine": {}, "gpu": {}}
    stack = [data]
    while stack:
        part = stack.pop()
        if isinstance(part, list):
            stack.extend(part)
        if isinstance(part, dict):
            stack.extend(part.values())
            _hardware_ids(part, choices)
    return {k + "_options": _json(list(values.values())) for k, values in choices.items()}


def _hardware_ids(row, choices):
    for kind, field in (("engine", "videoEngineID"), ("gpu", "gpuSlotID")):
        value = row.get(field)
        if isinstance(value, str) and value:
            choices[kind][value] = {"value": value, "label": _label(row, value)}


def _system(data):
    _require(isinstance(data, dict) and data)
    return {
        "server_name": _scalar(_first(data, "serverName", "hostname", "name")),
        "version": _scalar(_first(data, "version", "softwareVersion", "platformVersion")),
        **_equipment(data),
    }


def _route(links, canvases, ready):
    if not ready:
        return _INVALID_ROUTE
    if not links:
        return {"source": "", "canvas": "", "status": "Unmapped", "current": True}
    if len(links) != 1:
        return {"source": "", "canvas": "", "status": "Multiple canvases", "current": False}
    key = links[0]
    return {"source": key, "canvas": canvases[key]["name"], "status": "Mapped", "current": True}


def _object(text):
    try:
        value = json.loads(text, parse_constant=_invalid_number)
    except (ValueError, RecursionError):
        raise CommandParamError("Enter the complete JSON value shown by this server.") from None
    _check(value is not None and not isinstance(value, bool), "Enter the SDK value in JSON.")
    return value


def _collection(key, object_only=False):
    if key.startswith("{"):
        value = _object(key)
        _check(isinstance(value, dict) and value, "Enter a nonempty mapper collection ID object.")
        return value
    _check(not object_only, "This operation needs the collection ID as a JSON object from the SDK.")
    return key


def _amount(spec, value):
    if spec["type"] == "boolean":
        _check(str(value).lower() in ("true", "false", "1", "0"), "Choose mute on or off.")
        return str(value).lower() in ("true", "1")
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        raise CommandParamError("Enter a number for " + spec["label"] + ".") from None
    _check(spec.get("min", 0) <= number <= spec.get("max", 1e308), "Check the range for " + spec["label"] + ".")
    if spec["type"] == "integer":
        _check(number.is_integer(), "Enter a whole number for " + spec["label"] + ".")
        return int(number)
    return number


def _geometry(p):
    position = {wire: p[name] for name, wire in _GEOMETRY.items()}
    return {"positionInfo": position, "width": p["width"], "height": p["height"]}


def _settings(command, p):
    fields = {"name": p["name"], "description": p.get("description", "")}
    _check(
        len(fields["name"]) <= 60 and len(fields["description"]) <= 200,
        "Use up to 60 characters for the name and 200 for the description.",
    )
    if command.startswith("update_"):
        fields["id"] = p[_EDITS[command]]
    if command == "create_layout":
        fields["canvasID"] = p["canvas"]
    if command in ("create_canvas", "create_collection"):
        fields["appID"] = p["app"]
    if command.endswith("_canvas"):
        fields.update(_render(p))
    if "collection" in p:
        fields["mapperCollectionID" if command == "create_canvas" else "id"] = _collection(p["collection"])
    return fields


def _render(p):
    _check(p["frame_rate"] in ("0", "1", "5", "10", "15", "24", "30", "60"), "Choose a supported frame rate.")
    return {
        "width": p["width"],
        "height": p["height"],
        "videoEngineID": p["engine"],
        "gpuSlotID": p["gpu"],
        "uclientLatency": _object(p["latency"]),
        "frameRate": int(p["frame_rate"]),
    }


def _operation(command, p):
    if command in _EDITS:
        method = {"create": "POST", "update": "PUT"}[command.partition("_")[0]]
        return _PATHS[_EDITS[command]], method, _settings(command, p)
    if command not in _DELETES:
        return _canvas_command(command, p)
    kind = _DELETES[command]
    body = _collection(p[kind], True) if kind == "collection" else p[kind]
    return _PATHS[kind], "DELETE", body


def _canvas_command(command, p):
    target = {"canvasID": p["canvas"]}
    if command in ("apply_layout", "override_layout"):
        path = "layouts/" + command.split("_")[0]
        return path, "POST", {**target, "layoutID": p["layout"]}
    if command == "attach_canvas":
        return "canvas/attach", "POST", {**target, "mapperCollectionID": _collection(p["collection"])}
    if command in ("map_destination", "unmap_destination"):
        path = "canvas/" + command.replace("_", "/")
        return path, "POST", {**target, "destinationID": p["destination"]}
    if "inset" in p:
        return _modify_inset(command, {**target, "insetID": p["inset"]}, p)
    geometry = _FULL if command.startswith("fill_") else p
    return "canvas/map/source", "POST", {**target, "contentID": p[command.split("_")[1]], **_geometry(geometry)}


def _modify_inset(command, target, p):
    if command == "remove_inset":
        return "canvas/unmap/source", "POST", target
    if command == "move_inset":
        return "insets/position", "PUT", {**target, **_geometry(p)}
    return "insets/audio", "PUT", {**target, "audioLevel": p["level"], "muted": p["muted"]}


def _confirm_placement(command, p, entries):
    content = p.get("source", p.get("playlist"))
    geometry = _FULL if command.startswith("fill_") else p
    matches = (row for row in entries.values() if row["content"] == content)
    if not any(all(row[k] == geometry[k] for k in _FULL) for row in matches):
        raise _Incomplete("Cannot confirm a window at the requested position and size.")


def _confirm(command, p, entries):
    if "inset" not in p:
        return _confirm_placement(command, p, entries)
    key = _local(_json([p["canvas"], p["inset"]]))
    row = entries.get(key)
    if command == "remove_inset":
        _require(row is None)
        return
    _require(row is not None)
    fields = _FULL if command == "move_inset" else _AUDIO
    for field in fields:
        _require(row[field] == p[field])


class UserfulInfinityDriver(BaseDriver):
    DRIVER_INFO: ClassVar[dict] = {
        "id": "userful_infinity",
        "name": "Userful Infinity Platform",
        "manufacturer": "Userful",
        "category": "video",
        "author": "OpenAVC",
        "version": "1.0.0",
        "min_platform_version": "0.37.1",
        "transport": "http",
        "ports": [443],
        "protocols": ["https"],
        "verified": False,
        "simulated": True,
        "source_url": "https://docs.userful.com/api/userful-api-docs",
        "tags": ["video-wall", "layouts", "multiviewer", "av-over-ip", "decisions", "infinity"],
        "description": "Control Userful Infinity video walls. Recall layouts, route canvases to displays, position sources and "
        "playlists, and adjust audio for individual windows.",
        "compatible_models": [
            {
                "manufacturer": "Userful",
                "models": ["Infinity Platform", "Infinity 12.10"],
                "confidence": "untested",
                "notes": "Use the Infinity server running SDK API v1.0. The driver targets the server and its "
                "managed canvases, including Decisions.",
            }
        ],
        "discovery": {
            "manufacturer_alias": ["Userful", "Userful Corporation"],
            "hostname": ["(?i)^userful-discovery(?:[1-9]|[12][0-9]|30)?(?:\\.|$)"],
            "tcp_probe": {
                "port": 443,
                "tls": True,
                "cert_subject": "(?i)(?:^|[=, "
                ":])userful-discovery(?:[1-9]|[12][0-9]|30)?(?:[.][a-z0-9.-]+)?(?:$|[, \\n])",
                "extract_manufacturer": "Userful",
                "extract": {"model": "Infinity Platform"},
                "timeout_ms": 2400,
            },
        },
        "help": {
            "overview": "Add one Infinity server. A canvas is the work area for a wall. Each inset is a source or playlist "
            "window on that canvas. Apply a saved layout to recall the whole scene, or change individual windows. "
            "Use Map destination to send a canvas to a display.",
            "setup": "1. Enter the server’s fully qualified domain name and HTTPS port. Use your own authorized Infinity "
            "account or a current SDK token. The account must have access to the apps and canvases you want to "
            "control.\n"
            "2. Run Test Infinity access and refresh the system. Pick targets by name or enter the exact IDs from "
            "your server. Select an app when its sources or playlists are only available in that app.\n"
            "3. Start with a spare display. Applying a layout replaces the current windows. To save changes to an "
            "existing layout, use Overwrite layout.",
            "connection": "If Discovery misses the server, enter its DNS name manually. Check DNS, certificate trust and the "
            "SDK version. Replace an expired supplied token or use account sign-in for automatic renewal. A "
            "refused command can indicate missing rights. Check the feedback status and refresh the affected "
            "canvas before repeating a change.",
        },
        "default_config": {
            "host": "",
            "port": 443,
            "ssl": True,
            "verify_ssl": True,
            "username": "",
            "password": "",
            "api_token": "",
            "poll_interval": 15,
            "canvas_batch": 6,
        },
        "config_schema": {
            "host": {
                "type": "string",
                "label": "Infinity server name",
                "required": True,
                "help": "Use the server address from setup, without https:// or a path.",
            },
            "port": {"type": "integer", "default": 443, "label": "HTTPS port", "min": 1, "max": 65535},
            "verify_ssl": {
                "type": "boolean",
                "default": True,
                "label": "Verify TLS certificate",
                "help": "Leave on for a trusted certificate. Turn off only for a known server with a "
                "self-signed certificate on a trusted network.",
            },
            "username": {"type": "string", "label": "Infinity username"},
            "password": {"type": "string", "secret": True, "label": "Infinity password"},
            "api_token": {
                "type": "string",
                "secret": True,
                "label": "SDK token instead of password",
                "help": "Optional. Paste only the token. Leave username and password blank. Tokens last "
                "one month.",
            },
            "poll_interval": {
                "type": "integer",
                "label": "Refresh interval (s)",
                "min": 0,
                "default": 15,
                "help": "Set 0 for manual refresh with connection checks. Active canvas details "
                "refresh in batches.",
            },
            "canvas_batch": {
                "type": "integer",
                "label": "Canvases per refresh",
                "min": 1,
                "max": 100,
                "default": 6,
                "help": "Large systems rotate through canvases. Use Refresh canvas to read one immediately.",
            },
        },
        "actions": [
            {
                "id": "test_access",
                "label": "Test Infinity access",
                "icon": "plug-zap",
                "kind": "setup",
                "availability": "always",
                "confirm": "OpenAVC will reconnect and check the server, canvases and layouts. This does not change the "
                "wall.",
            }
        ],
        "quick_actions": ["apply_layout", "map_destination", "map_source", "refresh"],
        "state_variables": {
            "server_name": {"type": "string", "label": "Server"},
            "version": {"type": "string", "label": "Reported version"},
            "system_current": {"type": "boolean", "label": "System information current"},
            "reachable": {"type": "boolean", "label": "SDK answered"},
            "feedback_error": {"type": "string", "label": "Unavailable readings"},
            "last_error": {"type": "string", "label": "Last command issue"},
            "routes_current": {"type": "boolean", "label": "Display mappings complete"},
            "content_app": {"type": "string", "label": "Source and playlist filter"},
            "last_change": {"type": "string", "label": "Last accepted change"},
            "created_id": {"type": "string", "label": "ID returned on creation"},
            "app_count": {"type": "integer", "label": "Applications"},
            "app_options": {"type": "string", "label": "Application choices", "cloud_priority": "low"},
            "app_current": {"type": "boolean", "label": "Application list current"},
            "collection_count": {"type": "integer", "label": "Mapper collections"},
            "collection_options": {
                "type": "string",
                "label": "Mapper collection choices",
                "cloud_priority": "low",
            },
            "collection_current": {"type": "boolean", "label": "Mapper collection list current"},
            "layout_count": {"type": "integer", "label": "Layouts"},
            "layout_options": {"type": "string", "label": "Layout choices", "cloud_priority": "low"},
            "layout_current": {"type": "boolean", "label": "Layout list current"},
            "canvas_count": {"type": "integer", "label": "Canvases"},
            "canvas_options": {"type": "string", "label": "Canvas choices", "cloud_priority": "low"},
            "canvas_current": {"type": "boolean", "label": "Canvas list current"},
            "destination_count": {"type": "integer", "label": "Destinations"},
            "destination_options": {"type": "string", "label": "Destination choices", "cloud_priority": "low"},
            "destination_current": {"type": "boolean", "label": "Destination list current"},
            "source_count": {"type": "integer", "label": "Sources"},
            "source_options": {"type": "string", "label": "Source choices", "cloud_priority": "low"},
            "source_current": {"type": "boolean", "label": "Source list current"},
            "playlist_count": {"type": "integer", "label": "Playlists"},
            "playlist_options": {"type": "string", "label": "Playlist choices", "cloud_priority": "low"},
            "playlist_current": {"type": "boolean", "label": "Playlist list current"},
            "inset_count": {"type": "integer", "label": "Insets"},
            "inset_options": {"type": "string", "label": "Inset choices", "cloud_priority": "low"},
            "engine_options": {"type": "string", "label": "Video engine choices", "cloud_priority": "low"},
            "gpu_options": {"type": "string", "label": "GPU slot choices", "cloud_priority": "low"},
        },
        "child_entity_types": {
            "app": {
                "label": "Application",
                "label_plural": "Applications",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["sdk_id"],
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "sdk_id": {"type": "string", "label": "SDK ID"},
                    "description": {"type": "string", "label": "Description"},
                },
            },
            "collection": {
                "label": "Mapper collection",
                "label_plural": "Mapper collections",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["app", "canvases"],
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "sdk_id": {"type": "string", "label": "SDK ID"},
                    "description": {"type": "string", "label": "Description"},
                    "app": {"type": "string", "label": "Application ID"},
                    "canvases": {"type": "string", "label": "Canvas IDs"},
                    "members_current": {"type": "boolean", "label": "Membership checked"},
                },
            },
            "layout": {
                "label": "Layout",
                "label_plural": "Layouts",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["sdk_id", "description"],
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "sdk_id": {"type": "string", "label": "SDK ID"},
                    "description": {"type": "string", "label": "Description"},
                    "canvas": {"type": "string", "label": "Canvas ID"},
                },
            },
            "canvas": {
                "label": "Canvas",
                "label_plural": "Canvases",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["layout", "inset_count", "destinations"],
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "sdk_id": {"type": "string", "label": "SDK ID"},
                    "description": {"type": "string", "label": "Description"},
                    "app": {"type": "string", "label": "Application ID"},
                    "collection": {"type": "string", "label": "Mapper collection key"},
                    "collection_id": {"type": "string", "label": "Collection SDK ID"},
                    "width": {"type": "integer", "label": "Width (pixels)", "control": True},
                    "height": {"type": "integer", "label": "Height (pixels)", "control": True},
                    "frame_rate": {"type": "number", "label": "Frame rate"},
                    "engine": {"type": "string", "label": "Video engine"},
                    "gpu": {"type": "string", "label": "GPU slot"},
                    "latency": {"type": "string", "label": "uClient latency (JSON)"},
                    "layout": {"type": "string", "label": "Reported layout ID", "control": True},
                    "destinations": {"type": "string", "label": "Display names"},
                    "inset_count": {"type": "integer", "label": "Windows"},
                    "insets_current": {"type": "boolean", "label": "Window list current"},
                    "destinations_current": {"type": "boolean", "label": "Display list current"},
                },
            },
            "destination": {
                "label": "Destination",
                "label_plural": "Destinations",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["canvas", "status"],
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "sdk_id": {"type": "string", "label": "SDK ID"},
                    "source": {
                        "type": "string",
                        "label": "Mapped canvas key",
                        "control": True,
                        "cloud_priority": "high",
                    },
                    "canvas": {"type": "string", "label": "Mapped canvas"},
                    "status": {"type": "string", "label": "Mapping status"},
                    "current": {"type": "boolean", "label": "Mapping known"},
                    "description": {"type": "string", "label": "Description"},
                },
            },
            "source": {
                "label": "Source",
                "label_plural": "Sources",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["app", "sdk_id"],
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "sdk_id": {"type": "string", "label": "SDK ID"},
                    "description": {"type": "string", "label": "Description"},
                    "app": {"type": "string", "label": "Application ID"},
                    "kind": {"type": "string", "label": "Content type"},
                },
            },
            "playlist": {
                "label": "Playlist",
                "label_plural": "Playlists",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["app", "sdk_id"],
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "sdk_id": {"type": "string", "label": "SDK ID"},
                    "description": {"type": "string", "label": "Description"},
                    "app": {"type": "string", "label": "Application ID"},
                    "kind": {"type": "string", "label": "Content type"},
                },
            },
            "inset": {
                "label": "Inset",
                "label_plural": "Insets",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["canvas", "level", "muted"],
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "sdk_id": {"type": "string", "label": "SDK ID"},
                    "canvas": {"type": "string", "label": "Canvas ID"},
                    "content": {"type": "string", "label": "Source or playlist ID"},
                    "x": {
                        "type": "number",
                        "label": "Horizontal position",
                        "control": True,
                        "min": 0,
                        "max": 100,
                        "unit": "%",
                    },
                    "y": {
                        "type": "number",
                        "label": "Vertical position",
                        "control": True,
                        "min": 0,
                        "max": 100,
                        "unit": "%",
                    },
                    "layer": {"type": "number", "label": "Layer", "control": True},
                    "width": {
                        "type": "number",
                        "label": "Width",
                        "control": True,
                        "min": 1,
                        "max": 100,
                        "unit": "%",
                    },
                    "height": {
                        "type": "number",
                        "label": "Height",
                        "control": True,
                        "min": 1,
                        "max": 100,
                        "unit": "%",
                    },
                    "level": {
                        "type": "integer",
                        "label": "Audio level",
                        "control": True,
                        "min": 0,
                        "max": 100,
                        "unit": "%",
                    },
                    "muted": {"type": "boolean", "label": "Muted", "control": True},
                    "current": {"type": "boolean", "label": "Window readings current"},
                },
            },
        },
        "routing": {
            "planes": [
                {
                    "label": "Canvas to display",
                    "source_child_type": "canvas",
                    "destination_child_type": "destination",
                    "command": "map_destination",
                    "source_param": "canvas",
                    "destination_param": "destination",
                    "route_property": "source",
                }
            ]
        },
        "commands": {
            "refresh": {
                "label": "Refresh system",
                "help": "Read the server, accessible items and a batch of canvas mappings and windows.",
                "query_for": "system_current",
            },
            "apply_layout": {
                "label": "Apply layout",
                "help": "Replace the windows on the selected canvas with this saved layout. Allow time for "
                "the wall to update.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    },
                    "layout": {
                        "type": "string",
                        "required": True,
                        "options_state": "layout_options",
                        "label": "Layout",
                    },
                },
            },
            "map_destination": {
                "label": "Map destination",
                "help": "Show the canvas on the selected display. Check mapping status after changing it.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    },
                    "destination": {
                        "type": "string",
                        "required": True,
                        "options_state": "destination_options",
                        "label": "Destination",
                    },
                },
            },
            "unmap_destination": {
                "label": "Unmap destination",
                "help": "Detach this display from the selected canvas.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    },
                    "destination": {
                        "type": "string",
                        "required": True,
                        "options_state": "destination_options",
                        "label": "Destination",
                    },
                },
            },
            "map_source": {
                "label": "Place source",
                "help": "Add a source window. Position and size use percentages. Layer starts at zero.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    },
                    "source": {
                        "type": "string",
                        "required": True,
                        "options_state": "source_options",
                        "label": "Source",
                    },
                    "x": {"type": "number", "label": "X (%)", "required": True, "min": 0, "max": 100},
                    "y": {"type": "number", "label": "Y (%)", "required": True, "min": 0, "max": 100},
                    "layer": {"type": "number", "label": "Layer", "required": True, "min": 0},
                    "width": {"type": "number", "label": "Width (%)", "required": True, "min": 1, "max": 100},
                    "height": {"type": "number", "label": "Height (%)", "required": True, "min": 1, "max": 100},
                },
            },
            "fill_source": {
                "label": "Fill canvas with source",
                "help": "Add a full-size source window at the origin on layer zero. Other windows remain on "
                "the canvas.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    },
                    "source": {
                        "type": "string",
                        "required": True,
                        "options_state": "source_options",
                        "label": "Source",
                    },
                },
            },
            "map_playlist": {
                "label": "Place playlist",
                "help": "Add a playlist window. Position and size use percentages. Layer starts at zero.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    },
                    "playlist": {
                        "type": "string",
                        "required": True,
                        "options_state": "playlist_options",
                        "label": "Playlist",
                    },
                    "x": {"type": "number", "label": "X (%)", "required": True, "min": 0, "max": 100},
                    "y": {"type": "number", "label": "Y (%)", "required": True, "min": 0, "max": 100},
                    "layer": {"type": "number", "label": "Layer", "required": True, "min": 0},
                    "width": {"type": "number", "label": "Width (%)", "required": True, "min": 1, "max": 100},
                    "height": {"type": "number", "label": "Height (%)", "required": True, "min": 1, "max": 100},
                },
            },
            "fill_playlist": {
                "label": "Fill canvas with playlist",
                "help": "Add a full-size playlist window at the origin on layer zero. Other windows remain "
                "on the canvas.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    },
                    "playlist": {
                        "type": "string",
                        "required": True,
                        "options_state": "playlist_options",
                        "label": "Playlist",
                    },
                },
            },
            "move_inset": {
                "label": "Move and resize window",
                "help": "Set position, size and layer for an existing window.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    },
                    "inset": {
                        "type": "string",
                        "required": True,
                        "options_state": "inset_options",
                        "label": "Window on canvas",
                    },
                    "x": {"type": "number", "label": "X (%)", "required": True, "min": 0, "max": 100},
                    "y": {"type": "number", "label": "Y (%)", "required": True, "min": 0, "max": 100},
                    "layer": {"type": "number", "label": "Layer", "required": True, "min": 0},
                    "width": {"type": "number", "label": "Width (%)", "required": True, "min": 1, "max": 100},
                    "height": {"type": "number", "label": "Height (%)", "required": True, "min": 1, "max": 100},
                },
            },
            "set_audio": {
                "label": "Set window audio",
                "help": "Set the window level and mute together.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    },
                    "inset": {
                        "type": "string",
                        "required": True,
                        "options_state": "inset_options",
                        "label": "Window on canvas",
                    },
                    "level": {"type": "integer", "label": "Level (%)", "required": True, "min": 0, "max": 100},
                    "muted": {"type": "boolean", "label": "Mute", "required": True},
                },
            },
            "set_volume": {
                "label": "Set window volume",
                "help": "Read the window first to preserve its mute setting.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    },
                    "inset": {
                        "type": "string",
                        "required": True,
                        "options_state": "inset_options",
                        "label": "Window on canvas",
                    },
                    "level": {"type": "integer", "label": "Level (%)", "required": True, "min": 0, "max": 100},
                },
            },
            "set_mute": {
                "label": "Set window mute",
                "help": "Mute or restore this window while keeping the reported level.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    },
                    "inset": {
                        "type": "string",
                        "required": True,
                        "options_state": "inset_options",
                        "label": "Window on canvas",
                    },
                    "muted": {"type": "boolean", "label": "Mute", "required": True},
                },
            },
            "remove_inset": {
                "label": "Remove window",
                "help": "Remove one window from this canvas. The original content remains available.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    },
                    "inset": {
                        "type": "string",
                        "required": True,
                        "options_state": "inset_options",
                        "label": "Window on canvas",
                    },
                },
                "confirm": "Remove this window and its placement from the live canvas? The source or "
                "playlist stays available.",
            },
            "refresh_canvas": {
                "label": "Refresh canvas",
                "help": "Read this canvas’s windows and destinations now.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    }
                },
                "query_for": "inset_count",
            },
            "get_members": {
                "label": "List collection canvases",
                "help": "Read the collection’s current canvas IDs. Use the collection’s SDK identifier object.",
                "params": {
                    "collection": {
                        "type": "string",
                        "required": True,
                        "options_state": "collection_options",
                        "label": "Mapper collection",
                    }
                },
                "query_for": "collection_count",
            },
            "attach_canvas": {
                "label": "Attach canvas to collection",
                "help": "Associate a canvas with a mapper collection.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    },
                    "collection": {
                        "type": "string",
                        "required": True,
                        "options_state": "collection_options",
                        "label": "Mapper collection",
                    },
                },
                "confirm": "Change the canvas collection?",
            },
            "get_sources": {
                "label": "List sources",
                "help": "Choose an application to filter both content lists. Leave it empty for all available "
                "content.",
                "params": {
                    "app": {
                        "type": "string",
                        "required": False,
                        "options_state": "app_options",
                        "label": "Application",
                    }
                },
                "query_for": "source_count",
            },
            "get_playlists": {
                "label": "List playlists",
                "help": "Choose an application to filter both content lists. Leave it empty for all "
                "available content.",
                "params": {
                    "app": {
                        "type": "string",
                        "required": False,
                        "options_state": "app_options",
                        "label": "Application",
                    }
                },
                "query_for": "playlist_count",
            },
            "get_apps": {
                "label": "List applications",
                "help": "Reload the applications available to this account.",
                "query_for": "app_count",
            },
            "get_canvases": {
                "label": "List canvases",
                "help": "Reload the canvases available to this account.",
                "query_for": "canvas_count",
            },
            "get_layouts": {
                "label": "List layouts",
                "help": "Reload the layouts available to this account.",
                "query_for": "layout_count",
            },
            "get_collections": {
                "label": "List mapper collections",
                "help": "Reload the mapper collections available to this account.",
                "query_for": "collection_count",
            },
            "get_destinations": {
                "label": "List destinations",
                "help": "Reload the destinations available to this account.",
                "query_for": "destination_count",
            },
            "get_system": {
                "label": "Read system information",
                "help": "Refresh the platform and available video engine and GPU choices.",
                "query_for": "system_current",
            },
            "ping": {
                "label": "Check SDK",
                "help": "Check whether the HTTPS SDK responds.",
                "query_for": "reachable",
            },
            "create_layout": {
                "label": "Save new layout",
                "help": "Save the current windows and positions on this canvas as a new layout.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    },
                    "name": {
                        "type": "string",
                        "label": "Name",
                        "required": True,
                        "help": "Up to 60 characters.",
                    },
                    "description": {
                        "type": "string",
                        "label": "Description",
                        "required": False,
                        "help": "Up to 200 characters. Leave empty to save an empty description.",
                    },
                },
                "confirm": "Save the canvas as a new layout?",
            },
            "override_layout": {
                "label": "Overwrite layout",
                "help": "Replace this saved layout with the current windows and positions on the chosen "
                "canvas.",
                "params": {
                    "layout": {
                        "type": "string",
                        "required": True,
                        "options_state": "layout_options",
                        "label": "Layout",
                    },
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    },
                },
                "confirm": "Overwrite this saved layout with the current canvas?",
            },
            "create_collection": {
                "label": "Create collection",
                "help": "Create a mapper collection for the selected application.",
                "params": {
                    "app": {
                        "type": "string",
                        "required": True,
                        "options_state": "app_options",
                        "label": "Application",
                    },
                    "name": {
                        "type": "string",
                        "label": "Name",
                        "required": True,
                        "help": "Up to 60 characters.",
                    },
                    "description": {
                        "type": "string",
                        "label": "Description",
                        "required": False,
                        "help": "Up to 200 characters. Leave empty to save an empty description.",
                    },
                },
                "confirm": "Create a mapper collection?",
            },
            "create_canvas": {
                "label": "Create canvas",
                "help": "Use the engine and GPU IDs from system information. Enter the server’s own latency "
                "value.",
                "params": {
                    "app": {
                        "type": "string",
                        "required": True,
                        "options_state": "app_options",
                        "label": "Application",
                    },
                    "collection": {
                        "type": "string",
                        "required": False,
                        "options_state": "collection_options",
                        "label": "Mapper collection",
                    },
                    "name": {
                        "type": "string",
                        "label": "Name",
                        "required": True,
                        "help": "Up to 60 characters.",
                    },
                    "description": {
                        "type": "string",
                        "label": "Description",
                        "required": False,
                        "help": "Up to 200 characters. Leave empty to save an empty description.",
                    },
                    "width": {
                        "type": "integer",
                        "label": "Width (pixels)",
                        "required": True,
                        "min": 1,
                        "max": 2147483647,
                    },
                    "height": {
                        "type": "integer",
                        "label": "Height (pixels)",
                        "required": True,
                        "min": 1,
                        "max": 2147483647,
                    },
                    "engine": {
                        "type": "string",
                        "required": True,
                        "options_state": "engine_options",
                        "label": "Video engine",
                    },
                    "gpu": {
                        "type": "string",
                        "required": True,
                        "options_state": "gpu_options",
                        "label": "GPU slot",
                    },
                    "frame_rate": {
                        "type": "enum",
                        "label": "Frame rate",
                        "required": True,
                        "values": ["0", "1", "5", "10", "15", "24", "30", "60"],
                        "help": "Choose 0 for unlimited.",
                    },
                    "latency": {
                        "type": "string",
                        "label": "uClient latency (JSON)",
                        "required": True,
                        "help": "Copy the JSON value from a canvas with the desired latency on this server.",
                    },
                },
                "confirm": "Create this canvas on Infinity?",
            },
            "update_canvas": {
                "label": "Update canvas",
                "help": "Enter the complete canvas settings. Changes can interrupt the displays.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    },
                    "name": {
                        "type": "string",
                        "label": "Name",
                        "required": True,
                        "help": "Up to 60 characters.",
                    },
                    "description": {
                        "type": "string",
                        "label": "Description",
                        "required": False,
                        "help": "Up to 200 characters. Leave empty to save an empty description.",
                    },
                    "width": {
                        "type": "integer",
                        "label": "Width (pixels)",
                        "required": True,
                        "min": 1,
                        "max": 2147483647,
                    },
                    "height": {
                        "type": "integer",
                        "label": "Height (pixels)",
                        "required": True,
                        "min": 1,
                        "max": 2147483647,
                    },
                    "engine": {
                        "type": "string",
                        "required": True,
                        "options_state": "engine_options",
                        "label": "Video engine",
                    },
                    "gpu": {
                        "type": "string",
                        "required": True,
                        "options_state": "gpu_options",
                        "label": "GPU slot",
                    },
                    "frame_rate": {
                        "type": "enum",
                        "label": "Frame rate",
                        "required": True,
                        "values": ["0", "1", "5", "10", "15", "24", "30", "60"],
                        "help": "Choose 0 for unlimited.",
                    },
                    "latency": {
                        "type": "string",
                        "label": "uClient latency (JSON)",
                        "required": True,
                        "help": "Copy the JSON value from a canvas with the desired latency on this server.",
                    },
                },
                "confirm": "Update this canvas and its rendering settings?",
            },
            "update_layout": {
                "label": "Edit layout",
                "help": "Replace the name and description of this layout.",
                "params": {
                    "layout": {
                        "type": "string",
                        "required": True,
                        "options_state": "layout_options",
                        "label": "Layout",
                    },
                    "name": {
                        "type": "string",
                        "label": "Name",
                        "required": True,
                        "help": "Up to 60 characters.",
                    },
                    "description": {
                        "type": "string",
                        "label": "Description",
                        "required": False,
                        "help": "Up to 200 characters. Leave empty to save an empty description.",
                    },
                },
                "confirm": "Save the new layout details?",
            },
            "delete_layout": {
                "label": "Delete layout",
                "help": "Permanently delete this layout from Infinity.",
                "params": {
                    "layout": {
                        "type": "string",
                        "required": True,
                        "options_state": "layout_options",
                        "label": "Layout",
                    }
                },
                "confirm": "Permanently delete this layout? This can affect other users and displays.",
            },
            "update_collection": {
                "label": "Edit collection",
                "help": "Replace the name and description of this collection.",
                "params": {
                    "collection": {
                        "type": "string",
                        "required": True,
                        "options_state": "collection_options",
                        "label": "Mapper collection",
                    },
                    "name": {
                        "type": "string",
                        "label": "Name",
                        "required": True,
                        "help": "Up to 60 characters.",
                    },
                    "description": {
                        "type": "string",
                        "label": "Description",
                        "required": False,
                        "help": "Up to 200 characters. Leave empty to save an empty description.",
                    },
                },
                "confirm": "Save the new collection details?",
            },
            "delete_collection": {
                "label": "Delete collection",
                "help": "Permanently delete this collection from Infinity.",
                "params": {
                    "collection": {
                        "type": "string",
                        "required": True,
                        "options_state": "collection_options",
                        "label": "Mapper collection",
                    }
                },
                "confirm": "Permanently delete this collection? This can affect other users and displays.",
            },
            "delete_canvas": {
                "label": "Delete canvas",
                "help": "Permanently delete this canvas from Infinity.",
                "params": {
                    "canvas": {
                        "type": "string",
                        "required": True,
                        "options_state": "canvas_options",
                        "label": "Canvas",
                    }
                },
                "confirm": "Permanently delete this canvas? This can affect other users and displays.",
            },
        },
    }

    def __init__(self, device_id, config, state, events):
        super().__init__(device_id, {**self.DRIVER_INFO["default_config"], **config}, state, events)
        self._session = None
        self._lock = asyncio.Lock()
        self._rosters = {k: {} for k in (*_ROSTERS, "inset")}
        self._windows = {}
        self._links = {}
        self._errors = {}
        self._app = None
        self._cursor = 0
        self._tick = 0

    async def _create_transport(self, transport_type):
        self._session = _Session(self)

    def _link_alive(self):
        return self._session is not None

    async def _post_connect(self):
        try:
            await self._system()
        except CommandRefusedError as exc:
            raise ConnectionFaultError(str(exc), code="invalid_config") from exc

    async def _system(self):
        info = _system(await self._session.call("systeminfo"))
        self.set_states({**info, "system_current": True, "reachable": True})

    async def _initial_sync(self):
        self._tick = self._cursor = 0
        self._errors.clear()
        self.set_states({"last_error": "", "last_change": "", "created_id": "", "content_app": self._app or ""})
        await self.poll()

    async def _liveness_probe(self):
        if not self._lock.locked():
            async with self._lock:
                await self._system()

    async def _close_session(self):
        async with self._lock:
            session, self._session = self._session, None
            self._stale()
            if session:
                await session.close()

    def _stale(self):
        self.set_states(
            {
                **{k + "_current": False for k in _ROSTERS},
                "system_current": False,
                "routes_current": False,
                "reachable": False,
            }
        )
        values = {
            "destination": _INVALID_ROUTE,
            "canvas": {"destinations_current": False, "insets_current": False, "layout": ""},
            "inset": {"current": False},
            "collection": {"members_current": False},
        }
        updates = [(kind, k, v) for kind, v in values.items() for k in self.list_children(kind)]
        self.set_children_state_batch(updates)
        self._links.clear()
        self._windows.clear()

    async def run_setup_action(self, action_id, params, progress):
        if action_id != "test_access":
            raise ValueError("Choose Test Infinity access.")
        await progress("Signing in to the Infinity server…", 15)
        async with self._lock:
            session = self._session or _Session(self)
            try:
                _system(await session.call("systeminfo"))
                counts = []
                for kind in ("canvas", "layout"):
                    rows = _records(await session.call(_PATHS[kind]), kind)
                    counts.append(f"{_PATHS[kind].capitalize()} {len(rows)}")
            finally:
                if session is not self._session:
                    await session.close()
        await progress("Read the server and wall lists.", 100)
        return {"success": True, "message": "Infinity answered. " + " · ".join(counts) + "."}

    def _publish(self, kind, entries):
        updates = []
        for key, values in entries.items():
            self.register_child(kind, key, initial_state=values)
            updates.append((kind, key, values))
        for removed in set(self.list_children(kind)) - entries.keys():
            self.deregister_child(kind, removed)
        self.set_children_state_batch(updates)
        self._rosters[kind] = entries
        self.set_states({kind + "_options": _options(entries), kind + "_count": len(entries)})

    async def _list(self, kind):
        if kind in _CONTENT:
            data = await self._session.call(_PATHS[kind], "POST", self._app)
        else:
            data = await self._session.call(_PATHS[kind])
        values = _roster(kind, _records(data, kind))
        self._publish(kind, values)
        self.set_state(kind + "_current", True)
        if kind == "canvas":
            self._trim(values)

    def _trim(self, canvases):
        live = {row["sdk_id"] for row in canvases.values()}
        for removed in (self._windows.keys() | self._links.keys()) - live:
            self._windows.pop(removed, None)
            self._links.pop(removed, None)
            self._errors.pop(("windows", removed), None)
            self._errors.pop(("links", removed), None)

    def _canvas_state(self, key, **props):
        local = _local(key)
        if local in self._rosters["canvas"]:
            self.set_child_state_batch("canvas", local, props)

    async def _read_links(self, key):
        rows = _records(await self._session.call("canvas/destinations", "POST", key), "destination")
        names = [self._rosters["destination"].get(_local(k), {}).get("name", k) for k in rows]
        self._links[key] = set(rows)
        self._canvas_state(key, destinations=", ".join(names), destinations_current=True)

    async def _read_windows(self, key):
        rows = _records(await self._session.call("insets", "POST", key), "inset")
        entries = {}
        for uid, row in rows.items():
            _require(row.get("canvasID", key) == key)
            fields = _inset(row)
            label = _label(row, self._content_name(fields["content"]) or uid)
            local = _local(_json([key, uid]))
            entries[local] = {**fields, "sdk_id": uid, "name": label, "canvas": key}
        self._windows[key] = entries
        self._canvas_state(key, insets_current=True, inset_count=len(entries))

    def _content_name(self, key):
        for kind in _CONTENT:
            info = self._rosters[kind].get(_local(key))
            if info:
                return info["name"]
        return key

    def _window_list(self):
        result = {}
        for key, entries in self._windows.items():
            name = self._rosters["canvas"].get(_local(key), {}).get("name", key)
            for uid, row in entries.items():
                result[uid] = {**row, "name": f"{name} · {row['name']}"}
        self._publish("inset", result)

    def _routes(self):
        canvases = self._rosters["canvas"]
        known = {row["sdk_id"]: local for local, row in canvases.items()}
        ready = all(
            (
                self.get_state("canvas_current"),
                self.get_state("destination_current"),
                known.keys() <= self._links.keys(),
            )
        )
        index = {}
        for key, local in known.items():
            for display in self._links.get(key, ()):
                index.setdefault(display, []).append(local)
        changes = []
        for local, row in self._rosters["destination"].items():
            values = _route(index.get(row["sdk_id"], []), canvases, ready)
            changes.append(("destination", local, values))
        self.set_children_state_batch(changes)
        self.set_state("routes_current", bool(ready))

    async def _members(self, key):
        if _local(key) in self._rosters["collection"]:
            self.set_child_state_batch("collection", _local(key), {"members_current": False})
        data = await self._session.call("mappercollections/canvases", "POST", _collection(key, True))
        ids = list(_records(data, "canvas"))
        if _local(key) in self._rosters["collection"]:
            self.set_child_state_batch(
                "collection", _local(key), {"canvases": _json(ids), "members_current": True}
            )
        return ids

    async def _read(self, kind, key):
        if kind == "system":
            return await self._system()
        if kind == "windows":
            return await self._read_windows(key)
        if kind == "links":
            return await self._read_links(key)
        return await self._list(kind)

    def _invalidate(self, kind, key):
        if kind == "windows":
            for row in self._windows.get(key, {}).values():
                row.update(current=False, muted=None, level=None)
            self._canvas_state(key, insets_current=False)
        elif kind == "links":
            self._links.pop(key, None)
            self._canvas_state(key, destinations_current=False, destinations="")
        else:
            self.set_state(kind + "_current", False)

    async def _try_read(self, kind, key=""):
        try:
            await self._read(kind, key)
        except CommandRefusedError as exc:
            self._invalidate(kind, key)
            self._errors[kind, key] = str(exc)
            return False
        self._errors.pop((kind, key), None)
        return True

    def _report(self):
        self._routes()
        self._window_list()
        problems = [f"{kind} {key} — {issue}" for (kind, key), issue in self._errors.items()]
        self.set_state("feedback_error", " ".join(problems[:5]))

    def _batch(self):
        rows = list(self._rosters["canvas"].values())
        size = min(len(rows), int(self.config["canvas_batch"]))
        selected = (rows + rows)[self._cursor : self._cursor + size]
        self._cursor = (self._cursor + size) % max(1, len(rows))
        return [r["sdk_id"] for r in selected]

    async def _refresh(self, kinds=(), canvases=None, strict=True):
        result = []
        for kind in kinds:
            result.append(await self._try_read(kind))
        for key in self._batch() if canvases is None else canvases:
            result.append(await self._try_read("windows", key))
            result.append(await self._try_read("links", key))
        self._report()
        if strict and not all(result):
            raise CommandRefusedError(self.get_state("feedback_error"))
        return True

    async def poll(self):
        async with self._lock:
            kinds = _CORE if self._tick % 4 else _ROSTERS
            if self._tick and self._tick % 4 == 0:
                kinds = ("system", *kinds)
            self._tick += 1
            try:
                await self._refresh(kinds, strict=False)
            except (ConnectionError, asyncio.CancelledError):
                self._stale()
                raise

    async def refresh_children(self):
        async with self._lock:
            await self._refresh(_ROSTERS)
            return {k: len(v) for k, v in self._rosters.items()}

    def _option(self, kind, value):
        if kind in ("engine", "gpu"):
            return value
        entry = self._rosters[kind].get(value)
        if entry:
            return entry["sdk_id"]
        _check(
            not re.fullmatch(r"sdk_[a-f0-9]{32}", value),
            "This selection is no longer available. Refresh and choose it again.",
        )
        return value

    def _param(self, spec, value):
        if spec["type"] not in ("string", "enum"):
            return _amount(spec, value)
        text = str(value).strip()
        _check(re.fullmatch(r"[^\x00-\x1f\x7f]+", text), "Enter a single value for " + spec["label"] + ".")
        if "options_state" in spec:
            return self._option(spec["options_state"].removesuffix("_options"), text)
        return text

    def _params(self, command, raw):
        spec = self.DRIVER_INFO["commands"].get(command)
        _check(spec is not None, "Choose a listed Infinity command.")
        result = {}
        raw = raw or {}
        for key, field in spec.get("params", {}).items():
            if raw.get(key) in (None, ""):
                _check(not field["required"], "Choose " + field["label"].lower() + ".")
                continue
            result[key] = self._param(field, raw[key])
        if "inset" in result:
            chosen = self._rosters["inset"].get(raw["inset"])
            _check(
                not chosen or chosen["canvas"] == result["canvas"], "Choose a window on the selected canvas."
            )
        return result

    async def _query(self, command, p):
        if command == "refresh":
            return await self._refresh(("system", *_ROSTERS))
        if command == "refresh_canvas":
            return await self._refresh(("canvas",), [p["canvas"]])
        if command == "get_members":
            return await self._members(p["collection"])
        if command == "ping":
            await self._session.call("ping")
            self.set_state("reachable", True)
            return True
        return await self._query_list(command, p)

    async def _query_list(self, command, p):
        if command in ("get_sources", "get_playlists"):
            self._app = p.get("app")
            self.set_state("content_app", self._app or "")
            return await self._refresh(_CONTENT, [])
        kind = "system" if command == "get_system" else _INDEX[command]
        return await self._refresh([kind], [])

    async def _preserve(self, command, p):
        key = p["canvas"]
        ok = await self._try_read("windows", key)
        self._report()
        _check(ok, "Cannot read the current audio. Use Set window audio to specify both values.")
        row = self._windows[key].get(_local(_json([key, p["inset"]])), {})
        other = "level" if command == "set_mute" else "muted"
        _check(
            row.get(other) is not None, "Audio status unavailable. Use Set window audio to specify both values."
        )
        p[other] = row[other]

    async def _change(self, command, p):
        if command in ("set_mute", "set_volume"):
            await self._preserve(command, p)
        path, method, body = _operation(command, p)
        try:
            receipt = await self._session.call(path, method, body)
        except ConnectionFaultError:
            raise
        except (ConnectionError, _Incomplete) as exc:
            self._stale()
            raise CommandPartialError(
                "No clear reply from Infinity. Check the wall before repeating the change."
            ) from exc
        self.set_state("last_change", self.DRIVER_INFO["commands"][command]["label"])
        await self._after(command, p, receipt)
        return True

    async def _after(self, command, p, receipt):
        try:
            await self._read_back(command, p, receipt)
        except (ConnectionError, CommandRefusedError) as exc:
            self._fault(exc)
            raise CommandPartialError(
                f"Infinity accepted the request. Refresh to confirm the result. {exc}"
            ) from exc

    async def _read_back(self, command, p, receipt):
        if command.startswith("create_"):
            value = receipt.get("id") if isinstance(receipt, dict) else receipt
            self.set_state("created_id", _scalar(value))
        kind = _EDITS.get(command) or _DELETES.get(command) or _AFTER.get(command)
        if command == "attach_canvas":
            return await self._attached(p)
        if kind in ("layout", "collection"):
            return await self._refresh([kind], [])
        if kind == "canvas" and command != "apply_layout":
            return await self._canvas_edit(command, p)
        await self._canvas_feedback(command, p)

    async def _canvas_edit(self, command, p):
        self._invalidate_members()
        before = set(self._rosters["canvas"])
        if not await self._try_read("canvas"):
            self._report()
            raise _Incomplete("Cannot confirm the current canvas list.")
        live = self._rosters["canvas"]
        targets = [r["sdk_id"] for key, r in live.items() if key not in before]
        if command == "update_canvas":
            targets.append(p["canvas"])
        return await self._refresh([], targets[: int(self.config["canvas_batch"])])

    def _invalidate_members(self):
        changes = [("collection", key, {"members_current": False}) for key in self.list_children("collection")]
        self.set_children_state_batch(changes)

    async def _attached(self, p):
        self._invalidate_members()
        await self._refresh(["canvas", "collection"], [])
        if p["collection"].startswith("{"):
            _require(p["canvas"] in await self._members(p["collection"]))

    async def _canvas_feedback(self, command, p):
        key = p["canvas"]
        if "destination" in p:
            return await self._verify_display(key, p["destination"], command == "map_destination")
        if command == "apply_layout":
            return await self._refresh(["canvas"], [key])
        ok = await self._try_read("windows", key)
        self._report()
        if not ok:
            raise _Incomplete("Window readings are unavailable.")
        _confirm(command, p, self._windows[key])

    async def _verify_display(self, key, display, expected):
        owners = {canvas for canvas, ids in self._links.items() if display in ids}
        checks = [await self._try_read("links", canvas) for canvas in sorted(owners | {key})]
        self._report()
        if not all(checks) or (display in self._links[key]) != expected:
            raise _Incomplete("The requested display mapping is not confirmed.")

    def _fault(self, exc):
        if isinstance(exc, ConnectionError):
            self._stale()
        if isinstance(exc, ConnectionFaultError) and exc.fault_code == "auth_failed":
            self._force_disconnect("auth_failed", str(exc))

    async def send_command(self, command, params=None):
        async with self._lock:
            if not self.connected:
                raise CommandRefusedError("Infinity is offline.")
            self.set_state("last_error", "")
            try:
                p = self._params(command, params)
                if command.startswith(("get_", "refresh", "ping")):
                    return await self._query(command, p)
                return await self._change(command, p)
            except ConnectionError as exc:
                self._fault(exc)
                self.set_state("last_error", str(exc))
                raise CommandRefusedError(str(exc)) from exc
            except (CommandRefusedError, CommandParamError, CommandPartialError) as exc:
                self.set_state("last_error", str(exc))
                raise

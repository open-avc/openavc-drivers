"""Control an ADDERLink INFINITY installation through its primary AIM.

Python keeps a single IP-bound login across short HTTP connections, collects
paged XML inventories and turns them into two independently routable matrices.
Receiver records describe the last connection, including one already ended.
"""

import asyncio
import re
from contextlib import suppress
from functools import partial
from typing import ClassVar
from urllib.parse import urlencode
from xml.etree.ElementTree import ParseError

import aiohttp
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from openavc.core.connection_fault import CHILD_NOT_RESPONDING
from openavc.drivers.base import (
    BaseDriver,
    CommandParamError,
    CommandPartialError,
    CommandRefusedError,
    ConnectionFaultError,
)

_LOGIN = "AIM refused the login. Check the account, password and API access on the primary manager."
_MODE = {"Shared": "s", "Video-only": "v", "Exclusive": "e", "Private": "p"}
_BUTTONS = {
    "view": "view_button",
    "shared": "shared_button",
    "exclusive": "control_button",
    "private": "exclusive_button",
}
_STATUS = {
    "0": "Offline",
    "1": "Online",
    "2": "Rebooting",
    "4": "Updating firmware",
    "6": "Backup firmware",
    "10": "RDP",
}
_LISTS = {
    "receiver": ("get_devices", "device", "devices", "d_id"),
    "transmitter": ("get_devices", "device", "devices", "d_id"),
    "channel": ("get_channels", "channel", "channels", "c_id"),
    "preset": ("get_presets", "connection_preset", "presets", "cp_id"),
    "usb": ("get_all_c_usb", "c_usb", "c_usbs", "mac"),
    "server": ("get_servers", "server", "servers", "mac"),
}
_FULL = (*_LISTS, "disk")
_ROUTING = ("receiver", "preset", "channel")
_ID = re.compile(r"[1-9][0-9]{0,17}")
_MAC = re.compile(r"(?:[a-fA-F0-9]{2}:){5}[a-fA-F0-9]{2}")
_BAD = "AIM returned an incomplete or invalid reply. Refresh the system."
_TIMEOUT = aiohttp.ClientTimeout(total=8, connect=4)
_MAX = 8 * 1024 * 1024


class _Expired(CommandRefusedError):
    pass


class _Incomplete(CommandRefusedError):
    pass


def _require(valid):
    if not valid:
        raise _Incomplete(_BAD)


def _parsed(data):
    try:
        root = ElementTree.fromstring(data, forbid_dtd=True)
    except (DefusedXmlException, ParseError, ValueError, LookupError):
        raise _Incomplete(_BAD) from None
    _require(root.tag == "api_response")
    _require(len(root.findall("success")) == 1)
    if root.findtext("success") == "1" and root.find(".//error") is not None:
        raise _Incomplete("AIM also reported errors. Check the affected connections.")
    _require(root.findtext("success") in ("0", "1"))
    return root


def _check(root, method):
    if root.findtext("success") == "1":
        return root
    if method == "login":
        raise ConnectionFaultError(_LOGIN, code="auth_failed")
    if [e.findtext("code") for e in root.findall(".//error")] == ["10"]:
        raise _Expired("AIM rejected the session.")
    raise CommandRefusedError(_reason(root.findtext(".//error/code", "")))


def _reason(first):
    reasons = {
        "2": _LOGIN,
        "3": "The user may already be signed out.",
        "9": "Check the selected device ID.",
        "17": "Only a backup already acting as primary can be promoted.",
        "231": "A private connection is unavailable. Check other users and allowed modes.",
    }
    number = f" (error {first})" if re.fullmatch(r"[0-9]{1,6}", first) else ""
    return reasons.get(
        first, f"AIM refused the request{number}. Check permissions, endpoint status and existing connections."
    )


def _address(config):
    host = str(config["host"] or "").strip().strip("[]")
    if not host or re.search(r"[/@?#\\\s\[\]]", host):
        raise ConnectionFaultError("Enter only the AIM address, without a port or path.", code="invalid_config")
    scheme = "https" if config["ssl"] else "http"
    return host, f"{scheme}://{'[' + host + ']' if ':' in host else host}:{int(config['port'])}/api/"


def _login_fields(config):
    if config["anonymous"]:
        if config["username"] or config["password"]:
            raise ConnectionFaultError("Clear both sign-in fields for anonymous access.", code="invalid_config")
        return {}
    if not config["username"] or not config["password"]:
        raise ConnectionFaultError(
            "Enter the AIM username and password or select anonymous access.", code="auth_failed"
        )
    return {"username": config["username"], "password": config["password"]}


async def _body(response):
    if response.status in (401, 403):
        raise ConnectionFaultError(_LOGIN, code="auth_failed")
    if 300 <= response.status < 400:
        raise ConnectionFaultError("AIM redirected the request. Check HTTPS and port.", code="invalid_config")
    if response.status != 200:
        raise _Incomplete(f"AIM returned HTTP {response.status}. Check the primary manager and its API.")
    return await _bounded(response.content)


async def _bounded(content):
    data = bytearray()
    async for chunk in content.iter_chunked(65536):
        data.extend(chunk)
        if len(data) > _MAX:
            raise _Incomplete("The AIM response exceeded the page size limit.")
    return bytes(data)


class _Session:
    def __init__(self, driver):
        host, self.url = _address(driver.config)
        self.fields = _login_fields(driver.config)
        self.verify = driver.config["verify_ssl"]
        address = driver.local_address(host)
        self.bind = (address, 0) if address else None
        self.record = driver.record_traffic
        self.token = ""
        self.refused = False

    async def _fetch(self, query):
        # Each request closes its own connection. The query contains credentials,
        # so keep it out of URL logs, automatic redirects and captured traffic.
        connector = aiohttp.TCPConnector(force_close=True, local_addr=self.bind)
        async with (
            aiohttp.ClientSession(connector=connector, timeout=_TIMEOUT, trust_env=False) as client,
            client.get(
                self.url + "?" + urlencode(query),
                allow_redirects=False,
                ssl=self.verify,
                headers={"Connection": "close", "Cache-Control": "no-store"},
            ) as response,
        ):
            return await _body(response)

    async def _request(self, method, **fields):
        query = {"v": 14, "method": method, **fields}
        public = {k: v for k, v in query.items() if k not in ("username", "password", "token")}
        self.record("tx", "GET /api/?" + urlencode(public))
        try:
            data = await self._fetch(query)
        except ConnectionFaultError:
            raise
        except aiohttp.ClientConnectorCertificateError:
            raise ConnectionFaultError(
                "Check the AIM certificate and hostname.", code="invalid_config"
            ) from None
        except (aiohttp.ClientError, TimeoutError, OSError):
            raise ConnectionError("No complete reply from AIM. Check the address, HTTPS and port.") from None
        root = _parsed(data)
        self.record("rx", f"AIM {method} success={root.findtext('success')}" if method == "login" else data)
        return _check(root, method)

    async def login(self):
        self.token = ""
        root = await self._request("login", **self.fields)
        token = root.findtext("token", "").strip()
        if not token:
            raise _Incomplete("AIM did not return a session token. Check API access.")
        self.token = token

    async def call(self, method, **fields):
        if self.refused:
            raise ConnectionFaultError(_LOGIN, code="auth_failed")
        try:
            return await self._authorized(method, fields)
        except ConnectionFaultError as exc:
            if exc.fault_code == "auth_failed":
                self.refused = True
            raise

    async def _authorized(self, method, fields):
        if not self.token:
            await self.login()
        try:
            return await self._request(method, token=self.token, **fields)
        except _Expired:
            await self.login()
        try:
            return await self._request(method, token=self.token, **fields)
        except _Expired:
            raise ConnectionFaultError(
                "AIM rejected the new session. Check the source IP and account.", code="auth_failed"
            ) from None

    async def logout(self):
        if not self.token or self.refused:
            return
        token, self.token = self.token, ""
        with suppress(ConnectionError, CommandRefusedError, ConnectionFaultError, TimeoutError):
            await asyncio.wait_for(self._request("logout", token=token), 2)


def _number(value):
    _require(re.fullmatch(r"[0-9]{1,18}", value or ""))
    return int(value)


def _text(row, key):
    return row.findtext(key, "").strip()


def _key(row, key):
    value = _text(row, key)
    if key == "mac":
        _require(_MAC.fullmatch(value))
        return value.replace(":", "").lower()
    _require(_ID.fullmatch(value))
    return int(value)


_PAGE_DEFAULT = {"usb": "1"}


def _entries(kind, root, page):
    _, tag, noun, key = _LISTS[kind]
    _require(_number(root.findtext("page", _PAGE_DEFAULT.get(kind, "")).strip()) == page)
    rows = root.findall(f".//{tag}")
    entries = {_key(row, key): row for row in rows}
    _require(len(entries) == len(rows) == _number(_text(root, "count_" + noun)))
    total = root.findtext("total_" + noun, str(len(rows)) if kind == "usb" else "")
    count = _number(total.strip())
    _require(entries or count == 0)
    return entries, count


_ROLES = {"receiver": {"device_type": "rx"}, "transmitter": {"device_type": "tx"}}


def _page_fields(kind, page):
    if kind == "usb":
        _require(page == 1)
        return {}
    return {"page": page, "results_per_page": 250, **_ROLES.get(kind, {})}


async def _inventory(session, kind, **filters):
    items = {}
    expected = None
    for page in range(1, 1001):
        root = await session.call(_LISTS[kind][0], **_page_fields(kind, page), **filters)
        rows, total = _entries(kind, root, page)
        if expected not in (None, total) or rows.keys() & items.keys():
            raise _Incomplete("The AIM list changed while loading. Refresh the system.")
        items.update(rows)
        if len(items) == total:
            return items
        _require(len(items) < total)
        expected = total
    raise _Incomplete(_BAD)


def _fields(row, prefix, keys):
    return {key: _text(row, prefix + key) for key in keys.split()}


def _details(row, prefix="", suffix=""):
    return ", ".join(
        f"{node.tag.removeprefix(prefix).removesuffix(suffix)} {node.text.strip()}"
        for node in row
        if node.tag.startswith(prefix) and node.tag.endswith(suffix) and node.text
    )


_YES = {"0": "No", "1": "Yes"}
_ONLINE = {"0": "Offline", "1": "Online"}
_PRESENCE = {
    True: BaseDriver.child_fault(),
    False: BaseDriver.child_fault(CHILD_NOT_RESPONDING, "AIM reports this endpoint offline."),
}


def _route(row):
    if _text(row, "con_end_time"):
        return 0, "Ended"
    source = _text(row, "con_c_id")
    if source in ("", "0"):
        return 0, "Disconnected" if row.find("con_c_id") is not None else "Unknown"
    if row.find("con_end_time") is None or not _ID.fullmatch(source):
        return 0, "Unknown"
    return int(source), "Active"


def _access(row):
    if _text(row, "con_exclusive") == "1":
        return "Private"
    return {"1": "Video-only", "2": "Exclusive", "3": "Shared"}.get(_text(row, "con_control"), "Unknown")


def _receiver(row):
    source, status = _route(row)
    name = _text(row, "c_name")
    return {
        "source": source,
        "route_status": status,
        "active": bool(source),
        "channel": name if source else "",
        "mode": _access(row) if source else "",
        "last_channel": name,
        "started": _text(row, "con_start_time"),
        "ended": _text(row, "con_end_time"),
        "user": _text(row, "u_username"),
        "user_id": _text(row, "u_id"),
        "groups": _text(row, "count_receiver_groups"),
        "users": _text(row, "count_users"),
    }


def _endpoint(kind, key, row):
    role = "rx" if kind == "receiver" else "tx"
    _require(_text(row, "d_type") == role)
    status = _STATUS.get(_text(row, "d_status"), "Unknown")
    values = _fields(row, "d_", "name location description firmware version variant")
    values.update(
        number=key,
        status=status,
        **_PRESENCE[status in ("Online", "Backup firmware", "RDP")],
        serial=_text(row, "d_serial_number"),
        ip=_text(row, "d_ip_address"),
        ip2=_text(row, "d_ip_address2"),
        ip0=_text(row, "d_ip_address0"),
        mac=_text(row, "d_mac_address"),
        mac2=_text(row, "d_mac_address2"),
        link1=_ONLINE.get(_text(row, "d_online"), "Unknown"),
        link2=_ONLINE.get(_text(row, "d_online2"), "Unknown"),
        backup=_text(row, "d_backup_firmware"),
        configured=_YES.get(_text(row, "d_configured"), "Unknown"),
        firmware_status=_YES.get(_text(row, "d_valid_firmware"), "Unknown"),
        backup_status=_YES.get(_text(row, "d_valid_backup_firmware"), "Unknown"),
        added=_text(row, "d_date_added"),
        domain=_text(row, "d_domain_no"),
        presets=_text(row, "count_" + kind + "_presets"),
    )
    if role == "rx":
        values.update(_receiver(row))
    else:
        values.update(
            channels=_text(row, "count_transmitter_channels"), multicast=_details(row, suffix="_multicast_ip")
        )
    return values


def _buttons(row):
    return {name: _text(row, field) for name, field in _BUTTONS.items()}


def _modes(row):
    return ", ".join(k for k, v in _buttons(row).items() if v == "enabled")


def _video(row, n):
    video = _text(row, f"c_video{n}")
    head = _text(row, f"c_video{n}_head")
    return f"{video} (head {head})" if head and video else video


def _channel(key, row):
    result = _fields(row, "c_", "name description location audio audio1 audio2 usb usb1 serial sensitive")
    result.update(
        number=key,
        kind=_text(row, "c_channel_type"),
        transmitter=_text(row, "c_tx_id"),
        favourite=_text(row, "c_favourite").lower() in ("true", "1"),
        status=_ONLINE.get(_text(row, "channel_online"), "Unknown"),
        video1=_video(row, 1),
        video2=_video(row, 2),
        rdp=_text(row, "c_rdp_id"),
        hotkeys=_details(row, "c_hotkey_"),
        modes=_modes(row),
        **_buttons(row),
    )
    if result["status"] in ("Offline", "Online"):
        result.update(_PRESENCE[result["status"] == "Online"])
    return result


def _preset(key, row):
    active = _text(row, "cp_active")
    _require(active in ("full", "partial", "none"))
    return dict(
        number=key,
        name=_text(row, "cp_name"),
        description=_text(row, "cp_description"),
        active=active,
        pairs=_number(_text(row, "cp_pairs")),
        connected=_number(_text(row, "connected_rx_count") or "0"),
        problems=_number(_text(row, "problem_cp_pairs") or "0"),
        **_buttons(row),
    )


def _extenders(rows):
    groups = {"usb_tx": {}, "usb_rx": {}}
    for key, row in rows.items():
        kind = "usb_" + _text(row, "type")
        _require(kind in groups)
        _require(_text(row, "online") in ("0", "1"))
        values = _fields(row, "", "name ip mac")
        values.update(**_PRESENCE[_text(row, "online") == "1"], peer=_text(row, "connectedTo").lower())
        groups[kind][key] = values
    for values in groups["usb_rx"].values():
        values["source"] = values["peer"].replace(":", "")
    return groups


def _server(key, row):
    fields = _fields(row, "", "name role status ip mac ip2 mac2 eth1 location description")
    fields.update(_PRESENCE[fields["status"] != "failed"])
    return fields


def _groups(kind, rows):
    if kind == "usb":
        return _extenders(rows)
    factory = {
        "channel": _channel,
        "preset": _preset,
        "server": _server,
        "receiver": partial(_endpoint, "receiver"),
        "transmitter": partial(_endpoint, "transmitter"),
    }[kind]
    return {kind: {key: factory(key, row) for key, row in rows.items()}}


def _disk(root):
    data = {node.tag.lower(): node.text.strip() for node in root if node.text and node.text.strip()}
    main = _number(data.get("mainusedpercent"))
    backup = _number(data.get("backupusedpercent"))
    _require(max(main, backup) <= 100)
    details = ", ".join(f"{k} {v}" for k, v in data.items() if k.endswith("size"))
    return {"main_used": main, "backup_used": backup, "disk_details": details}


_UNKNOWN = {
    "receiver": (
        "receiver",
        {"source": 0, "channel": "", "active": False, "mode": "", "route_status": "Unknown"},
    ),
    "preset": ("preset", {"active": "unknown"}),
    "usb": ("usb_rx", {"source": "", "peer": ""}),
}


def _value(schema, raw):
    if schema["type"] == "boolean":
        try:
            return {"1": 1, "0": 0, "true": 1, "false": 0}[str(raw).lower()]
        except KeyError:
            raise CommandParamError("Choose yes or no.") from None
    value = str(raw).strip()
    if value not in schema.get("values", (value,)):
        raise CommandParamError("Choose an available " + schema["label"].lower() + ".")
    if not re.fullmatch(r"[^\x00-\x1f\x7f]+", value):
        raise CommandParamError("Enter a single line for " + schema["label"] + ".")
    return value


def _ids(text, pairs=False):
    items = [v.strip() for v in text.split(",")]
    fmt = re.compile(_ID.pattern + "-" + _ID.pattern) if pairs else _ID
    destinations = set()
    for item in items:
        parts = item.split("-")
        if not fmt.fullmatch(item):
            raise CommandParamError("Use positive IDs in the indicated format.")
        if parts[-1] in destinations:
            raise CommandParamError("List each destination only once.")
        destinations.add(parts[-1])
    return ",".join(items)


_OMIT = {"video1head": "Default", "video2head": "Default", "status": "Any"}


def _copy(p, **keys):
    return {field: p[k] for k, field in keys.items() if p.get(k) not in (None, _OMIT.get(k))}


_HEAD_SOURCE = {"video1head": "video1", "video2head": "video2"}


def _creation(method, p):
    fields = _copy(p, name="name", allowed="allowed", description="desc", location="loc", group="groupname")
    modes = p.get("allowed", "")
    if len(set(modes) & set("vsep")) != len(modes):
        raise CommandParamError("Use each of v, s, e and p at most once.")
    if method == "create_preset":
        return {**fields, "pairs": _ids(p["pairs"], True)}
    sources = _copy(p, video1="video1", video2="video2", audio="audio", usb="usb", serial="serial")
    if not sources:
        raise CommandParamError("Select at least one transmitter for the new channel.")
    heads = _copy(p, video1head="video1head", video2head="video2head")
    if set(map(_HEAD_SOURCE.get, heads)) - sources.keys():
        raise CommandParamError("Choose a video source for the selected head.")
    return {**fields, **sources, **heads}


_ROUTE_FIELDS = {
    "connect_channel": {"channel": "c_id", "receiver": "rx_id"},
    "connect_preset": {"preset": "id", "continue_on_error": "force"},
    "disconnect_preset": {"preset": "id", "continue_on_error": "force"},
    "disconnect_channel": {"receiver": "rx_id", "include_others": "force"},
    "disconnect_receivers": {"receivers": "rx_id", "include_others": "force"},
    "disconnect_all": {"include_others": "force"},
    "logout_device": {"receiver": "rx_id"},
}


def _connections(command, p):
    fields = _copy(p, **_ROUTE_FIELDS[command])
    if command.startswith("connect_"):
        fields["mode"] = _MODE[p.get("mode", "Shared")]
    if command == "disconnect_receivers":
        fields["rx_id"] = _ids(p["receivers"])
    if command in ("disconnect_all", "disconnect_receivers"):
        return "disconnect_channel", fields
    return command, fields


def _endpoint_command(command, p):
    if command.startswith("identify_"):
        return "identify_device", {"id": p["device"]}
    if command.startswith("update_"):
        fields = _copy(p, description="desc", location="loc")
        if not fields:
            raise CommandParamError("Enter a description or location.")
        return "update_device", dict(id=p["device"], **fields)
    if p["device"] == p["replacement"]:
        raise CommandParamError("Select a different unconfigured replacement.")
    return "replace_device", {"d_id": p["device"], "r_d_id": p["replacement"]}


def _usb_command(command, p):
    if command == "connect_c_usb":
        return command, {
            "rx": bytes.fromhex(p["receiver"]).hex(":"),
            "tx": bytes.fromhex(p["transmitter"]).hex(":"),
        }
    if command == "disconnect_c_usb":
        return command, {"mac": bytes.fromhex(p["receiver"]).hex(":")}
    if command.startswith("rename_"):
        return "update_c_usb", {"mac": bytes.fromhex(p["extender"]).hex(":"), "name": p["name"]}
    return "delete_c_usb", {"mac": bytes.fromhex(p["extender"]).hex(":")}


def _operation(command, p):
    if "usb" in command:
        return _usb_command(command, p)
    if command.startswith(("identify_", "update_", "replace_")):
        return _endpoint_command(command, p)
    if command.startswith("create_"):
        return command, _creation(command, p)
    if command.startswith("delete_"):
        return command, {"id": p[command.removeprefix("delete_")]}
    if command == "reboot_devices":
        return command, {"ids": _ids(p["ids"])}
    if command == "promote":
        return command, {}
    return _connections(command, p)


def _after(method):
    if method.endswith("c_usb"):
        return ("usb",)
    if method == "identify_device":
        return ()
    if method == "promote":
        return ("server",)
    if method.startswith(("connect_", "disconnect_", "logout_")):
        return _ROUTING
    return ("receiver", "transmitter", "channel", "preset")


def _search(command, p):
    if command == "search_devices":
        kind = p.get("kind", "Receiver").lower()
        fields = _copy(
            p,
            name="filter_d_name",
            description="filter_d_description",
            location="filter_d_location",
            sort="sort",
            direction="sort_dir",
            status="status",
        )
        if p.get("show_all") and kind == "receiver":
            fields["show_all"] = 1
        return kind, fields
    fields = _copy(
        p,
        receiver="device_id",
        name="filter_c_name",
        description="filter_c_description",
        location="filter_c_location",
    )
    if p.get("favourites"):
        fields["filter_favourites"] = 1
    return "channel", fields


def _match(kind, key, row):
    if kind == "channel":
        return f"{key} {_text(row, 'c_name')} ({_modes(row) or 'no enabled modes'})"
    return f"{key} {_text(row, 'd_name')} {_text(row, 'd_location')}".strip()


_PRESET_STATE = {"connect_preset": "full", "disconnect_preset": "none"}


def _confirmed(method, fields, read):
    if method == "connect_channel":
        values = read("receiver", fields["rx_id"])
        expected = (fields["c_id"], fields["mode"])
        return (values.get("source"), _MODE.get(values.get("mode"))) == expected
    if method == "disconnect_channel" and "rx_id" in fields:
        ids = str(fields["rx_id"]).split(",")
        return all(read("receiver", int(rx)).get("route_status") in ("Ended", "Disconnected") for rx in ids)
    if method in _PRESET_STATE:
        return read("preset", fields["id"]).get("active") == _PRESET_STATE[method]
    if method in ("connect_c_usb", "disconnect_c_usb"):
        key = fields.get("rx", fields.get("mac")).replace(":", "")
        return read("usb_rx", key).get("source") == fields.get("tx", "").replace(":", "")
    return True


_COUNTS = {
    "receiver": ("active_count", "active", True),
    "preset": ("partial_count", "active", "partial"),
    "server": ("failed_servers", "status", "failed"),
}


class AdderAimDriver(BaseDriver):
    DRIVER_INFO: ClassVar[dict] = {
        "id": "adder_aim",
        "name": "ADDERLink INFINITY Manager",
        "manufacturer": "Adder",
        "category": "switcher",
        "version": "1.0.1",
        "author": "OpenAVC",
        "min_platform_version": "0.37.1",
        "source_url": "https://support.adder.com/tiki/tiki-index.php?page=ALIF%3A+AIM+API",
        "description": "Route KVM channels to receivers, recall multi-station presets, pair C-USB extenders and monitor endpoints and "
        "servers through AIM.",
        "tags": ["kvm", "matrix", "infinity", "aim", "usb", "av-over-ip"],
        "transport": "http",
        "ports": [443, 80],
        "protocols": ["https", "http"],
        "verified": False,
        "simulated": True,
        "compatible_models": [
            {
                "manufacturer": "Adder",
                "models": ["ADDERLink INFINITY Manager", "AIM"],
                "confidence": "untested",
                "notes": "Use the primary manager with API version 14 (AIM 5.10 or later with v14 support). Add the manager "
                "once for its managed endpoints.",
            }
        ],
        "discovery": {
            "manufacturer_alias": ["Adder", "Adder Technology", "Adder Technology Ltd"],
            "tcp_probe": {
                "port": 80,
                "send_ascii": "GET /api/ HTTP/1.1\r\nHost: aim\r\nConnection: close\r\n\r\n",
                "expect_regex": "(?is)(?:<title>[^<]{0,100}\\bAIM API\\b[^<]{0,100}</title>|\\bAIM "
                "API\\b.{0,3500}\\bget_devices\\b|\\bget_devices\\b.{0,1600}\\bconnect_channel\\b.{0,1600}\\bconnect_preset\\b)",
                "extract_manufacturer": "Adder",
                "extract": {"model": "ADDERLink INFINITY Manager"},
                "timeout_ms": 2500,
            },
        },
        "help": {
            "overview": "Each AIM channel combines sources such as video, audio and USB. Route one channel to a receiver or use a "
            "preset for several stations. The KVM Matrix keeps the current access mode when switching. An idle receiver "
            "starts shared. Check connection modes for the receiver before taking exclusive or private control. The USB "
            "Matrix is for separate C-USB LAN extenders.",
            "setup": "1. Enter the primary AIM address and an AIM account with access to the required receivers, channels and presets. "
            "Use anonymous access only if configured on AIM.\n"
            "2. Match the web port and HTTPS setting. Prefer HTTPS since AIM sends login details in the request URL. Use HTTP "
            "only on a trusted isolated network.\n"
            "3. Test access, then refresh the system to load the pickers. Check receiver status and preset coverage before "
            "switching. Disconnect an existing C-USB pair before making a new one.",
            "connection": "Use API version 14. For an HTTPS-only site, add the address manually if discovery misses it. Check "
            "certificate trust and keep OpenAVC on a stable source IP. For a refused connection check account "
            "permissions, endpoint availability and the selected mode. After failover check server roles and point "
            "OpenAVC at the active manager.",
        },
        "default_config": {
            "host": "",
            "port": 443,
            "ssl": True,
            "verify_ssl": False,
            "username": "",
            "password": "",
            "anonymous": False,
            "poll_interval": 8,
        },
        "config_schema": {
            "host": {"type": "string", "required": True, "label": "Primary AIM address"},
            "port": {"type": "integer", "min": 1, "max": 65535, "default": 443, "label": "Port"},
            "ssl": {
                "type": "boolean",
                "default": True,
                "label": "Use HTTPS",
                "help": "For HTTP turn this off and use port 80 on an isolated control network.",
            },
            "verify_ssl": {
                "type": "boolean",
                "default": False,
                "label": "Verify TLS certificate",
                "help": "Enable when OpenAVC trusts the manager certificate. Off allows a self-signed certificate.",
            },
            "username": {"type": "string", "label": "AIM username"},
            "password": {"type": "string", "secret": True, "label": "AIM password"},
            "anonymous": {
                "type": "boolean",
                "default": False,
                "label": "Use anonymous API access",
                "help": "Leave the username and password blank. AIM must grant anonymous access.",
            },
            "poll_interval": {
                "type": "integer",
                "min": 0,
                "default": 8,
                "label": "Refresh interval (s)",
                "help": "Use 5 to 10 seconds for everyday monitoring. Set 0 for manual refresh and connection "
                "checks.",
            },
        },
        "state_variables": {
            "receiver_count": {"type": "integer", "label": "Receivers"},
            "transmitter_count": {"type": "integer", "label": "Transmitters"},
            "channel_count": {"type": "integer", "label": "Channels"},
            "preset_count": {"type": "integer", "label": "Presets"},
            "usb_count": {"type": "integer", "label": "C-USB extenders"},
            "server_count": {"type": "integer", "label": "Servers"},
            "active_count": {"type": "integer", "label": "Active KVM connections"},
            "partial_count": {"type": "integer", "label": "Partially connected presets"},
            "failed_servers": {"type": "integer", "label": "Failed servers"},
            "offline_count": {"type": "integer", "label": "Offline endpoints"},
            "main_used": {"type": "integer", "label": "Main disk used", "unit": "%", "min": 0, "max": 100},
            "backup_used": {"type": "integer", "label": "Backup disk used", "unit": "%", "min": 0, "max": 100},
            "disk_details": {"type": "string", "label": "Storage breakdown", "cloud_priority": "low"},
            "disk_current": {"type": "boolean", "label": "Storage readings current"},
            "feedback_error": {"type": "string", "label": "Unavailable readings"},
            "last_error": {"type": "string", "label": "Last command error"},
            "created_channel": {"type": "integer", "label": "Last channel ID created"},
            "created_preset": {"type": "integer", "label": "Last preset ID created"},
            "mode_check": {"type": "string", "label": "Last receiver availability check"},
            "search_results": {"type": "string", "label": "Search matches", "cloud_priority": "low"},
            "match_count": {"type": "integer", "label": "Search result count"},
            "receiver_current": {"type": "boolean", "label": "Receiver list current"},
            "transmitter_current": {"type": "boolean", "label": "Transmitter list current"},
            "channel_current": {"type": "boolean", "label": "Channel list current"},
            "preset_current": {"type": "boolean", "label": "Preset list current"},
            "usb_current": {"type": "boolean", "label": "C-USB list current"},
            "server_current": {"type": "boolean", "label": "Server list current"},
        },
        "child_entity_types": {
            "receiver": {
                "label": "Receiver",
                "label_plural": "Receivers",
                "id_format": {"type": "integer", "min": 1},
                "label_field": "name",
                "summary_fields": ["status", "channel", "mode"],
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "number": {"type": "integer", "label": "Device ID"},
                    "status": {"type": "string", "label": "Status", "cloud_priority": "high"},
                    "serial": {"type": "string", "label": "Serial number"},
                    "ip": {"type": "string", "label": "IP address"},
                    "ip2": {"type": "string", "label": "Second IP"},
                    "ip0": {"type": "string", "label": "Third IP"},
                    "mac": {"type": "string", "label": "MAC address"},
                    "mac2": {"type": "string", "label": "Second MAC"},
                    "location": {"type": "string", "label": "Location"},
                    "description": {"type": "string", "label": "Description"},
                    "firmware": {"type": "string", "label": "Firmware"},
                    "backup": {"type": "string", "label": "Backup firmware"},
                    "configured": {"type": "string", "label": "Configuration"},
                    "firmware_status": {"type": "string", "label": "Firmware validity"},
                    "backup_status": {"type": "string", "label": "Backup validity"},
                    "link1": {"type": "string", "label": "Interface 1"},
                    "link2": {"type": "string", "label": "Interface 2"},
                    "version": {"type": "string", "label": "Hardware version"},
                    "variant": {"type": "string", "label": "Hardware variant"},
                    "added": {"type": "string", "label": "Date added"},
                    "domain": {"type": "string", "label": "VDI domain"},
                    "presets": {"type": "string", "label": "Preset count"},
                    "source": {
                        "type": "integer",
                        "label": "Active channel ID",
                        "cloud_priority": "high",
                        "control": True,
                    },
                    "channel": {"type": "string", "label": "Active channel"},
                    "mode": {"type": "string", "label": "Connection mode", "cloud_priority": "high"},
                    "active": {"type": "boolean", "label": "Connected to channel", "cloud_priority": "high"},
                    "route_status": {"type": "string", "label": "Channel status"},
                    "last_channel": {"type": "string", "label": "Last channel"},
                    "started": {"type": "string", "label": "Last connection start"},
                    "ended": {"type": "string", "label": "Last connection end"},
                    "user": {"type": "string", "label": "Last user"},
                    "user_id": {"type": "string", "label": "Last user ID"},
                    "groups": {"type": "string", "label": "Receiver groups"},
                    "users": {"type": "string", "label": "Permitted users"},
                },
            },
            "transmitter": {
                "label": "Transmitter",
                "label_plural": "Transmitters",
                "id_format": {"type": "integer", "min": 1},
                "label_field": "name",
                "summary_fields": ["status", "ip", "location"],
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "number": {"type": "integer", "label": "Device ID"},
                    "status": {"type": "string", "label": "Status", "cloud_priority": "high"},
                    "serial": {"type": "string", "label": "Serial number"},
                    "ip": {"type": "string", "label": "IP address"},
                    "ip2": {"type": "string", "label": "Second IP"},
                    "ip0": {"type": "string", "label": "Third IP"},
                    "mac": {"type": "string", "label": "MAC address"},
                    "mac2": {"type": "string", "label": "Second MAC"},
                    "location": {"type": "string", "label": "Location"},
                    "description": {"type": "string", "label": "Description"},
                    "firmware": {"type": "string", "label": "Firmware"},
                    "backup": {"type": "string", "label": "Backup firmware"},
                    "configured": {"type": "string", "label": "Configuration"},
                    "firmware_status": {"type": "string", "label": "Firmware validity"},
                    "backup_status": {"type": "string", "label": "Backup validity"},
                    "link1": {"type": "string", "label": "Interface 1"},
                    "link2": {"type": "string", "label": "Interface 2"},
                    "version": {"type": "string", "label": "Hardware version"},
                    "variant": {"type": "string", "label": "Hardware variant"},
                    "added": {"type": "string", "label": "Date added"},
                    "domain": {"type": "string", "label": "VDI domain"},
                    "presets": {"type": "string", "label": "Preset count"},
                    "channels": {"type": "string", "label": "Channel count"},
                    "multicast": {"type": "string", "label": "Multicast addresses"},
                },
            },
            "channel": {
                "label": "Channel",
                "label_plural": "Channels",
                "id_format": {"type": "integer", "min": 1},
                "label_field": "name",
                "summary_fields": ["status", "location", "modes"],
                "state_variables": {
                    "name": {"type": "string", "label": "Channel"},
                    "number": {"type": "integer", "label": "Channel ID"},
                    "location": {"type": "string", "label": "Location"},
                    "description": {"type": "string", "label": "Description"},
                    "kind": {"type": "string", "label": "Channel type"},
                    "status": {"type": "string", "label": "Availability", "cloud_priority": "high"},
                    "favourite": {"type": "boolean", "label": "Favourite"},
                    "modes": {"type": "string", "label": "Modes enabled without a receiver check"},
                    "transmitter": {"type": "string", "label": "Transmitter ID"},
                    "video1": {"type": "string", "label": "First video"},
                    "video2": {"type": "string", "label": "Second video"},
                    "audio": {"type": "string", "label": "Audio"},
                    "audio1": {"type": "string", "label": "Audio 1"},
                    "audio2": {"type": "string", "label": "Audio 2"},
                    "usb": {"type": "string", "label": "USB"},
                    "usb1": {"type": "string", "label": "USB 1"},
                    "serial": {"type": "string", "label": "Serial"},
                    "rdp": {"type": "string", "label": "RDP server"},
                    "sensitive": {"type": "string", "label": "Sensitive"},
                    "hotkeys": {"type": "string", "label": "Hotkeys"},
                    "view": {"type": "string", "label": "Video only"},
                    "shared": {"type": "string", "label": "Shared access"},
                    "exclusive": {"type": "string", "label": "Exclusive control"},
                    "private": {"type": "string", "label": "Private access", "secret": False},
                },
            },
            "preset": {
                "label": "Preset",
                "label_plural": "Presets",
                "id_format": {"type": "integer", "min": 1},
                "label_field": "name",
                "summary_fields": ["active", "connected", "problems"],
                "state_variables": {
                    "name": {"type": "string", "label": "Preset"},
                    "number": {"type": "integer", "label": "Preset ID"},
                    "description": {"type": "string", "label": "Description"},
                    "active": {"type": "string", "label": "Connection coverage", "cloud_priority": "high"},
                    "pairs": {"type": "integer", "label": "Station pairs"},
                    "problems": {"type": "integer", "label": "Problem pairs"},
                    "connected": {"type": "integer", "label": "Connected receivers"},
                    "view": {"type": "string", "label": "Video only"},
                    "shared": {"type": "string", "label": "Shared access"},
                    "exclusive": {"type": "string", "label": "Exclusive control"},
                    "private": {"type": "string", "label": "Private access", "secret": False},
                },
            },
            "usb_rx": {
                "label": "C-USB receiver",
                "label_plural": "C-USB receivers",
                "id_format": {"type": "string", "max_length": 48},
                "label_field": "name",
                "summary_fields": ["mac", "peer"],
                "state_variables": {
                    "name": {"type": "string", "label": "Extender"},
                    "mac": {"type": "string", "label": "MAC address"},
                    "ip": {"type": "string", "label": "IP address"},
                    "peer": {"type": "string", "label": "Connected MAC"},
                    "source": {
                        "type": "string",
                        "label": "Paired transmitter",
                        "cloud_priority": "high",
                        "control": True,
                    },
                },
            },
            "usb_tx": {
                "label": "C-USB transmitter",
                "label_plural": "C-USB transmitters",
                "id_format": {"type": "string", "max_length": 48},
                "label_field": "name",
                "summary_fields": ["mac", "peer"],
                "state_variables": {
                    "name": {"type": "string", "label": "Extender"},
                    "mac": {"type": "string", "label": "MAC address"},
                    "ip": {"type": "string", "label": "IP address"},
                    "peer": {"type": "string", "label": "Connected MAC"},
                },
            },
            "server": {
                "label": "Server",
                "label_plural": "Servers",
                "id_format": {"type": "string", "max_length": 48},
                "label_field": "name",
                "summary_fields": ["role", "status", "ip"],
                "state_variables": {
                    "name": {"type": "string", "label": "Server"},
                    "role": {"type": "string", "label": "Role"},
                    "status": {"type": "string", "label": "Status", "cloud_priority": "high"},
                    "ip": {"type": "string", "label": "IP address"},
                    "mac": {"type": "string", "label": "MAC address"},
                    "ip2": {"type": "string", "label": "Second IP"},
                    "mac2": {"type": "string", "label": "Second MAC"},
                    "eth1": {"type": "string", "label": "Interface mode"},
                    "location": {"type": "string", "label": "Location"},
                    "description": {"type": "string", "label": "Description"},
                },
            },
        },
        "routing": {
            "planes": [
                {
                    "label": "KVM",
                    "source_child_type": "channel",
                    "destination_child_type": "receiver",
                    "command": "connect_channel",
                    "source_param": "channel",
                    "destination_param": "receiver",
                    "route_property": "source",
                },
                {
                    "label": "C-USB",
                    "source_child_type": "usb_tx",
                    "destination_child_type": "usb_rx",
                    "command": "connect_c_usb",
                    "source_param": "transmitter",
                    "destination_param": "receiver",
                    "route_property": "source",
                },
            ]
        },
        "quick_actions": ["connect_channel", "connect_preset", "disconnect_channel", "refresh"],
        "actions": [
            {
                "id": "test_connection",
                "kind": "setup",
                "label": "Test AIM access",
                "confirm": "OpenAVC will reconnect and count the accessible receivers, channels and presets. No routes will change.",
                "icon": "plug-zap",
                "availability": "always",
            }
        ],
        "commands": {
            "refresh": {
                "label": "Refresh system",
                "help": "Read routes, devices, presets, USB links and manager health.",
                "query_for": "receiver_current",
            },
            "connect_channel": {
                "label": "Connect channel",
                "help": "Route the selected channel to a receiver. Current keeps the active mode and starts shared "
                "if idle. Choose video only to view without taking control.",
                "params": {
                    "channel": {
                        "type": "child_id",
                        "label": "Channel",
                        "child_type": "channel",
                        "required": True,
                    },
                    "receiver": {
                        "type": "child_id",
                        "label": "Receiver",
                        "child_type": "receiver",
                        "required": True,
                    },
                    "mode": {
                        "type": "enum",
                        "label": "Mode",
                        "values": ["Current", "Shared", "Video-only", "Exclusive", "Private"],
                        "required": False,
                    },
                },
            },
            "disconnect_channel": {
                "label": "Disconnect receiver",
                "help": "End the selected receiver’s connection. Including other users can interrupt their work.",
                "params": {
                    "receiver": {
                        "type": "child_id",
                        "label": "Receiver",
                        "child_type": "receiver",
                        "required": True,
                    },
                    "include_others": {
                        "type": "boolean",
                        "label": "Include other users and offline receivers",
                        "required": False,
                    },
                },
            },
            "check_modes": {
                "label": "Check connection modes",
                "help": "Check which modes AIM offers for this receiver and channel right now.",
                "params": {
                    "channel": {
                        "type": "child_id",
                        "label": "Channel",
                        "child_type": "channel",
                        "required": True,
                    },
                    "receiver": {
                        "type": "child_id",
                        "label": "Receiver",
                        "child_type": "receiver",
                        "required": True,
                    },
                },
                "query_for": "mode_check",
            },
            "connect_preset": {
                "label": "Connect preset",
                "help": "Connect the preset’s station pairs. Check coverage for any pairs left disconnected.",
                "params": {
                    "preset": {"type": "child_id", "label": "Preset", "child_type": "preset", "required": True},
                    "mode": {
                        "type": "enum",
                        "label": "Mode (default shared)",
                        "values": ["Shared", "Video-only", "Exclusive", "Private"],
                        "required": False,
                    },
                    "continue_on_error": {
                        "type": "boolean",
                        "label": "Continue past problem pairs",
                        "required": False,
                    },
                },
            },
            "disconnect_preset": {
                "label": "Disconnect preset",
                "help": "End connections for this preset’s station pairs.",
                "params": {
                    "preset": {"type": "child_id", "label": "Preset", "child_type": "preset", "required": True},
                    "continue_on_error": {
                        "type": "boolean",
                        "label": "Continue past problem pairs",
                        "required": False,
                    },
                },
            },
            "connect_c_usb": {
                "label": "Connect C-USB",
                "help": "Pair two free extenders. Disconnect an existing link first.",
                "params": {
                    "transmitter": {
                        "type": "child_id",
                        "label": "C-USB transmitter",
                        "child_type": "usb_tx",
                        "required": True,
                    },
                    "receiver": {
                        "type": "child_id",
                        "label": "C-USB receiver",
                        "child_type": "usb_rx",
                        "required": True,
                    },
                },
            },
            "disconnect_c_usb": {
                "label": "Disconnect C-USB",
                "help": "Release this C-USB receiver and its paired transmitter.",
                "params": {
                    "receiver": {
                        "type": "child_id",
                        "label": "C-USB receiver",
                        "child_type": "usb_rx",
                        "required": True,
                    }
                },
            },
            "get_receiver": {
                "label": "Refresh receivers",
                "help": "Read current receivers from AIM.",
                "query_for": "receiver_current",
            },
            "get_transmitter": {
                "label": "Refresh transmitters",
                "help": "Read current transmitters from AIM.",
                "query_for": "transmitter_current",
            },
            "get_channel": {
                "label": "Refresh channels",
                "help": "Read current channels from AIM.",
                "query_for": "channel_current",
            },
            "get_preset": {
                "label": "Refresh presets",
                "help": "Read current presets from AIM.",
                "query_for": "preset_current",
            },
            "get_server": {
                "label": "Refresh servers",
                "help": "Read current servers from AIM.",
                "query_for": "server_current",
            },
            "get_usb": {
                "label": "Refresh C-USB extenders",
                "help": "Read current C-USB extenders from AIM.",
                "query_for": "usb_current",
            },
            "get_disk": {
                "label": "Refresh disk usage",
                "help": "Read current disk usage from AIM.",
                "query_for": "disk_current",
            },
            "search_channels": {
                "label": "Find channels",
                "help": "Find accessible channels and modes, optionally checked for one receiver.",
                "params": {
                    "receiver": {
                        "type": "child_id",
                        "label": "Receiver",
                        "child_type": "receiver",
                        "required": False,
                    },
                    "name": {"type": "string", "label": "Name", "required": False},
                    "description": {"type": "string", "label": "Description", "required": False},
                    "location": {"type": "string", "label": "Location", "required": False},
                    "favourites": {"type": "boolean", "label": "Favourites only", "required": False},
                },
                "query_for": "search_results",
            },
            "search_devices": {
                "label": "Find endpoints",
                "help": "Search receivers or transmitters. Include all to look beyond this account’s receiver list "
                "without adding them to the routing pickers.",
                "params": {
                    "kind": {
                        "type": "enum",
                        "label": "Type (default receiver)",
                        "values": ["Receiver", "Transmitter"],
                        "required": False,
                    },
                    "name": {"type": "string", "label": "Name", "required": False},
                    "description": {"type": "string", "label": "Description", "required": False},
                    "location": {"type": "string", "label": "Location", "required": False},
                    "status": {
                        "type": "enum",
                        "label": "Filter by status",
                        "values": [
                            "Any",
                            "offline",
                            "rebooting",
                            "upgrading_firmware",
                            "outdated_aim_ip",
                            "outdated_firmware",
                            "invalid_backup_firmware",
                            "backup_mode",
                            "unconfigured",
                        ],
                        "required": False,
                    },
                    "sort": {
                        "type": "enum",
                        "label": "Sort by",
                        "values": ["name", "description", "location"],
                        "required": False,
                    },
                    "direction": {
                        "type": "enum",
                        "label": "Order",
                        "values": ["asc", "desc"],
                        "required": False,
                    },
                    "show_all": {"type": "boolean", "label": "Include all receivers", "required": False},
                },
                "query_for": "search_results",
            },
            "disconnect_receivers": {
                "label": "Disconnect several receivers",
                "help": "End connections at the listed receivers only.",
                "params": {
                    "receivers": {
                        "type": "string",
                        "label": "Receiver IDs",
                        "required": True,
                        "help": "Separate receiver IDs with commas.",
                    },
                    "include_others": {
                        "type": "boolean",
                        "label": "Include other users and offline receivers",
                        "required": False,
                    },
                },
                "confirm": "Disconnect the listed receivers?",
            },
            "disconnect_all": {
                "label": "Disconnect all channels",
                "help": "End all of this account’s online connections. Include other users to disconnect everyone.",
                "params": {
                    "include_others": {
                        "type": "boolean",
                        "label": "Include other users and offline receivers",
                        "required": False,
                    }
                },
                "confirm": "End all channel connections in scope? Including other users affects the entire AIM "
                "network.",
            },
            "logout_device": {
                "label": "Sign out receiver",
                "help": "Sign the station user out of AIM.",
                "params": {
                    "receiver": {
                        "type": "child_id",
                        "label": "Receiver",
                        "child_type": "receiver",
                        "required": True,
                    }
                },
                "confirm": "Sign the user out of this receiver?",
            },
            "create_preset": {
                "label": "Create preset",
                "help": "Save channel and receiver pairs on AIM. Requires administrator access.",
                "params": {
                    "name": {"type": "string", "label": "Name", "required": True},
                    "pairs": {
                        "type": "string",
                        "label": "Channel-receiver pairs",
                        "required": True,
                        "help": "Enter IDs in pairs, for example 1-1,1-2,2-3.",
                    },
                    "allowed": {
                        "type": "string",
                        "label": "Allowed modes",
                        "required": False,
                        "help": "Leave blank to inherit. Combine v for video only, s for shared, e for "
                        "exclusive and p for private.",
                    },
                },
                "confirm": "Save this preset on AIM?",
            },
            "delete_preset": {
                "label": "Delete preset",
                "help": "Permanently remove a preset from AIM.",
                "params": {
                    "preset": {"type": "child_id", "label": "Preset", "child_type": "preset", "required": True}
                },
                "confirm": "Permanently delete the selected preset?",
            },
            "create_channel": {
                "label": "Create channel",
                "help": "Choose at least one transmitter. Use different sources to combine video, audio, USB or "
                "serial in one channel.",
                "params": {
                    "name": {"type": "string", "label": "Name", "required": True},
                    "video1": {
                        "type": "child_id",
                        "label": "First video",
                        "child_type": "transmitter",
                        "required": False,
                    },
                    "video1head": {
                        "type": "enum",
                        "label": "First video head",
                        "values": ["Default", "1", "2"],
                        "required": False,
                    },
                    "video2": {
                        "type": "child_id",
                        "label": "Second video",
                        "child_type": "transmitter",
                        "required": False,
                    },
                    "video2head": {
                        "type": "enum",
                        "label": "Second video head",
                        "values": ["Default", "1", "2"],
                        "required": False,
                    },
                    "audio": {
                        "type": "child_id",
                        "label": "Audio",
                        "child_type": "transmitter",
                        "required": False,
                    },
                    "usb": {"type": "child_id", "label": "USB", "child_type": "transmitter", "required": False},
                    "serial": {
                        "type": "child_id",
                        "label": "Serial",
                        "child_type": "transmitter",
                        "required": False,
                    },
                    "description": {"type": "string", "label": "Description", "required": False},
                    "location": {"type": "string", "label": "Location", "required": False},
                    "group": {"type": "string", "label": "Channel group", "required": False},
                    "allowed": {
                        "type": "string",
                        "label": "Allowed modes",
                        "required": False,
                        "help": "Leave blank to inherit. Combine v for video only, s for shared, e "
                        "for exclusive and p for private.",
                    },
                },
                "confirm": "Create this channel on AIM?",
            },
            "delete_channel": {
                "label": "Delete channel",
                "help": "Permanently remove a channel from AIM.",
                "params": {
                    "channel": {
                        "type": "child_id",
                        "label": "Channel",
                        "child_type": "channel",
                        "required": True,
                    }
                },
                "confirm": "Permanently delete this channel? This can affect presets.",
            },
            "identify_receiver": {
                "label": "Identify receiver",
                "help": "Ask the selected receiver to identify itself.",
                "params": {
                    "device": {
                        "type": "child_id",
                        "label": "Receiver",
                        "child_type": "receiver",
                        "required": True,
                    }
                },
            },
            "update_receiver": {
                "label": "Edit receiver",
                "help": "Change the description or location. Blank keeps the current value. A single underscore "
                "clears it.",
                "params": {
                    "device": {
                        "type": "child_id",
                        "label": "Receiver",
                        "child_type": "receiver",
                        "required": True,
                    },
                    "description": {"type": "string", "label": "Description", "required": False},
                    "location": {"type": "string", "label": "Location", "required": False},
                },
                "confirm": "Update the selected endpoint on AIM?",
            },
            "replace_receiver": {
                "label": "Replace receiver",
                "help": "Transfer this endpoint’s configuration to an unconfigured replacement.",
                "params": {
                    "device": {
                        "type": "child_id",
                        "label": "Receiver",
                        "child_type": "receiver",
                        "required": True,
                    },
                    "replacement": {
                        "type": "child_id",
                        "label": "Unconfigured replacement",
                        "child_type": "receiver",
                        "required": True,
                    },
                },
                "confirm": "Replace this endpoint in the AIM configuration?",
            },
            "rename_usb_receiver": {
                "label": "Rename C-USB receiver",
                "help": "Change the extender name in AIM.",
                "params": {
                    "extender": {
                        "type": "child_id",
                        "label": "C-USB receiver",
                        "child_type": "usb_rx",
                        "required": True,
                    },
                    "name": {"type": "string", "label": "Name", "required": True},
                },
                "confirm": "Rename this C-USB extender?",
            },
            "delete_usb_receiver": {
                "label": "Delete C-USB receiver",
                "help": "Remove this extender from AIM.",
                "params": {
                    "extender": {
                        "type": "child_id",
                        "label": "C-USB receiver",
                        "child_type": "usb_rx",
                        "required": True,
                    }
                },
                "confirm": "Delete this extender from the manager?",
            },
            "identify_transmitter": {
                "label": "Identify transmitter",
                "help": "Ask the selected transmitter to identify itself.",
                "params": {
                    "device": {
                        "type": "child_id",
                        "label": "Transmitter",
                        "child_type": "transmitter",
                        "required": True,
                    }
                },
            },
            "update_transmitter": {
                "label": "Edit transmitter",
                "help": "Change the description or location. Blank keeps the current value. A single underscore "
                "clears it.",
                "params": {
                    "device": {
                        "type": "child_id",
                        "label": "Transmitter",
                        "child_type": "transmitter",
                        "required": True,
                    },
                    "description": {"type": "string", "label": "Description", "required": False},
                    "location": {"type": "string", "label": "Location", "required": False},
                },
                "confirm": "Update the selected endpoint on AIM?",
            },
            "replace_transmitter": {
                "label": "Replace transmitter",
                "help": "Transfer this endpoint’s configuration to an unconfigured replacement.",
                "params": {
                    "device": {
                        "type": "child_id",
                        "label": "Transmitter",
                        "child_type": "transmitter",
                        "required": True,
                    },
                    "replacement": {
                        "type": "child_id",
                        "label": "Unconfigured replacement",
                        "child_type": "transmitter",
                        "required": True,
                    },
                },
                "confirm": "Replace this endpoint in the AIM configuration?",
            },
            "rename_usb_transmitter": {
                "label": "Rename C-USB transmitter",
                "help": "Change the extender name in AIM.",
                "params": {
                    "extender": {
                        "type": "child_id",
                        "label": "C-USB transmitter",
                        "child_type": "usb_tx",
                        "required": True,
                    },
                    "name": {"type": "string", "label": "Name", "required": True},
                },
                "confirm": "Rename this C-USB extender?",
            },
            "delete_usb_transmitter": {
                "label": "Delete C-USB transmitter",
                "help": "Remove this extender from AIM.",
                "params": {
                    "extender": {
                        "type": "child_id",
                        "label": "C-USB transmitter",
                        "child_type": "usb_tx",
                        "required": True,
                    }
                },
                "confirm": "Delete this extender from the manager?",
            },
            "reboot_devices": {
                "label": "Reboot endpoints",
                "help": "Restart only the specified transmitters or receivers.",
                "params": {
                    "ids": {
                        "type": "string",
                        "label": "Device IDs",
                        "required": True,
                        "help": "Enter one or more device IDs separated by commas.",
                    }
                },
                "confirm": "Reboot these endpoints and interrupt their connections?",
            },
            "promote": {
                "label": "Promote active backup",
                "help": "Make a backup already acting as primary the permanent primary.",
                "confirm": "Change the primary manager for the entire AIM system?",
            },
        },
    }

    def __init__(self, device_id, config, state, events):
        super().__init__(device_id, {**self.DRIVER_INFO["default_config"], **config}, state, events)
        self._lock = asyncio.Lock()
        self._session = None
        self._errors = {}
        self._tick = 0
        self._offline = {}

    async def _create_transport(self, transport_type):
        self._session = _Session(self)

    def _link_alive(self):
        return self._session is not None

    async def _post_connect(self):
        try:
            await self._session.login()
        except CommandRefusedError as exc:
            raise ConnectionFaultError(str(exc), code="invalid_config") from exc

    async def _initial_sync(self):
        self._errors.clear()
        self._tick = 0
        self.set_states({"last_error": "", "mode_check": "", "search_results": "", "match_count": 0})
        await self.poll()

    async def _liveness_probe(self):
        if not self._lock.locked():
            async with self._lock:
                await self._session.call("get_devices", device_type="rx", page=1, results_per_page=1)

    async def _close_session(self):
        async with self._lock:
            session, self._session = self._session, None
            self._invalidate(_FULL)
            if session:
                await session.logout()

    async def run_setup_action(self, action_id, params, progress):
        if action_id != "test_connection":
            raise ValueError("Choose Test AIM access.")
        await progress("Checking AIM access…", 15)
        async with self._lock:
            session = self._session or _Session(self)
            try:
                report = await self._access_report(session)
            finally:
                if session is not self._session:
                    await session.logout()
        await progress("Finished reading AIM lists.", 100)
        return {"success": True, "message": report}

    async def _access_report(self, session):
        results = []
        for kind in ("receiver", "channel", "preset"):
            try:
                root = await session.call(_LISTS[kind][0], page=1, results_per_page=1)
                _, total = _entries(kind, root, 1)
                results.append(f"{kind.capitalize()}s {total}")
            except CommandRefusedError as exc:
                results.append(f"{kind}s unavailable ({exc})")
        return "AIM answered. " + " · ".join(results) + "."

    def _publish(self, groups):
        updates = []
        for kind, members in groups.items():
            for key, values in members.items():
                self.register_child(kind, key, initial_state=values)
                updates.append((kind, key, values))
            for old in set(self.list_children(kind)) - members.keys():
                self.deregister_child(kind, old)
        if updates:
            self.set_children_state_batch(updates)

    def _invalidate(self, kinds):
        self.set_states({kind + "_current": False for kind in kinds})
        updates = []
        for kind in kinds:
            values = _UNKNOWN.get(kind)
            if values:
                updates.extend((values[0], key, values[1]) for key in self.list_children(values[0]))
        if updates:
            self.set_children_state_batch(updates)

    async def _read(self, kind):
        if kind == "disk":
            return _disk(await self._session.call("disk_usage"))
        rows = await _inventory(self._session, kind)
        groups = _groups(kind, rows)
        self._publish(groups)
        summary = {}
        if kind in _COUNTS:
            name, key, value = _COUNTS[kind]
            summary[name] = sum(item[key] == value for item in groups[kind].values())
        if kind in ("receiver", "transmitter"):
            self._offline[kind] = sum(item["status"] == "Offline" for item in groups[kind].values())
            summary["offline_count"] = sum(self._offline.values())
        return {kind + "_count": len(rows), **summary}

    async def _section(self, kind):
        try:
            states = await self._read(kind)
        except CommandRefusedError as exc:
            self._invalidate([kind])
            self._errors[kind] = str(exc)
            return False
        self._errors.pop(kind, None)
        self.set_states({kind + "_current": True, **states})
        return True

    async def _refresh(self, kinds):
        failed = []
        try:
            for kind in kinds:
                if not await self._section(kind):
                    failed.append(kind)
        except (ConnectionError, asyncio.CancelledError):
            self._invalidate(_FULL)
            raise
        finally:
            self.set_state(
                "feedback_error", " ".join(f"{k.capitalize()} — {v}" for k, v in self._errors.items())
            )
        return failed

    async def poll(self):
        async with self._lock:
            kinds = _FULL if self._tick % 6 == 0 else _FULL[:5]
            self._tick += 1
            await self._refresh(kinds)

    async def refresh_children(self):
        async with self._lock:
            await self._read_command(_FULL)
            return {k: len(self.list_children(k)) for k in self.DRIVER_INFO["child_entity_types"]}

    async def _read_command(self, kinds):
        failed = await self._refresh(kinds)
        if failed:
            raise CommandRefusedError(self._errors[failed[0]])
        return True

    def _target(self, kind, value):
        if kind not in ("usb_rx", "usb_tx") and _ID.fullmatch(value):
            value = int(value)
        if value not in self.list_children(kind):
            raise CommandParamError(
                "Choose an available "
                + self.DRIVER_INFO["child_entity_types"][kind]["label"].lower()
                + ". Refresh the list if it changed."
            )
        return value

    def _params(self, command, raw):
        spec = self.DRIVER_INFO["commands"].get(command)
        if spec is None:
            raise CommandParamError("Choose a listed AIM command.")
        params = {}
        for key, field in spec.get("params", {}).items():
            if raw.get(key) in ("", None):
                if field.get("required"):
                    raise CommandParamError("Choose " + field["label"].lower() + ".")
                continue
            value = _value(field, raw[key])
            if field["type"] == "child_id":
                value = self._target(field["child_type"], value)
            params[key] = value
        return params

    async def _find(self, command, p):
        kind, fields = _search(command, p)
        if command == "check_modes":
            self.set_state("mode_check", "")
        else:
            self.set_states({"match_count": 0, "search_results": ""})
        rows = await _inventory(self._session, kind, **fields)
        if command == "check_modes":
            return self._show_modes(p, rows)
        matches = [_match(kind, k, v) for k, v in rows.items()]
        self.set_states({"match_count": len(matches), "search_results": "\n".join(matches)})
        return True

    def _show_modes(self, p, rows):
        row = rows.get(p["channel"])
        if row is None:
            raise CommandRefusedError("AIM did not list this channel for the selected receiver.")
        modes = ", ".join(f"{k} {v or 'unknown'}" for k, v in _buttons(row).items())
        self.set_state("mode_check", f"Receiver {p['receiver']} · {_text(row, 'c_name')} · {modes}")
        return True

    async def _write(self, method, fields, kinds):
        try:
            return await self._session.call(method, **fields)
        except ConnectionFaultError:
            raise
        except (ConnectionError, _Incomplete) as exc:
            self._invalidate(kinds)
            raise CommandPartialError(
                f"{exc} The change may have taken effect. Check before repeating it."
            ) from exc
        except CommandRefusedError:
            await self._refresh(kinds)
            raise

    async def _after_write(self, method, root, kinds, fields):
        try:
            if method.startswith("create_"):
                self.set_state("created_" + method.removeprefix("create_"), _key(root, "id"))
            failed = await self._refresh(kinds)
        except (CommandRefusedError, ConnectionError) as exc:
            self._invalidate(kinds)
            self._drop_if_refused(exc)
            raise CommandPartialError(f"AIM accepted the change. Refresh to confirm it. {exc}") from exc
        if failed or not _confirmed(method, fields, self.get_child_state):
            raise CommandPartialError(
                "AIM accepted the request but did not confirm the complete change. Check the affected connections."
            )
        return True

    async def _connection_mode(self, p):
        if p.get("mode", "Current") != "Current":
            return p["mode"]
        # Matrix and Audit supply channel and receiver only. Read again so
        # a switch and its restore preserve access even between polls.
        await self._read_command(["receiver"])
        station = self.get_child_state("receiver", p["receiver"])
        if station.get("route_status") in ("Disconnected", "Ended"):
            return "Shared"
        if station.get("mode") not in _MODE:
            raise CommandRefusedError(
                "AIM did not report the current mode. Choose a connection mode explicitly."
            )
        return station["mode"]

    async def _execute(self, command, p):
        if command == "refresh":
            return await self._read_command(_FULL)
        if command.startswith("get_"):
            return await self._read_command([command[4:]])
        if command in ("check_modes", "search_devices", "search_channels"):
            return await self._find(command, p)
        if command == "connect_channel":
            p["mode"] = await self._connection_mode(p)
        method, fields = _operation(command, p)
        kinds = _after(method)
        root = await self._write(method, fields, kinds)
        return await self._after_write(method, root, kinds, fields)

    def _drop_if_refused(self, exc):
        if isinstance(exc, ConnectionFaultError) and exc.fault_code == "auth_failed":
            self._force_disconnect("auth_failed", str(exc))

    async def send_command(self, command, params=None):
        async with self._lock:
            if not self.connected:
                raise CommandRefusedError("AIM is offline.")
            try:
                result = await self._execute(command, self._params(command, params or {}))
            except ConnectionError as exc:
                self._drop_if_refused(exc)
                self.set_state("last_error", str(exc))
                raise CommandRefusedError(str(exc)) from exc
            except (CommandParamError, CommandRefusedError, CommandPartialError) as exc:
                self.set_state("last_error", str(exc))
                raise
            self.set_state("last_error", "")
            return result

"""SpinetiX iBX and HMP signage players using direct RPC.

Python joins videoConnectors and display by connector ID and reconciles arbitrary
named Web Storage keys after each read. The requests all go to the player's
authenticated /rpc endpoint. Poll and read back writes on this connection.
Notifications go to a separately configured RPC concentrator.
"""

import asyncio
import hashlib
import re
from typing import ClassVar
from urllib.parse import urlsplit

from httpx import RequestError
from openavc.drivers.base import BaseDriver, CommandParamError, ConnectionFaultError
from openavc.transport.http_client import HTTPClientTransport

try:
    from openavc.drivers.base import CommandRefusedError
except ImportError:  # Older releases still deliver the refusal as a command failure.
    CommandRefusedError = RuntimeError


_MODELS = {m.lower(): m for m in ("iBX440", "iBX410", "iBX410W", "HMP400", "HMP400W")}
_HMP = ("HMP400", "HMP400W")
_WIRELESS = ("iBX410W", "HMP400W")
_WIFI_COMMANDS = ("wifi_get_info", "wifi_scan", "wifi_disconnect", "wifi_connect")
_NO_WIFI = {"wifi_state": "unknown", "wifi_ssid": "", "wifi_signal": None,
            "wifi_scanning": None, "wifi_available": "", "wifi_known": ""}


class RPCRefusal(CommandRefusedError):
    """The player answered the request but declined it."""


def _child_id(name):
    # Preserve common IDs. Hash everything else, including names in the reserved
    # hash namespace: punctuation, Unicode and arbitrarily long names remain distinct.
    if re.fullmatch(r"[A-Za-z0-9_-]{1,100}", name) and not name.startswith("key_"):
        return name
    return "key_" + hashlib.sha256(name.encode("utf-8")).hexdigest()


def _model(info):
    name = str(info.get("model", "")).strip().lower() if isinstance(info, dict) else ""
    if name not in _MODELS:
        raise ConnectionFaultError(
            "Check the address. Expected an iBX440, iBX410, iBX410W, HMP400 or HMP400W.",
            code="invalid_config",
        )
    return _MODELS[name]


def _firmware(info):
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", str(_object(info.get("firmware")).get("version")))
    return tuple(map(int, match.groups())) if match else ()


_INFO_FLAGS = {
    (2, 2, 1): ("display", "storage", "temperature", "errors", "reason"),
    (4, 1, 1): ("network",),
    (4, 4, 0): ("status",),
    (4, 5, 0): ("videoConnectors", "audioConnectors"),
    (4, 7, 6): ("license",),
}


def _flags(model, version):
    flags = {}
    for minimum, names in _INFO_FLAGS.items():
        if not version or version >= minimum:
            flags.update(dict.fromkeys(names, True))
    if model in _HMP and version >= (4, 8, 0):
        flags["power"] = True
    return flags


def _checked_info(info, model, flags):
    if _model(info) != model:
        raise ConnectionError("The player model changed. Reconnect to identify the new player.")
    if "videoConnectors" in flags and not info.get("videoConnectors"):
        raise ConnectionError("The player omitted the video connectors. Refresh player status.")
    return info


def _by_id(rows):
    result = {}
    for row in _records(rows):
        key = row.get("id")
        if not isinstance(key, str) or not key:
            raise ConnectionError("The player omitted a connector ID.")
        if key in result:
            raise ConnectionError("The player returned an invalid or repeated connector ID.")
        result[key] = row
    return result


def _object(value):
    return value if isinstance(value, dict) else {}


def _records(rows):
    if rows is None:
        return []
    if not isinstance(rows, list) or not all(isinstance(item, dict) for item in rows):
        raise ConnectionError("The player returned an incomplete list.")
    return rows


def _systems_license(info):
    features = _object(info.get("license")).get("features")
    if features == []:
        return False
    for entry in _records(features):
        if entry.get("name") == "_SYSTEMS":
            return entry.get("valid") is True
    # Some feature lists contain only individual capabilities. The list
    # request establishes access without making a change to the project.
    return None


def _canvas_region(mode):
    region = _object(mode.get("region"))
    if {"x1", "y1", "x2", "y2"} <= region.keys():
        return f"{region['x1']},{region['y1']} to {region['x2']},{region['y2']}"
    return None


def _output_values(port, display):
    mode = _object(display.get("mode"))
    hdr = _object(mode.get("hdr"))
    return {
        "connector_id": port["id"], "connection": port.get("status") or "unknown",
        "connector_type": port.get("type"), "display_type": display.get("type"),
        "power_management": _bit(display.get("pm_supported")),
        "cec_capable": _bit(display.get("cec_capable")),
        "enabled": port.get("enabled"), "display_power": display.get("power") or "unknown",
        "power_save": display.get("power_save") or "unknown", "width": mode.get("width"),
        "height": mode.get("height"), "refresh_hz": mode.get("refresh"),
        "color_space": mode.get("colorspace"), "hdr_transfer": hdr.get("transfer"),
        "canvas_region": _canvas_region(mode), "hdr_gamut": hdr.get("gamut"), "bits_per_color": hdr.get("bpc"),
    }


def _http_status(response, method):
    if response.status_code in (401, 403) and method == "get_info":
        raise ConnectionFaultError("The player refused the monitoring login.", code="auth_failed")
    if response.status_code in (401, 403):
        raise RPCRefusal("This account does not have permission for " + method + ".")
    if not response.ok:
        raise ConnectionError(f"The player returned HTTP {response.status_code} for {method}.")


def _rpc_result(reply, request_id, method):
    if not isinstance(reply, dict):
        raise ConnectionError("The RPC reply was not a JSON object.")
    if reply.get("id") != request_id or "result" not in reply:
        raise ConnectionError("The player returned an incomplete or mismatched RPC reply.")
    if reply.get("error") is not None:
        raise RPCRefusal(f"The player refused {method}: {reply['error']}")
    return reply["result"]


async def _request(transport, method, params, request_id):
    try:
        response = await transport.request("POST", "/rpc", json_body={
            "method": method, "params": params, "id": request_id})
    except RequestError as exc:
        raise ConnectionError("No reply from the player. Check its network connection.") from exc
    _http_status(response, method)
    return _rpc_result(response.json_data, request_id, method)


def _bit(value):
    return bool(value) if value in (0, 1) else None


def _jack(model, port):
    label = port.get("name") or port["id"]
    kind = port.get("type")
    if model in _HMP and kind in ("DP", "DisplayPort", "DisplayPort Alt Mode"):
        return "DP-1", "USB-C DisplayPort"
    if kind not in ("HDMI-A", "HDMI"):
        return None
    if model != "iBX440":
        return "HDMI-1", "HDMI"
    jack = re.fullmatch(r"HDMI ([1-4])", label)
    return ("HDMI-" + jack[1] if jack else _child_id(port["id"])), label


def _output_roster(info):
    model = _model(info)
    displays = _by_id(info.get("display"))
    if "videoConnectors" not in info:
        # Earlier firmware reports only attached displays, without cable status.
        return _join_outputs(model, displays, displays)
    outputs = _join_outputs(model, _by_id(info["videoConnectors"]), displays)
    if not outputs:
        raise ConnectionError("The player did not report a supported video output.")
    return outputs


def _join_outputs(model, ports, displays):
    outputs = {}
    for key, port in ports.items():
        jack = _jack(model, port)
        if not jack:
            continue
        local_id, label = jack
        if local_id in outputs:
            raise ConnectionError("The player reported the same output twice.")
        values = _output_values(port, displays.get(key, {}))
        outputs[local_id] = (label, {"name": label, **values})
    return outputs


def _content_storage(info):
    content = next((x for x in _records(info.get("storage")) if x.get("type") == "content"), {})
    try:
        free = float(content["free"])
    except (KeyError, TypeError, ValueError):
        free = None
    return {"content_free": free, "storage_unit": content.get("unit")}


def _names(rows, key="name"):
    return ", ".join(x[key] for x in _records(rows) if isinstance(x.get(key), str))


def _default_audio(rows):
    return ", ".join(x.get("name") or x.get("desc") or x.get("id", "")
                     for x in _records(rows) if x.get("default"))


def _player_status(info):
    network = _object(info.get("network"))
    status = _object(info.get("status"))
    power = _object(info.get("power")) if _model(info) in _HMP else {}
    return {
        "power_source": power.get("source"), "power_watts": power.get("watts"),
        "firmware_status": _object(info.get("firmware")).get("status"),
        "hostname": network.get("hostname"),
        "ipv4": _names(network.get("ipv4"), "addr"),
        "arya_status": status.get("aryaStatus"), "configuration_status": status.get("config"),
        "audio_output": _default_audio(info.get("audioConnectors")),
    }


def _station(result):
    if not isinstance(result, dict):
        raise RPCRefusal("The player did not report Wi-Fi status.")
    station = result.get("stationState")
    # The description uses an object and the example shows an array.
    if isinstance(station, list):
        station = next(iter(station), {})
    if not isinstance(station, dict):
        raise RPCRefusal("The player did not report Wi-Fi client status.")
    return station


def _connected_network(station, networks):
    if station.get("state") != "connected":
        return "", None
    ssid = _object(station.get("connectedNetwork")).get("name")
    active = next((x for x in networks if x.get("connected") and x.get("name") == ssid), {})
    return ssid or "", active.get("signal")


def _wifi_status(result):
    station = _station(result)
    networks = _records(result.get("networks"))
    ssid, signal = _connected_network(station, networks)
    return {
        "wifi_state": station.get("state") or "unknown", "wifi_scanning": station.get("scanning"),
        "wifi_ssid": ssid, "wifi_signal": signal,
        "wifi_available": _names(networks), "wifi_known": _names(result.get("knownNetworks")),
    }


def _variable_reading(row):
    if not isinstance(row, dict):
        raise TypeError("Invalid Web Storage value reply.")
    if row.get("success") is not True:
        return None
    if not isinstance(row.get("name"), str) or not isinstance(row.get("value"), str):
        raise TypeError("The player returned an incomplete Web Storage value.")
    return {"name": row["name"], "value": row["value"], "timestamp": str(row.get("timestamp", ""))}


def _variable_batch(rows, names):
    if not isinstance(rows, list):
        raise TypeError("Invalid Web Storage value reply.")
    batch = {}
    for row in rows:
        reading = _variable_reading(row)
        if reading is not None and reading["name"] in names:
            name = reading["name"]
            batch[_child_id(name)] = (name, reading)
    return batch


def _write_accepted(result, name):
    if not isinstance(result, list):
        return False
    return any(row.get("success") is True for row in result
               if isinstance(row, dict) and row.get("name") == name)


class SpinetixIBX440Driver(BaseDriver):
    DRIVER_INFO: ClassVar[dict] = {
        "id": "spinetix_ibx440", "name": "SpinetiX iBX440, iBX410 and HMP400 Series", "manufacturer": "SpinetiX",
        "category": "streaming", "version": "1.1.0", "author": "OpenAVC",
        "description": "Monitor signage players, HDMI and USB-C DisplayPort outputs, power and Wi-Fi where available. Request a content update and control named project variables on SYSTEMS players.",
        "transport": "http", "ports": [443, 80], "protocols": ["http", "json-rpc"],
        "source_url": "https://support.spinetix.com/w/images/3/3a/SpinetiX_Tech_RPC_API.pdf",
        "min_platform_version": "0.36.0", "verified": False, "simulated": True, "tags": ["digital-signage", "video-wall", "hdmi", "dsos"],
        "compatible_models": [
            {"manufacturer": "SpinetiX", "models": ["iBX440"], "confidence": "untested",
             "notes": "Four HDMI outputs with HDR and canvas reporting where available."},
            {"manufacturer": "SpinetiX", "models": ["iBX410", "iBX410W"], "confidence": "untested",
             "notes": "One HDMI output. The iBX410W also supports Wi-Fi status and scanning."},
            {"manufacturer": "SpinetiX", "models": ["HMP400", "HMP400W"], "confidence": "untested",
             "notes": "HDMI or USB-C DisplayPort, one active at a time. Power source and consumption require DSOS 4.8 or later. Wi-Fi is available on the HMP400W."},
        ],
        "discovery": {
            "mdns": [
                {"service": "_spx-hmp._tcp.local.", "txt": {"model": "iBX440"}},
                {"service": "_spx-hmp._tcp.local.", "txt": {"model": "iBX410"}},
                {"service": "_spx-hmp._tcp.local.", "txt": {"model": "iBX410W"}},
                {"service": "_spx-hmp._tcp.local.", "txt": {"model": "HMP400"}},
                {"service": "_spx-hmp._tcp.local.", "txt": {"model": "HMP400W"}},
            ],
            "hostname": ["^spx-(dsos|hmp)-001d502[23][0-9a-f]{4}([.]local[.]?)?$"],
            "manufacturer_alias": ["SpinetiX", "SpinetiX SA"],
        },
        "default_config": {"host": "", "port": 443, "ssl": True, "verify_ssl": False,
                           "username": "admin", "password": "", "auth_type": "basic", "poll_interval": 10},
        "config_schema": {
            "host": {"type": "string", "label": "Player Address", "required": True},
            "port": {"type": "integer", "label": "Port", "default": 443, "min": 1, "max": 65535},
            "ssl": {"type": "boolean", "label": "Use HTTPS", "default": True},
            "verify_ssl": {"type": "boolean", "label": "Verify TLS Certificate", "default": False,
                           "help": "Off for the self-signed certificate the player ships with. On if you installed a certificate this system trusts."},
            "username": {"type": "string", "label": "Username", "default": "admin"},
            "password": {"type": "string", "label": "Password", "secret": True},
            "poll_interval": {"type": "integer", "label": "Feedback Interval (s)", "default": 10, "min": 1},
        },
        "help": {
            "overview": "OpenAVC detects the model. Monitor one HDMI output on an iBX410 or iBX410W, four on an iBX440, or HDMI and USB-C DisplayPort on an HMP400 or HMP400W. Only one HMP output can be active at a time. On a SYSTEMS player, bind a project variable to a control or trigger.",
            "setup": "Enter the local player address and credentials from Control Center. A monitoring account can read player and output status. For that feedback plus variable control, use an account with the monitoring and content rights or an admin account. Content downloads and restart require admin rights.",
            "connection": "Uses the player’s HTTPS service, with the self-signed certificate the player ships with. For a player commissioned for plain HTTP, select port 80 and turn off Use HTTPS. Display Power can be unknown even with a connected cable. Gone means the display is missing or did not reply. A blank video mode means the player supplied no active mode. Shared Variable Access shows whether the player reported a valid SYSTEMS license and allowed the list to be read.",
        },
        "state_variables": {
            "model": {"type": "string", "label": "Model"},
            "device_name": {"type": "string", "label": "Player Name"},
            "serial_number": {"type": "string", "label": "Serial Number"},
            "firmware_version": {"type": "string", "label": "Firmware Version"},
            "firmware_status": {"type": "string", "label": "Firmware Status"},
            "configuration_status": {"type": "string", "label": "Configuration Status"},
            "arya_status": {"type": "string", "label": "ARYA Status"},
            "hostname": {"type": "string", "label": "Hostname"},
            "ipv4": {"type": "string", "label": "IPv4 Addresses"},
            "audio_output": {"type": "string", "label": "Default Audio Output"},
            "power_source": {"type": "string", "label": "HMP Power Source", "help": "Connected power inputs on an HMP400 or HMP400W running DSOS 4.8 or later."},
            "power_watts": {"type": "number", "label": "HMP Power Consumption", "unit": "W"},
            "wifi_state": {"type": "string", "label": "Wi-Fi Connection"},
            "wifi_ssid": {"type": "string", "label": "Connected Wi-Fi Network"},
            "wifi_signal": {"type": "number", "label": "Wi-Fi Signal"},
            "wifi_scanning": {"type": "boolean", "label": "Scanning for Wi-Fi"},
            "wifi_known": {"type": "string", "label": "Saved Wi-Fi Networks"},
            "wifi_available": {"type": "string", "label": "Visible Wi-Fi Networks"},
            "wifi_error": {"type": "string", "label": "Wi-Fi Status Error"},
            "operating_mode": {"type": "string", "label": "Operating Mode", "cloud_priority": "high"},
            "temperature": {"type": "number", "label": "Internal Temperature", "unit": "°C"},
            "temperature_alarm": {"type": "string", "label": "Temperature Alarm", "cloud_priority": "high"},
            "content_error": {"type": "string", "label": "Latest Content Error"},
            "last_boot_reason": {"type": "string", "label": "Last Restart Reason"},
            "content_free": {"type": "number", "label": "Content Storage Free"},
            "storage_unit": {"type": "string", "label": "Storage Unit"},
            "variable_access": {"type": "string", "label": "Shared Variable Access"},
            "last_error": {"type": "string", "label": "Last Error"},
        },
        "child_entity_types": {
            "output": {"label": "Video Output", "label_plural": "Video Outputs", "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["connection", "display_power", "width", "height"],
                "state_variables": {
                    "name": {"type": "string", "label": "Output Name"},
                    "connector_id": {"type": "string", "label": "Connector ID"},
                    "connector_type": {"type": "string", "label": "Connector Type"},
                    "display_type": {"type": "string", "label": "Display Connection"},
                    "power_management": {"type": "boolean", "label": "Display Power Management Reported"},
                    "cec_capable": {"type": "boolean", "label": "CEC Adapter Present"},
                    "connection": {"type": "string", "label": "Cable Connection", "cloud_priority": "high"},
                    "enabled": {"type": "boolean", "label": "Output Enabled"},
                    "display_power": {"type": "string", "label": "Display Power", "cloud_priority": "high"},
                    "power_save": {"type": "string", "label": "Power Saving"},
                    "width": {"type": "integer", "label": "Active Width", "unit": "px"},
                    "height": {"type": "integer", "label": "Active Height", "unit": "px"},
                    "refresh_hz": {"type": "number", "label": "Refresh Rate", "unit": "Hz"},
                    "color_space": {"type": "string", "label": "Color Space"},
                    "hdr_transfer": {"type": "string", "label": "HDR Transfer Function"},
                    "hdr_gamut": {"type": "string", "label": "HDR Color Gamut"},
                    "bits_per_color": {"type": "integer", "label": "Bits per Color Component"},
                    "canvas_region": {"type": "string", "label": "Canvas Region", "help": "Top-left and bottom-right pixel coordinates assigned to this output."},
                }},
            "variable": {"label": "Shared Variable", "label_plural": "Shared Variables",
                "id_format": {"type": "string"}, "label_field": "name", "summary_fields": ["value"],
                "state_variables": {
                    "name": {"type": "string", "label": "Project Variable Name"},
                    "value": {"type": "string", "label": "Value", "control": True},
                    "timestamp": {"type": "string", "label": "Last Change (Unix Milliseconds)"},
                }},
        },
        "actions": [{"id": "test_connection", "kind": "setup", "label": "Test Player Connection",
                     "icon": "plug-zap", "availability": "always"}],
        "commands": {
            "refresh": {"label": "Refresh Player Status", "params": {}, "query_for": "operating_mode",
                        "help": "Read the player, video outputs, display power, active video modes and available project variables."},
            "wifi_get_info": {"label": "Read Wi-Fi Status", "query_for": "wifi_state",
                "help": "Read the connection, signal and saved and visible networks on an iBX410W or HMP400W."},
            "wifi_scan": {"label": "Scan for Wi-Fi Networks",
                "help": "Start a scan on the player. Check Visible Wi-Fi Networks when Scanning for Wi-Fi turns off."},
            "wifi_connect": {"label": "Connect to Saved Wi-Fi Network", "params": {
                "ssid": {"type": "string", "label": "Network Name (SSID)", "required": True}},
                "help": "Use a network already configured on the HMP400W. Requires an admin account.",
                "confirm": "Change the HMP400W Wi-Fi connection? You may need to reconnect at a new address."},
            "wifi_disconnect": {"label": "Disconnect Wi-Fi",
                "help": "Disconnect the player from Wi-Fi. Requires an admin account. Use a wired connection to keep control.",
                "confirm": "Disconnect Wi-Fi? OpenAVC may lose contact with this player."},
            "set_variable": {"label": "Set Shared Variable",
                "params": {"variable": {"type": "child_id", "child_type": "variable", "required": True, "label": "Project Variable"},
                           "value": {"type": "string", "default": "", "label": "New Value", "help": "Leave blank to clear the text."}},
                "sets": {"value": "{value}"}, "help": "Change the selected project variable and read its value back. The signage project determines what changes on screen."},
            "publish_project": {"label": "Pull Signage Project", "params": {
                "url": {"type": "string", "required": True, "label": "Project Listing URL"}},
                "help": "Queue a content download from a published HTTP or HTTPS project listing. Requires Pull Mode. The returned handle confirms queuing.",
                "confirm": "Queue this project for publication on the player?"},
            "restart": {"label": "Restart Player", "params": {}, "restarts_device_for": 120,
                        "help": "Schedule a clean player restart. Signage playback is interrupted during the restart.",
                        "confirm": "Restart this signage player?"},
        },
        "quick_actions": ["refresh", "set_variable"],
    }

    def __init__(self, device_id, config, state, events):
        super().__init__(device_id, {**self.DRIVER_INFO["default_config"], **config}, state, events)
        self._lock = asyncio.Lock()
        self._request_id = 0
        self._names = {}
        self._model = None
        self._version = ()
        self._systems = None
        self._offer_commands()

    def _has_wifi(self):
        return self._model in _WIRELESS and self._version >= (4, 6, 0)

    def _offer_commands(self):
        base = type(self).DRIVER_INFO
        commands = dict(base["commands"])
        if not self._names:
            del commands["set_variable"]
        if not self._has_wifi():
            for command in _WIFI_COMMANDS:
                del commands[command]
        elif self._model != "HMP400W":
            del commands["wifi_connect"]
        self.DRIVER_INFO = {**base, "commands": commands,
                            "quick_actions": [name for name in base["quick_actions"] if name in commands]}

    async def _rpc(self, method, params):
        self._request_id += 1
        return await _request(self.transport, method, params, self._request_id)

    def _setup_client(self, host):
        scheme = "https" if self.config["ssl"] else "http"
        local = getattr(self, "local_address", None)
        return HTTPClientTransport(
            base_url=f"{scheme}://{host}:{self.config['port']}",
            auth_type="basic", credentials={k: self.config[k] for k in ("username", "password")},
            verify_ssl=self.config["verify_ssl"], local_address=local(host) if local else None,
        )

    async def _test_player(self, host):
        client = self._setup_client(host)
        try:
            await client.open()
            identity = await _request(client, "get_info", [], 1)
            model = _model(identity)
            flags = _flags(model, _firmware(identity))
            info = await _request(client, "get_info", [flags], 2)
            return _checked_info(info, model, flags)
        finally:
            await client.close()

    async def run_setup_action(self, action_id, params, progress):
        if action_id != "test_connection":
            raise ValueError("Choose Test Player Connection.")
        host = str(self.config.get("host") or "").strip()
        if not host:
            return {"success": False, "message": "Enter the player address."}
        await progress("Checking the player login and video outputs…", 20)
        try:
            info = await self._test_player(host)
            outputs = _output_roster(info)
        except (ConnectionFaultError, RPCRefusal, ConnectionError) as exc:
            return {"success": False, "message": str(exc)}
        names = ", ".join(name for name, _ in outputs.values()) or "No video outputs reported"
        await progress("Read the player status.", 100)
        return {"success": True, "message": f"{_model(info)}. {names}."}

    async def _info(self):
        flags = _flags(self._model, self._version)
        info = await self._rpc("get_info", [flags])
        return _checked_info(info, self._model, flags)

    async def _post_connect(self):
        try:
            async with self._lock:
                identity = await self._rpc("get_info", [])
                self._model = _model(identity)
                self._version = _firmware(identity)
                await self._refresh_locked()
        except RPCRefusal as exc:
            raise ConnectionFaultError(str(exc), code="auth_failed") from exc

    async def _close_session(self):
        self._model = None
        self._version = ()
        self._clear_readings()

    def _clear_readings(self):
        self._clear_variables("unknown")
        self.set_states({
            **_NO_WIFI, "wifi_error": "", "power_source": None, "power_watts": None,
            "temperature": None, "temperature_alarm": None, "content_free": None, "storage_unit": None,
            "operating_mode": None, "firmware_status": None, "configuration_status": None,
            "arya_status": None, "audio_output": "", "ipv4": "", "content_error": "",
        })
        self._clear_output_readings()

    def _clear_output_readings(self):
        for local_id in self.list_children("output"):
            self.set_child_state_batch("output", local_id, {
                "display_type": None, "power_management": None, "cec_capable": None,
                "connection": "unknown", "enabled": None, "display_power": "unknown",
                "power_save": "unknown", "width": None, "height": None, "refresh_hz": None,
                "color_space": None, "hdr_transfer": None, "canvas_region": None,
                "hdr_gamut": None, "bits_per_color": None,
            })

    async def _liveness_probe(self):
        if self._lock.locked():
            return
        try:
            async with self._lock:
                await self._rpc("get_info", [])
        except RPCRefusal:
            pass  # A refusal is still an answer.

    def _reconcile(self, kind, entries):
        for child_id, (name, values) in entries.items():
            self.register_child(kind, child_id, initial_state={"label": name, **values})
            self.set_child_state_batch(kind, child_id, values)
        for stale in set(self.list_children(kind)) - entries.keys():
            self.deregister_child(kind, stale)

    def _apply_info(self, info):
        self._reconcile("output", _output_roster(info))
        self._systems = _systems_license(info)
        temperature = _object(info.get("temperature"))
        errors = _records(info.get("errors"))
        self.set_states({
            "model": self._model, "device_name": info.get("name"), "serial_number": info.get("serial"),
            **_player_status(info),
            "firmware_version": _object(info.get("firmware")).get("version"), "operating_mode": info.get("mode"),
            "last_boot_reason": info.get("reason"), "temperature": temperature.get("C"),
            "temperature_alarm": temperature.get("alarm"), **_content_storage(info),
            "content_error": errors[-1].get("desc") if errors else "",
        })

    def _clear_variables(self, status):
        self._reconcile("variable", {})
        self._names.clear()
        self._offer_commands()
        self.set_state("variable_access", status)

    async def _read_variables(self):
        if self._systems is False:
            self._clear_variables("not licensed")
            return
        # On older firmware the license flag may not exist. A successful
        # SYSTEMS-only listing is proof of access, even when the project is empty.
        names = await self._variable_names()
        entries = {}
        for start in range(0, len(names), 64):
            keys = names[start:start + 64]
            rows = await self._rpc("webstorage_get", [keys])
            entries.update(_variable_batch(rows, keys))
        self._reconcile("variable", entries)
        self._names = {key: entry[0] for key, entry in entries.items()}
        self._offer_commands()
        self.set_state("variable_access", "available")

    async def _variable_names(self):
        names = await self._rpc("webstorage_list", [])
        if not isinstance(names, list):
            raise TypeError("Invalid Web Storage variable list.")
        if not all(isinstance(name, str) for name in names):
            raise ValueError("A Web Storage key was not a string.")
        return names

    async def _refresh_locked(self):
        try:
            self._apply_info(await self._info())
        except (ConnectionError, RPCRefusal, ConnectionFaultError) as exc:
            self._clear_readings()
            self.set_state("last_error", str(exc))
            raise
        if self._has_wifi():
            await self._read_wifi(optional=True)
        await self._refresh_variables()

    async def _refresh_variables(self):
        try:
            await self._read_variables()
        except (RPCRefusal, TypeError, ValueError, ConnectionError) as exc:
            self._clear_variables("unavailable")
            self.set_state("last_error", str(exc))
        else:
            self.set_state("last_error", "")

    async def refresh_children(self):
        async with self._lock:
            await self._refresh_locked()
            return {"outputs": len(self.list_children("output")), "variables": len(self._names)}

    async def poll(self):
        await self.refresh_children()

    async def send_command(self, command, params=None):
        if not self.connected:
            raise RPCRefusal("The signage player is offline.")
        params = params or {}
        if command == "refresh":
            return await self.refresh_children()
        if command in _WIFI_COMMANDS:
            async with self._lock:
                return await self._wifi_command(command, params)
        operations = {"set_variable": self._write_variable, "restart": self._restart,
                      "publish_project": self._publish_project}
        operation = operations.get(command)
        if operation is None:
            raise ValueError(f"Unknown command: {command}")
        async with self._lock:
            return await operation(params)

    async def _read_wifi(self, optional=False):
        try:
            values = _wifi_status(await self._rpc("wifi_get_info", []))
        except (RPCRefusal, ConnectionError) as exc:
            self.set_states({**_NO_WIFI, "wifi_error": str(exc)})
            if not optional:
                raise
            return
        self.set_states({**values, "wifi_error": ""})

    async def _wifi_command(self, command, params):
        if command not in self.DRIVER_INFO["commands"]:
            raise RPCRefusal("This Wi-Fi command is unavailable on this player.")
        if command == "wifi_get_info":
            return await self._read_wifi()
        if command == "wifi_connect":
            await self._join_wifi(params.get("ssid"))
        else:
            result = _object(await self._rpc(command, []))
            if result.get("success") is not True:
                raise RPCRefusal("The player did not accept the Wi-Fi command.")
        await self._read_wifi()

    async def _join_wifi(self, ssid):
        if not isinstance(ssid, str) or not ssid.strip():
            raise CommandParamError("Enter the saved network name.")
        result = _object(await self._rpc("wifi_connect", [ssid]))
        if result.get("state") != "connected" or result.get("name") != ssid:
            raise RPCRefusal("The player did not confirm the selected Wi-Fi network.")

    async def _restart(self, params):
        result = await self._rpc("restart", [])
        if not isinstance(result, dict) or result.get("success") is not True:
            raise RPCRefusal("The player did not accept the restart.")

    async def _publish_project(self, params):
        url = params.get("url", "")
        target = urlsplit(url)
        if target.scheme not in {"http", "https"} or not target.hostname:
            raise CommandParamError("Enter an HTTP or HTTPS project listing URL.")
        handle = await self._rpc("add_pull_action", [{"type": "publish", "uri": url}])
        if not isinstance(handle, str) or not handle:
            raise RPCRefusal("The player did not return a content download handle.")
        return handle

    async def _write_variable(self, params):
        await self._refresh_locked()
        key, name, value = self._variable_target(params)
        expected = self.get_child_state("variable", key)["value"]
        # Do not recreate a key that has just been deleted or overwrite a
        # concurrent update from another controller.
        result = await self._rpc("webstorage_cmpxchg", [[{"name": name, "expect": expected, "value": value}]])
        await self._refresh_locked()
        if not _write_accepted(result, name):
            raise RPCRefusal("The variable changed or the player refused the write. Check its current value.")
        if self.get_child_state("variable", key).get("value") != value:
            raise RPCRefusal("The player did not report the requested variable value.")

    def _variable_target(self, params):
        key = params.get("variable")
        if key not in self._names:
            raise RPCRefusal("This variable is unavailable on the player.")
        value = params.get("value", "")
        if not isinstance(value, str):
            raise CommandParamError("Enter a text value for the project variable.")
        return key, self._names[key], value

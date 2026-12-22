"""Yealink AV ONE routing and room controls through a CT200 or CT300.

Python coordinates expiring HTTPS credentials across requests, watches three
room change feeds and matches asynchronous configuration results to endpoint
IDs. Matrix sources use stable MAC addresses even after a device changes IP.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import uuid

import httpx
from openavc.core.connection_fault import CHILD_NOT_RESPONDING
from openavc.drivers.base import BaseDriver, ConnectionFaultError

try:
    from openavc.drivers.base import CommandRefusedError
except ImportError:  # OpenAVC before 0.37.1
    CommandRefusedError = RuntimeError


class Refused(CommandRefusedError):
    """An operation the controller could not complete or confirm."""


class _IncompleteSettings(Refused):
    """At least one endpoint supplied no usable result for a completed read."""


_ROOT = "/open/api/v1/"
_LOGIN = "Check the HTTPS client ID and client secret on the controller."
_FEEDS = {"macro": "macro", "monitor": "monitor", "auto_routing": "autoRouting"}
_PAGES = {"space": "spaces", "macro": "macros", "monitor": "monitors", "auto_routing": "autoRoutings"}
_PRESETS = {"preset": ("preset", "presetId"), "auto_group": ("auto", "autoId")}
_SIGNALS = {"av": "Audio/Video", "audio": "Audio", "video": "Video"}
_AV = "routing/av/real"
_USB = "routing/usb"
_SETTINGS = {"video": "devices/video/input", "audio": "devices/audio", "usb": "devices/advanced/usb"}
_FIELDS = {
    "audio": {"volume": "audioOutVolume", "audio_enabled": "analogAudioOut"},
    "encoder": {
        "lan_source": "lanOut",
        "loop_source": "loopOut",
        "lan_auto": "lanOutSwitching",
        "loop_auto": "loopOutSwitching",
    },
    "decoder": {
        "hdmi_source": "hdmiOut",
        "capture_source": "videoCaptureOut",
        "auto_switch": "autoSwitching",
    },
    "usb": {"usb_mode": "usbMode", "usb_switch": "usbSwitch", "usb_host": "usbHost"},
}
_FLAGS = {"audio_enabled", "lan_auto", "loop_auto", "auto_switch"}
_RECOVERABLE = (Refused, ValueError)
_NETWORK = (httpx.HTTPError, OSError, TimeoutError)


def _word(value):
    if isinstance(value, str) and value.strip():
        return value.strip()
    raise Refused("Expected a nonempty text value.")


def _key(value):
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise Refused("The controller returned an invalid ID.")
    return value


def _mac(value):
    return _key(_word(value).replace(":", "").replace("-", "")).upper()


def _switch(value):
    word = str(value).lower()
    if word in ("true", "1", "on"):
        return True
    if word in ("false", "0", "off"):
        return False
    raise Refused("Expected an on or off value.")


def _volume(value):
    if not re.fullmatch(r"[0-9]{1,3}", str(value)) or int(value) > 100:
        raise Refused("Choose a whole volume from 0 to 100.")
    return int(value)


def _object(value):
    if not isinstance(value, dict):
        raise Refused("Expected an object from the controller.")
    return value


def _rows(data, field="list"):
    rows = data.get(field)
    if not isinstance(rows, list):
        raise Refused(f"Missing or incomplete {field} data.")
    return [_object(r) for r in rows]


def _payload(response):
    status = response.status_code
    if status != 200:
        raise Refused(f"The controller returned HTTP {status}.")
    result = _object(response.json_data)
    ret = result.get("ret")
    if type(ret) is not int:
        raise Refused("Missing controller result code.")
    if ret < 0 or result.get("error"):
        error = result.get("error")
        code = error.get("errorCode") if isinstance(error, dict) else None
        detail = f" (error {code})" if type(code) is int else ""
        raise Refused(f"The controller refused the request{detail}.")
    data = result.get("data")
    return {} if data is None else _object(data)


def _headers(token):
    return {"Token": token, "timestamp": str(time.time_ns() // 1_000_000), "nonce": uuid.uuid4().hex}


def _seconds(expiry):
    if expiry is None:
        return 3600
    if type(expiry) is not int or expiry <= 0:
        raise Refused("The controller returned an invalid token lifetime.")
    seconds = expiry / 1000 - time.time() if expiry > 10**11 else expiry
    if seconds <= 0:
        raise Refused("Token already expired. Check the clocks on both systems.")
    return min(seconds, 3600)


def _status(row):
    status = _word(row.get("status")).lower()
    if status not in ("online", "offline"):
        raise Refused("Unknown endpoint status.")
    return status


def _devices(data):
    devices = {}
    ids = set()
    for row in _rows(data):
        role = _word(row.get("type")).lower()
        if role not in ("encoder", "decoder"):
            continue
        mac = _mac(row.get("macAddress"))
        uid = _word(row.get("id"))
        if mac in devices or uid in ids:
            raise Refused("The endpoint list contains duplicate IDs.")
        ids.add(uid)
        devices[mac] = {
            **row,
            "type": role,
            "model": _word(row.get("model")),
            "id": uid,
            "status": _status(row),
            "name": row.get("name") or mac,
        }
    return devices


def _entry(row):
    return {"model": row["model"], "mac": row["macAddress"]}


def _values(row, kind):
    data = {"name": _word(row.get("name") or row.get("id"))}
    if kind in ("monitor", "auto_routing", "auto_group"):
        data["enabled"] = _switch(row.get("enable"))
    elif kind == "preset":
        data["applied"] = _switch(row.get("enable"))
    if kind in _FEEDS:
        data["space_id"] = str(row.get("spaceId") or "")
    return data


def _space_rows(data, offset):
    if data.get("skip", offset) != offset:
        raise Refused("Invalid page offset. Refresh the controller.")
    return [{"spaceId": data.get("spaceId"), **row} for row in _rows(data)]


def _choices(rows, kind, field):
    items = {}
    for row in rows:
        key = _key(row.get(field))
        if key in items:
            raise Refused(f"Duplicate {kind} ID. Refresh the controller.")
        items[key] = _values(row, kind)
    return items


def _read_value(prop, value):
    if prop in _FLAGS:
        return _switch(value)
    if prop == "volume":
        return _volume(value)
    return _word(value)


def _usb_settings(data):
    if data.get("usbSwitch") == "follow_video" and not data.get("usbHost"):
        return {"usb_mode": _word(data.get("usbMode")), "usb_switch": "follow_video", "usb_host": ""}
    return _settings(data, "usb")


def _settings(row, kind):
    return {key: _read_value(key, row.get(field)) for key, field in _FIELDS[kind].items()}


def _encode(values, kind):
    return {field: int(values[key]) if key in _FLAGS else values[key] for key, field in _FIELDS[kind].items()}


def _video_audio(rows):
    routes = {}
    for row in rows:
        rx = _mac(row.get("receiverMac"))
        tx = _mac(row.get("transmitterMac"))
        signal = _word(row.get("signal"))
        if signal not in _SIGNALS.values():
            raise Refused("Unknown audio or video signal in route list.")
        for plane in ["Audio", "Video"] if signal == "Audio/Video" else [signal]:
            _add_route(routes, (rx, plane.lower()), tx)
    return routes


def _add_route(routes, key, tx):
    if routes.setdefault(key, tx) != tx:
        raise Refused("Conflicting sources in the controller’s routing list.")


def _usb_routes(rows):
    routes = {}
    for row in rows:
        if row.get("signal") != "None":
            _add_route(routes, (_mac(row.get("receiverMac")), "usb"), _mac(row.get("transmitterMac")))
    return routes


def _matrix(routes, rx):
    video = routes.get((rx, "video"), "")
    audio = routes.get((rx, "audio"), "")
    return {"source_video": video, "source_audio": audio, "source_av": video if video == audio else ""}


def _matches(routes, request):
    tx, rx, plane, connect = request
    signals = ["video", "audio"] if plane == "av" else [plane]
    return all((routes.get((rx, signal)) == tx) == connect for signal in signals)


def _serial(p):
    return {
        "baudRate": int(p["baud"]),
        "dataBits": int(p["bits"]),
        "parity": p["parity"],
        "stopBits": int(p["stop"]),
        "flowControl": p["flow"],
    }


def _display(p):
    data = p["data"]
    if p["format"] == "hex":
        if not re.fullmatch(r"(?:[0-9a-fA-F]{2}\s*)+", data.strip()):
            raise Refused("Enter complete hexadecimal bytes, for example 01 02 0D.")
    elif not data.isascii():
        raise Refused("Choose ASCII characters or send hexadecimal bytes.")
    result = {"controlType": p.get("control", "RS232"), "commandType": p["format"], "commandString": data}
    if result["controlType"] == "RS232":
        result["serial"] = _serial(p)
    return result


def _choice(spec, raw):
    if str(raw) not in spec["values"]:
        raise Refused(f"Choose a valid value for {spec['label']}.")
    return str(raw)


def _parameter(spec, raw):
    kind = spec["type"]
    if kind == "boolean":
        return _switch(raw)
    if kind == "integer":
        return _volume(raw)
    if kind == "enum":
        return _choice(spec, raw)
    if spec.get("trim", True):
        _word(raw)
    elif not isinstance(raw, str) or not raw:
        raise Refused("Enter a display command.")
    return raw


class YealinkCTDriver(BaseDriver):
    """Control a Yealink AV ONE system through the controller's HTTPS API."""

    DRIVER_INFO = {  # noqa: RUF012 - the catalog reads this literal
        "id": "yealink_ct",
        "name": "Yealink CT200 and CT300",
        "manufacturer": "Yealink",
        "category": "switcher",
        "author": "OpenAVC",
        "version": "1.1.0",
        "verified": False,
        "transport": "http",
        "ports": [443],
        "protocols": ["https"],
        "discovery": {
            "oui": [
                "00:15:65", "24:9a:d8", "34:97:d7", "44:db:d2", "64:4f:56", "80:5e:0c",
                "80:5e:c0", "b0:61:a9", "c4:fc:22", "ec:1d:a9", "f0:16:53",
            ],
            "hostname": [r"(?:^|[-_.])(?:ct[-_]?[23]00)(?:[-_.]|$)"],
            "manufacturer_alias": ["Yealink"],
        },
        "web_ui": False,
        "min_platform_version": "0.29.0",
        "description": "Control an AV ONE system through a Yealink CT200 or CT300. Route audio, video and USB between EN300 and DE300 endpoints, recall presets, run room actions and adjust endpoint settings.",
        "source_url": "https://support.yealink.com/docs/ct300/yealink-ct200-ct300-https-control-api/c720c5f98246415ab7f3714a841fda77",
        "tags": ["av-one", "avone", "avoip", "matrix", "en300", "de300", "usb", "routing", "room-control"],
        "compatible_models": [
            {
                "manufacturer": "Yealink",
                "models": ["CT200", "CT300"],
                "confidence": "untested",
                "notes": "Connect to the controller with HTTPS API credentials. The controller manages EN300 encoders and DE300 decoders.",
            }
        ],
        "help": {
            "overview": "Use one device per controller. Select encoders and decoders by name in the matrix. Audio and video can follow each other or switch separately. For reverse USB connections, use Set USB route by role. A blank source means no route, or different sources on the combined view. Use Routing feedback current to check freshness.",
            "setup": "Enable HTTPS API access and enter the controller address, service port, client ID and client secret. Confirm the port on site. Use a host name that matches the certificate. Refresh controller to load the endpoints and room controls. Create presets and actions in the Yealink system first. In simulation use any nonempty client ID and secret and turn off certificate checking for the simulator’s self-signed certificate.",
            "connection": "Check the API credentials and the clocks on the controller and OpenAVC if sign-in fails. The driver renews the token. Room updates use three long polls. Periodic reads still run if the controller does not offer notifications.",
        },
        "default_config": {
            "host": "",
            "port": 443,
            "ssl": True,
            "verify_ssl": True,
            "client_id": "",
            "client_secret": "",
            "poll_interval": 5,
            "verify_timeout": 0,
            "room_updates": True,
        },
        "config_schema": {
            "host": {
                "label": "Controller address",
                "type": "string",
                "description": "Enter the IP address or host name of the CT200 or CT300.",
                "required": True,
            },
            "port": {
                "label": "HTTPS port",
                "type": "integer",
                "description": "Use the port set for the controller’s HTTPS service.",
                "default": 443,
                "min": 1,
                "max": 65535,
            },
            "client_id": {
                "label": "Client ID",
                "type": "string",
                "description": "Enter the ID issued for HTTPS API access.",
                "required": True,
            },
            "client_secret": {
                "label": "Client secret",
                "type": "string",
                "description": "Enter the matching API secret.",
                "required": True,
                "secret": True,
            },
            "verify_ssl": {
                "label": "Verify HTTPS certificate",
                "type": "boolean",
                "description": "Turn off only for a known device on a trusted network or for the simulator.",
                "default": True,
                "advanced": True,
            },
            "poll_interval": {
                "label": "Poll interval (seconds)",
                "type": "integer",
                "description": "Read routes, active presets and endpoint availability at this interval. Check settings and room lists every 30 seconds or on the next poll.",
                "default": 5,
                "min": 1,
                "max": 3600,
            },
            "room_updates": {
                "label": "Listen for room changes",
                "type": "boolean",
                "description": "Keep the action, automation and automatic routing lists up to date between polls.",
                "default": True,
                "advanced": True,
            },
        },
        "routing": {
            "destination_child_type": "decoder",
            "source_child_type": "encoder",
            "destination_param": "output",
            "source_param": "input",
            "planes": [
                {"label": "Audio and video", "route_property": "source_av", "command": "route_av"},
                {"label": "Video", "route_property": "source_video", "command": "route_video"},
                {"label": "Audio", "route_property": "source_audio", "command": "route_audio"},
                {"label": "USB", "route_property": "source_usb", "command": "route_usb"},
            ],
        },
        "state_variables": {
            "encoder_count": {"label": "Encoders", "type": "integer"},
            "decoder_count": {"label": "Decoders", "type": "integer"},
            "offline_count": {"label": "Offline endpoints", "type": "integer", "cloud_priority": "high"},
            "endpoint_options": {"label": "Endpoint choices", "type": "string"},
            "usb_routing_mode": {"label": "USB routing mode", "type": "string"},
            "active_preset": {"label": "Active routing preset", "type": "string"},
            "last_action": {"label": "Last preset action accepted", "type": "string"},
            "last_error": {"label": "Last error", "type": "string"},
            "notifications": {"label": "Room updates", "type": "string"},
            "routes_current": {"label": "Routing feedback current", "type": "boolean"},
            "settings_current": {"label": "Endpoint settings current", "type": "boolean"},
        },
        "child_entity_types": {
            "encoder": {
                "label": "Encoder",
                "label_plural": "Encoders",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["name", "ip_address", "lan_source", "volume"],
                "state_variables": {
                    "name": {"label": "Name", "type": "string"},
                    "model": {"label": "Model", "type": "string"},
                    "mac": {"label": "MAC address", "type": "string"},
                    "ip_address": {"label": "IP address", "type": "string"},
                    "firmware": {"label": "Firmware", "type": "string"},
                    "volume": {
                        "label": "Output volume",
                        "type": "integer",
                        "min": 0,
                        "max": 100,
                        "step": 1,
                        "unit": "%",
                    },
                    "audio_enabled": {"label": "Audio output enabled", "type": "boolean"},
                    "usb_mode": {"label": "USB role", "type": "string"},
                    "usb_switch": {"label": "USB switching", "type": "string"},
                    "usb_host": {"label": "USB host", "type": "string"},
                    "source_usb": {"label": "USB source", "type": "string"},
                    "audio_current": {"label": "Audio settings current", "type": "boolean"},
                    "video_current": {"label": "Video settings current", "type": "boolean"},
                    "usb_current": {"label": "USB settings current", "type": "boolean"},
                    "lan_source": {"label": "Network output source", "type": "string"},
                    "loop_source": {"label": "Loop output source", "type": "string"},
                    "lan_auto": {"label": "Network auto switching", "type": "boolean"},
                    "loop_auto": {"label": "Loop auto switching", "type": "boolean"},
                },
            },
            "decoder": {
                "label": "Decoder",
                "label_plural": "Decoders",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["name", "source_video", "source_audio", "source_usb"],
                "state_variables": {
                    "name": {"label": "Name", "type": "string"},
                    "model": {"label": "Model", "type": "string"},
                    "mac": {"label": "MAC address", "type": "string"},
                    "ip_address": {"label": "IP address", "type": "string"},
                    "firmware": {"label": "Firmware", "type": "string"},
                    "volume": {
                        "label": "Output volume",
                        "type": "integer",
                        "min": 0,
                        "max": 100,
                        "step": 1,
                        "unit": "%",
                    },
                    "audio_enabled": {"label": "Audio output enabled", "type": "boolean"},
                    "usb_mode": {"label": "USB role", "type": "string"},
                    "usb_switch": {"label": "USB switching", "type": "string"},
                    "usb_host": {"label": "USB host", "type": "string"},
                    "source_usb": {"label": "USB source", "type": "string"},
                    "audio_current": {"label": "Audio settings current", "type": "boolean"},
                    "video_current": {"label": "Video settings current", "type": "boolean"},
                    "usb_current": {"label": "USB settings current", "type": "boolean"},
                    "hdmi_source": {"label": "HDMI output source", "type": "string"},
                    "capture_source": {"label": "Capture source", "type": "string"},
                    "auto_switch": {"label": "Automatic switching", "type": "boolean"},
                    "source_av": {"label": "Combined audio and video source", "type": "string"},
                    "source_audio": {"label": "Audio source", "type": "string"},
                    "source_video": {"label": "Video source", "type": "string"},
                },
            },
            "preset": {
                "label": "Routing preset",
                "label_plural": "Routing presets",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["name", "applied"],
                "state_variables": {
                    "name": {"label": "Name", "type": "string"},
                    "applied": {"label": "Applied", "type": "boolean"},
                },
            },
            "auto_group": {
                "label": "Automatic route group",
                "label_plural": "Automatic route groups",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["name", "enabled"],
                "state_variables": {
                    "name": {"label": "Name", "type": "string"},
                    "enabled": {"label": "Enabled", "type": "boolean"},
                },
            },
            "space": {
                "label": "Space",
                "label_plural": "Spaces",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["name"],
                "state_variables": {"name": {"label": "Name", "type": "string"}},
            },
            "macro": {
                "label": "Preset action",
                "label_plural": "Preset actions",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["name"],
                "state_variables": {
                    "name": {"label": "Name", "type": "string"},
                    "space_id": {"label": "Space ID", "type": "string"},
                },
            },
            "monitor": {
                "label": "Automation",
                "label_plural": "Automations",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["name", "enabled"],
                "state_variables": {
                    "name": {"label": "Name", "type": "string"},
                    "enabled": {"label": "Enabled", "type": "boolean"},
                    "space_id": {"label": "Space ID", "type": "string"},
                },
            },
            "auto_routing": {
                "label": "Room auto route",
                "label_plural": "Room auto routes",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["name", "enabled"],
                "state_variables": {
                    "name": {"label": "Name", "type": "string"},
                    "enabled": {"label": "Enabled", "type": "boolean"},
                    "space_id": {"label": "Space ID", "type": "string"},
                },
            },
        },
        "commands": {
            "set_auto_group": {
                "label": "Set automatic route group",
                "help": "Turn the selected automatic route group on or off and check its state.",
                "params": {
                    "auto_group": {
                        "label": "Automatic route group",
                        "type": "child_id",
                        "required": True,
                        "child_type": "auto_group",
                    },
                    "enabled": {"label": "Enabled", "type": "boolean", "required": True},
                },
                "sets": {"enabled": "{enabled}"},
            },
            "get_auto_group": {
                "label": "Read automatic route group",
                "help": "Check whether the selected automatic route group is enabled.",
                "params": {
                    "auto_group": {
                        "label": "Automatic route group",
                        "type": "child_id",
                        "required": True,
                        "child_type": "auto_group",
                    }
                },
                "query_for": "enabled",
            },
            "set_monitor": {
                "label": "Set automation",
                "help": "Turn the selected automation on or off and check its state.",
                "params": {
                    "monitor": {
                        "label": "Automation",
                        "type": "child_id",
                        "required": True,
                        "child_type": "monitor",
                    },
                    "enabled": {"label": "Enabled", "type": "boolean", "required": True},
                },
                "sets": {"enabled": "{enabled}"},
            },
            "get_monitor": {
                "label": "Read automation",
                "help": "Check whether the selected automation is enabled.",
                "params": {
                    "monitor": {
                        "label": "Automation",
                        "type": "child_id",
                        "required": True,
                        "child_type": "monitor",
                    }
                },
                "query_for": "enabled",
            },
            "set_auto_routing": {
                "label": "Set room auto route",
                "help": "Turn the selected room auto route on or off and check its state.",
                "params": {
                    "auto_routing": {
                        "label": "Room auto route",
                        "type": "child_id",
                        "required": True,
                        "child_type": "auto_routing",
                    },
                    "enabled": {"label": "Enabled", "type": "boolean", "required": True},
                },
                "sets": {"enabled": "{enabled}"},
            },
            "get_auto_routing": {
                "label": "Read room auto route",
                "help": "Check whether the selected room auto route is enabled.",
                "params": {
                    "auto_routing": {
                        "label": "Room auto route",
                        "type": "child_id",
                        "required": True,
                        "child_type": "auto_routing",
                    }
                },
                "query_for": "enabled",
            },
            "refresh": {
                "label": "Refresh controller",
                "help": "Read the endpoint list, current routes, endpoint settings, presets and room controls.",
            },
            "get_routes": {
                "label": "Read routes",
                "help": "Read audio, video and USB connections for every endpoint.",
            },
            "get_devices": {
                "label": "Read endpoints",
                "help": "Refresh names, addresses, firmware and online status.",
            },
            "get_presets": {
                "label": "Read routing presets",
                "help": "Update preset names, applied status and automatic route groups.",
            },
            "get_controls": {
                "label": "Read room controls",
                "help": "List spaces, preset actions, automations and room auto routes.",
            },
            "route_av": {
                "label": "Route audio and video",
                "help": "Connect audio and video from the encoder to the decoder and check the route.",
                "params": {
                    "input": {
                        "label": "Encoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "encoder",
                    },
                    "output": {
                        "label": "Decoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "decoder",
                    },
                },
            },
            "disconnect_av": {
                "label": "Disconnect audio and video",
                "help": "Remove only the selected audio and video connection.",
                "params": {
                    "input": {
                        "label": "Encoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "encoder",
                    },
                    "output": {
                        "label": "Decoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "decoder",
                    },
                },
            },
            "route_video": {
                "label": "Route video",
                "help": "Connect video from the encoder to the decoder and check the route.",
                "params": {
                    "input": {
                        "label": "Encoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "encoder",
                    },
                    "output": {
                        "label": "Decoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "decoder",
                    },
                },
            },
            "disconnect_video": {
                "label": "Disconnect video",
                "help": "Remove only the selected video connection.",
                "params": {
                    "input": {
                        "label": "Encoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "encoder",
                    },
                    "output": {
                        "label": "Decoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "decoder",
                    },
                },
            },
            "route_audio": {
                "label": "Route audio",
                "help": "Connect audio from the encoder to the decoder and check the route.",
                "params": {
                    "input": {
                        "label": "Encoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "encoder",
                    },
                    "output": {
                        "label": "Decoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "decoder",
                    },
                },
            },
            "disconnect_audio": {
                "label": "Disconnect audio",
                "help": "Remove only the selected audio connection.",
                "params": {
                    "input": {
                        "label": "Encoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "encoder",
                    },
                    "output": {
                        "label": "Decoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "decoder",
                    },
                },
            },
            "route_usb": {
                "label": "Route USB",
                "help": "Connect USB from the encoder to the decoder and check the route.",
                "params": {
                    "input": {
                        "label": "Encoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "encoder",
                    },
                    "output": {
                        "label": "Decoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "decoder",
                    },
                },
            },
            "disconnect_usb": {
                "label": "Disconnect USB",
                "help": "Remove only the selected USB connection.",
                "params": {
                    "input": {
                        "label": "Encoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "encoder",
                    },
                    "output": {
                        "label": "Decoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "decoder",
                    },
                },
            },
            "set_usb_route": {
                "label": "Set USB route by role",
                "help": "Choose the endpoints by their configured USB roles. Use this for USB in the opposite direction to video.",
                "params": {
                    "transmitter": {
                        "label": "USB transmitter",
                        "type": "string",
                        "required": True,
                        "options_state": "endpoint_options",
                    },
                    "receiver": {
                        "label": "USB receiver",
                        "type": "string",
                        "required": True,
                        "options_state": "endpoint_options",
                    },
                    "connected": {"label": "Connected", "type": "boolean", "required": True},
                },
            },
            "recall_preset": {
                "label": "Recall routing preset",
                "help": "Apply the selected audio and video routes and check the active preset.",
                "params": {
                    "preset": {
                        "label": "Routing preset",
                        "type": "child_id",
                        "required": True,
                        "child_type": "preset",
                    }
                },
                "sets": {"applied": True},
            },
            "get_preset": {
                "label": "Read routing preset",
                "help": "Check whether the controller reports this preset as applied.",
                "params": {
                    "preset": {
                        "label": "Routing preset",
                        "type": "child_id",
                        "required": True,
                        "child_type": "preset",
                    }
                },
                "query_for": "applied",
            },
            "invoke_macro": {
                "label": "Run preset action",
                "help": "Run the selected action once. The controller confirms acceptance. Check the room for the result.",
                "params": {
                    "macro": {
                        "label": "Preset action",
                        "type": "child_id",
                        "required": True,
                        "child_type": "macro",
                    }
                },
            },
            "set_encoder_volume": {
                "label": "Set encoder output volume",
                "help": "Change output volume for one encoder and keep its other audio setting.",
                "params": {
                    "encoder": {
                        "label": "Encoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "encoder",
                    },
                    "volume": {
                        "label": "Volume",
                        "type": "integer",
                        "required": True,
                        "min": 0,
                        "max": 100,
                        "unit": "%",
                    },
                },
                "sets": {"volume": "{volume}"},
            },
            "get_encoder_volume": {
                "label": "Read encoder output volume",
                "help": "Read the selected encoder audio settings.",
                "params": {
                    "encoder": {
                        "label": "Encoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "encoder",
                    }
                },
                "query_for": "volume",
            },
            "set_encoder_audio": {
                "label": "Set encoder audio output",
                "help": "Change audio output for one encoder and keep its other audio setting.",
                "params": {
                    "encoder": {
                        "label": "Encoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "encoder",
                    },
                    "enabled": {"label": "Enabled", "type": "boolean", "required": True},
                },
                "sets": {"audio_enabled": "{enabled}"},
            },
            "get_encoder_audio": {
                "label": "Read encoder audio output",
                "help": "Read the selected encoder audio settings.",
                "params": {
                    "encoder": {
                        "label": "Encoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "encoder",
                    }
                },
                "query_for": "audio_enabled",
            },
            "set_decoder_volume": {
                "label": "Set decoder output volume",
                "help": "Change output volume for one decoder and keep its other audio setting.",
                "params": {
                    "decoder": {
                        "label": "Decoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "decoder",
                    },
                    "volume": {
                        "label": "Volume",
                        "type": "integer",
                        "required": True,
                        "min": 0,
                        "max": 100,
                        "unit": "%",
                    },
                },
                "sets": {"volume": "{volume}"},
            },
            "get_decoder_volume": {
                "label": "Read decoder output volume",
                "help": "Read the selected decoder audio settings.",
                "params": {
                    "decoder": {
                        "label": "Decoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "decoder",
                    }
                },
                "query_for": "volume",
            },
            "set_decoder_audio": {
                "label": "Set decoder audio output",
                "help": "Change audio output for one decoder and keep its other audio setting.",
                "params": {
                    "decoder": {
                        "label": "Decoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "decoder",
                    },
                    "enabled": {"label": "Enabled", "type": "boolean", "required": True},
                },
                "sets": {"audio_enabled": "{enabled}"},
            },
            "get_decoder_audio": {
                "label": "Read decoder audio output",
                "help": "Read the selected decoder audio settings.",
                "params": {
                    "decoder": {
                        "label": "Decoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "decoder",
                    }
                },
                "query_for": "audio_enabled",
            },
            "get_audio_settings": {
                "label": "Read audio settings",
                "help": "Read the current settings of one encoder or decoder.",
                "params": {
                    "endpoint": {
                        "label": "Endpoint",
                        "type": "string",
                        "required": True,
                        "options_state": "endpoint_options",
                    }
                },
            },
            "get_video_settings": {
                "label": "Read video settings",
                "help": "Read the current settings of one encoder or decoder.",
                "params": {
                    "endpoint": {
                        "label": "Endpoint",
                        "type": "string",
                        "required": True,
                        "options_state": "endpoint_options",
                    }
                },
            },
            "get_usb_settings": {
                "label": "Read USB settings",
                "help": "Read the current settings of one encoder or decoder.",
                "params": {
                    "endpoint": {
                        "label": "Endpoint",
                        "type": "string",
                        "required": True,
                        "options_state": "endpoint_options",
                    }
                },
            },
            "configure_audio": {
                "label": "Set audio output and volume",
                "help": "Change both audio settings together for one or more endpoints.",
                "params": {
                    "endpoint": {
                        "label": "Endpoint",
                        "type": "string",
                        "required": True,
                        "options_state": "endpoint_options",
                    },
                    "enabled": {"label": "Enabled", "type": "boolean", "required": True},
                    "volume": {
                        "label": "Output volume",
                        "type": "integer",
                        "required": True,
                        "min": 0,
                        "max": 100,
                        "unit": "%",
                    },
                    "also": {
                        "label": "Additional MAC addresses",
                        "type": "string",
                        "help": "Optional. Separate addresses with commas. Use devices of the same type for audio or video settings.",
                    },
                },
            },
            "configure_encoder": {
                "label": "Set encoder video outputs",
                "help": "Select a source and automatic switching for each output.",
                "params": {
                    "encoder": {
                        "label": "Encoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "encoder",
                    },
                    "lan_source": {
                        "label": "Network source",
                        "type": "string",
                        "required": True,
                        "help": "Enter usb-c or a source value reported by this encoder.",
                    },
                    "lan_auto": {"label": "Automatic network switching", "type": "boolean", "required": True},
                    "loop_source": {
                        "label": "Loop source",
                        "type": "string",
                        "required": True,
                        "help": "Enter usb-c or a source value reported by this encoder.",
                    },
                    "loop_auto": {"label": "Automatic loop switching", "type": "boolean", "required": True},
                    "also": {
                        "label": "Additional MAC addresses",
                        "type": "string",
                        "help": "Optional. Separate addresses with commas. Use devices of the same type for audio or video settings.",
                    },
                },
            },
            "configure_decoder": {
                "label": "Set decoder video outputs",
                "help": "Choose HDMI and capture sources and automatic switching.",
                "params": {
                    "decoder": {
                        "label": "Decoder",
                        "type": "child_id",
                        "required": True,
                        "child_type": "decoder",
                    },
                    "hdmi_source": {
                        "label": "HDMI output",
                        "type": "enum",
                        "required": True,
                        "values": ["none", "hdmi input1", "lan in"],
                    },
                    "capture_source": {
                        "label": "Capture output",
                        "type": "enum",
                        "required": True,
                        "values": ["none", "hdmi input1", "lan in"],
                    },
                    "auto_switch": {"label": "Automatic switching", "type": "boolean", "required": True},
                    "also": {
                        "label": "Additional MAC addresses",
                        "type": "string",
                        "help": "Optional. Separate addresses with commas. Use devices of the same type for audio or video settings.",
                    },
                },
            },
            "configure_usb": {
                "label": "Set USB role and host",
                "help": "Choose a USB role and switching mode. The host selection applies in manual mode.",
                "params": {
                    "endpoint": {
                        "label": "Endpoint",
                        "type": "string",
                        "required": True,
                        "options_state": "endpoint_options",
                    },
                    "usb_mode": {
                        "label": "USB role",
                        "type": "enum",
                        "required": True,
                        "values": ["transmitter", "receiver"],
                    },
                    "usb_switch": {
                        "label": "USB switching",
                        "type": "enum",
                        "required": True,
                        "values": ["manual", "follow_video"],
                    },
                    "usb_host": {
                        "label": "Manual host",
                        "type": "enum",
                        "required": True,
                        "values": ["usb_host1", "usb_host2", "usb_c"],
                    },
                    "also": {
                        "label": "Additional MAC addresses",
                        "type": "string",
                        "help": "Optional. Separate addresses with commas. Use devices of the same type for audio or video settings.",
                    },
                },
            },
            "send_display": {
                "label": "Send display command",
                "help": "Send a display command through the endpoint. The controller cannot confirm what the display did.",
                "params": {
                    "control": {
                        "label": "Control type",
                        "type": "enum",
                        "required": True,
                        "values": ["CEC", "IR", "Off"],
                    },
                    "endpoint": {
                        "label": "Endpoint",
                        "type": "string",
                        "required": True,
                        "options_state": "endpoint_options",
                    },
                    "format": {
                        "label": "Command format",
                        "type": "enum",
                        "required": True,
                        "values": ["hex", "ascii"],
                    },
                    "data": {
                        "label": "Display command",
                        "type": "string",
                        "required": True,
                        "trim": False,
                        "help": "ASCII preserves spaces and line endings. For hexadecimal, enter complete bytes such as 01 02 0D.",
                    },
                    "also": {
                        "label": "Additional MAC addresses",
                        "type": "string",
                        "help": "Optional. Separate addresses with commas. Use devices of the same type for audio or video settings.",
                    },
                },
            },
            "send_serial": {
                "label": "Send RS-232 display command",
                "help": "Send a command with the display’s serial settings. The controller cannot confirm the display state.",
                "params": {
                    "endpoint": {
                        "label": "Endpoint",
                        "type": "string",
                        "required": True,
                        "options_state": "endpoint_options",
                    },
                    "format": {
                        "label": "Command format",
                        "type": "enum",
                        "required": True,
                        "values": ["hex", "ascii"],
                    },
                    "data": {
                        "label": "Display command",
                        "type": "string",
                        "required": True,
                        "trim": False,
                        "help": "ASCII preserves spaces and line endings. For hexadecimal, enter complete bytes such as 01 02 0D.",
                    },
                    "also": {
                        "label": "Additional MAC addresses",
                        "type": "string",
                        "help": "Optional. Separate addresses with commas. Use devices of the same type for audio or video settings.",
                    },
                    "baud": {
                        "label": "Baud rate",
                        "type": "enum",
                        "required": True,
                        "values": [
                            "300",
                            "600",
                            "1200",
                            "2400",
                            "4800",
                            "9600",
                            "19200",
                            "38400",
                            "57600",
                            "115200",
                        ],
                    },
                    "bits": {"label": "Data bits", "type": "enum", "required": True, "values": ["7", "8"]},
                    "parity": {
                        "label": "Parity",
                        "type": "enum",
                        "required": True,
                        "values": ["none", "odd", "even"],
                    },
                    "stop": {"label": "Stop bits", "type": "enum", "required": True, "values": ["1", "2"]},
                    "flow": {
                        "label": "Flow control",
                        "type": "enum",
                        "required": True,
                        "values": ["none", "dtr_dsr", "rts_cts", "xon_xoff"],
                    },
                },
            },
        },
        "quick_actions": ["route_av", "route_usb", "recall_preset", "invoke_macro", "refresh"],
    }

    def __init__(self, device_id, config, state, events):
        super().__init__(device_id, config, state, events)
        self._io = asyncio.Lock()
        self._auth = asyncio.Lock()
        self._token = ""
        self._renew_at = 0
        self._rejected = False
        self._listeners = []
        self._unavailable = set()
        self._devices = {}
        self._lists = {}
        self._initial = None
        self._details_at = 0
        self._route_at = 0
        self._current = set()
        self._problems = {}
        self._missing = {}
        self._read_routes = set()

    async def _pre_connect(self):
        self._rejected = False
        self._renew_at = self._details_at = self._route_at = 0
        self._token = ""
        self._current.clear()
        self._problems.clear()
        self._missing.clear()
        self._read_routes.clear()
        self._unavailable.clear()
        if not self.config.get("client_id") or not self.config.get("client_secret"):
            raise ConnectionFaultError(_LOGIN, code="auth_failed")
        self.set_states({"routes_current": False, "settings_current": False, "notifications": "Off"})

    def _transport_kwargs(self, transport_type, kwargs):
        kwargs["base_url"] = kwargs["base_url"].replace("http://", "https://", 1)
        kwargs.update(
            verify_ssl=_switch(self.config.get("verify_ssl", True)),
            auth_type="api_key",
            credentials={"header": "Token", "key": ""},
            default_headers={"Content-Type": "application/json"},
        )
        return kwargs

    async def _post_connect(self):
        try:
            self._initial = await self._inventory()
        except Refused as exc:
            raise ConnectionFaultError(
                f"Check the controller address and HTTPS service. {exc}", code="invalid_config"
            ) from exc

    async def _initial_sync(self):
        await self.poll()
        if _switch(self.config.get("room_updates", True)):
            self._listeners = [asyncio.create_task(self._listen(kind)) for kind in _FEEDS]
            self._notification_state()

    async def _stop_push(self):
        # Cancel long polls before the platform closes the shared HTTP client.
        await self._stop_listeners()
        await super()._stop_push()

    async def _stop_listeners(self):
        tasks, self._listeners = self._listeners, []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _close_session(self):
        await self._stop_listeners()
        self._initial = None
        self._token = ""
        self.set_states({"routes_current": False, "settings_current": False, "notifications": "Off"})

    def _reject(self):
        self._rejected = True
        self._token = ""
        raise ConnectionFaultError(_LOGIN, code="auth_failed")

    async def _login(self):
        pair = f"{self.config['client_id']}:{self.config['client_secret']}"
        encoded = base64.b64encode(pair.encode()).decode("ascii")
        self.redact_in_log(encoded)
        reply = await self.transport.request(
            "POST", _ROOT + "auth/clientToken", headers={"Authorization": encoded}
        )
        if reply.status_code in (401, 403):
            self._reject()
        return reply

    async def _issue(self, renew):
        if renew:
            reply = await self.transport.request("PUT", _ROOT + "auth/token", headers=_headers(self._token))
            if reply.status_code != 401:
                return reply
        return await self._login()

    def _usable(self, expired):
        if not self._token or self._token == expired:
            return False
        return time.monotonic() < self._renew_at

    async def _credential(self, expired=None):
        async with self._auth:
            if self._rejected:
                self._reject()
            if self._usable(expired):
                return self._token
            reply = await self._issue(bool(self._token and expired is None))
            data = _payload(reply)
            token = _word(data.get("token"))
            self.redact_in_log(token)
            seconds = _seconds(data.get("expireTime"))
            self._renew_at = time.monotonic() + seconds - min(120, seconds / 5)
            self._token = token
            return token

    async def _api(self, method, path, body=None, params=None):
        listen = path.endswith("/longPolling")
        token = await self._credential()
        for attempt in range(2):
            reply = await self.transport.request(
                method,
                _ROOT + path,
                headers=_headers(token),
                json_body=body,
                params=params,
                timeout=90 if listen else None,
            )
            if listen and reply.status_code == 204:
                return {"list": []}
            if reply.status_code != 401:
                return _payload(reply)
            if attempt:
                self._reject()
            token = await self._credential(expired=token)

    async def _inventory(self):
        return _devices(await self._api("POST", "devices/filter"))

    async def _liveness_probe(self):
        try:
            await self._inventory()
        except Refused:
            # A service error is a response. The status poll reports the details.
            return

    def _notification_state(self):
        status = "Listening"
        if self._unavailable:
            status = "Polling only for " + ", ".join(sorted(self._unavailable))
        self.set_state("notifications", status)

    async def _listen(self, kind):
        delay = 1
        while True:
            try:
                data = await self._api("POST", "ctrl/" + _FEEDS[kind] + "/longPolling")
                if not isinstance(data.get("list"), list):
                    raise Refused("Incomplete room change notice.")
                if data["list"]:
                    async with self._io:
                        await self._read_list(kind)
                self._unavailable.discard(kind)
                delay = 1
            except ConnectionFaultError:
                self._unavailable.add(kind)
                self._notification_state()
                return
            except _NETWORK + _RECOVERABLE:
                self._unavailable.add(kind)
                delay = min(60, delay * 2)
            self._notification_state()
            await asyncio.sleep(delay)

    def _replace(self, kind, items):
        for old in set(self.list_children(kind)) - items.keys():
            self.deregister_child(kind, old)
        for key, values in items.items():
            if self.is_child_registered(kind, key):
                self.set_child_state_batch(kind, key, values)
            else:
                self.register_child(kind, key, initial_state=values)

    def _endpoint(self, mac, row):
        online = row["status"] == "online"
        fault = (
            self.child_fault()
            if online
            else self.child_fault(CHILD_NOT_RESPONDING, "The controller reports this endpoint offline.")
        )
        return {
            "mac": mac,
            "model": row["model"],
            "name": _word(row["name"]),
            "ip_address": row.get("ipAddress") or "",
            "firmware": row.get("firmwareVersion") or "",
            **fault,
        }

    def _publish_devices(self, devices):
        roles = {"encoder": {}, "decoder": {}}
        options = []
        for mac, row in devices.items():
            roles[row["type"]][mac] = self._endpoint(mac, row)
            options.append({"value": mac, "label": f"{row['name']} ({row['model']}, {mac})"})
        for role, items in roles.items():
            self._replace(role, items)
        if devices.keys() != self._devices.keys():
            self._read_routes.clear()
            self.set_state("routes_current", False)
        # A returning endpoint may have changed its settings while unreachable.
        previous = set(self._online())
        self._devices = devices
        if previous != set(self._online()):
            self._details_at = 0
        self._retain_current()
        self.set_states(
            {
                "encoder_count": len(roles["encoder"]),
                "decoder_count": len(roles["decoder"]),
                "offline_count": sum(r["status"] != "online" for r in devices.values()),
                "endpoint_options": json.dumps(options),
            }
        )

    def _retain_current(self):
        live = set(self._online())
        self._current = {pair for pair in self._current if pair[0] in live}
        self._missing = {key: error for key, error in self._missing.items() if key[0] in live}
        for mac, row in self._devices.items():
            flags = {kind + "_current": (mac, kind) in self._current for kind in _SETTINGS}
            self.set_child_state_batch(row["type"], mac, flags)
        self._settings_state()

    def _online(self):
        return [mac for mac, row in self._devices.items() if row["status"] == "online"]

    def _settings_state(self):
        self.set_state("settings_current", len(self._current) == len(self._devices) * len(_SETTINGS))

    @staticmethod
    def _next_page(data, rows):
        total = data.get("total")
        if type(total) is not int:
            raise Refused("Invalid record count. Refresh the controller.")
        part = _space_rows(data, len(rows))
        rows.extend(part)
        if len(rows) == total:
            return False
        if not part or len(rows) > total:
            raise Refused("Room list changed during refresh. Read the list again.")
        return True

    async def _page(self, kind):
        rows = []
        while True:
            data = await self._api("POST", "ctrl/" + _PAGES[kind] + "/page", {"skip": len(rows), "limit": 50})
            if not self._next_page(data, rows):
                return _choices(rows, kind, "id")

    async def _read_list(self, kind):
        if kind in _PRESETS:
            path, field = _PRESETS[kind]
            data = await self._api("GET", "routing/av/" + path)
            items = _choices(_rows(data, path + "List"), kind, field)
        else:
            items = await self._page(kind)
        self._replace(kind, items)
        self._lists[kind] = items
        self._problems.pop(kind, None)
        if kind == "preset":
            self.set_state("active_preset", ", ".join(r["name"] for r in items.values() if r["applied"]))
        return items

    async def _routes(self, path):
        # An unused USB service must not prevent an AV tie or its readback.
        try:
            routes = await self._read_matrix(path)
        except _NETWORK + _RECOVERABLE:
            self._read_routes.discard(path)
            self.set_state("routes_current", False)
            raise
        self._problems.pop(path, None)
        self._read_routes.add(path)
        self.set_state("routes_current", len(self._read_routes) == 2)
        return routes

    async def _read_matrix(self, path):
        data = await self._api("GET", path)
        rows = _rows(data, "routing")
        if path == _AV:
            routes = _video_audio(rows)
            for mac in self.list_children("decoder"):
                self.set_child_state_batch("decoder", mac, _matrix(routes, mac))
            return routes
        routes = _usb_routes(rows)
        self.set_state("usb_routing_mode", _word(data.get("mode")))
        for mac, row in self._devices.items():
            self.set_child_state(row["type"], mac, "source_usb", routes.get((mac, "usb"), ""))
        return routes

    def _device(self, mac, role=None):
        row = self._devices.get(mac)
        if row is None:
            raise Refused("Refresh the endpoint list and select a device.")
        if role and row["type"] != role:
            raise Refused("Choose a listed endpoint. Refresh the controller if the list changed.")
        if row["status"] != "online":
            raise Refused(f"{row['name']} is offline.")
        return row

    def _targets(self, p, role=None):
        first = p.get(role) if role else p["endpoint"]
        keys = [_mac(first)]
        if p.get("also"):
            keys.extend(_mac(key) for key in p["also"].split(","))
        for key in keys:
            self._device(key, role)
        return list(dict.fromkeys(keys))

    def _entries(self, targets):
        return [_entry(self._device(key)) for key in targets]

    async def _job(self, kind, targets):
        path = _SETTINGS[kind]
        handle = await self._api("POST", path, {"list": self._entries(targets)})
        params = {"handleId": _word(handle.get("handleId"))}
        collected = {}
        for delay in (0, 0.1, 0.2, 0.4, 0.8, 1, 1, 1):
            await asyncio.sleep(delay)
            data = await self._api("GET", path, params=params)
            if "list" in data:
                collected.update({_word(r.get("id")): r for r in _rows(data)})
            if _switch(data.get("reqFinish")):
                return collected
        raise Refused(f"The controller is still gathering {kind} settings. Read them again.")

    async def _endpoint_settings(self, kind, mac, rows):
        device = self._device(mac)
        if kind == "usb":
            data = await self._api("GET", _SETTINGS[kind], params=_entry(device))
            return _usb_settings(data)
        row = rows.get(device["id"])
        if row is None:
            raise Refused("Missing from the controller reply.")
        for field in ("model", "type"):
            if row.get(field, device[field]) != device[field]:
                raise Refused("The reply identifies a different endpoint.")
        return _settings(row, kind if kind == "audio" else device["type"])

    def _publish_settings(self, kind, targets, result):
        updates = []
        for mac in targets:
            valid = mac in result
            if valid:
                self._current.add((mac, kind))
            else:
                self._current.discard((mac, kind))
            values = {**result.get(mac, {}), kind + "_current": valid}
            updates.append((self._devices[mac]["type"], mac, values))
        self.set_children_state_batch(updates)
        self._settings_state()

    async def _read_settings(self, kind, targets):
        # A completed job can omit one endpoint. Keep the other readings and
        # never use a missing companion setting in a read-modify-write.
        result = {}
        try:
            rows = {} if kind == "usb" else await self._job(kind, targets)
            await self._collect_settings(kind, targets, rows, result)
        finally:
            self._publish_settings(kind, targets, result)
        if set(targets) == set(self._online()):
            self._problems.pop(kind, None)
        if len(result) != len(targets):
            errors = [self._missing[mac, kind] for mac in targets if mac not in result]
            raise _IncompleteSettings(" ".join(errors))
        return result

    async def _collect_settings(self, kind, targets, rows, result):
        for mac in targets:
            try:
                result[mac] = await self._endpoint_settings(kind, mac, rows)
                self._missing.pop((mac, kind), None)
            except _RECOVERABLE as exc:
                name = self._devices[mac]["name"]
                self._missing[mac, kind] = f"{name} {kind.upper() if kind == 'usb' else kind} settings. {exc}"

    async def _read_devices(self):
        devices = self._initial
        self._initial = None
        self._publish_devices(devices if devices is not None else await self._inventory())
        self._problems.pop("devices", None)

    async def _section(self, section):
        if section == "devices":
            return await self._read_devices()
        if section in (_AV, _USB):
            return await self._routes(section)
        if section in _SETTINGS:
            online = self._online()
            if online:
                await self._read_settings(section, online)
            return
        await self._read_list(section)

    def _feedback_errors(self):
        return " ".join([*self._problems.values(), *self._missing.values()])

    async def _try_section(self, section):
        self._problems.pop(section, None)
        try:
            await self._section(section)
        except _IncompleteSettings:
            # Endpoint names and individual failures are already in _missing.
            return
        except _RECOVERABLE as exc:
            label = {_AV: "AV routes", _USB: "USB routes"}.get(section, section.replace("_", " "))
            self._problems[section] = f"{label}. {exc}"

    async def _refresh(self, full):
        async with self._io:
            await self._try_section("devices")
        sections = [_AV, _USB, "preset"]
        if full or time.monotonic() >= self._details_at:
            sections.extend(["auto_group", *_PAGES, *_SETTINGS])
            self._details_at = time.monotonic() + 30
        for section in sections:
            async with self._io:
                await self._try_section(section)
        detail = self._feedback_errors()
        self.set_state("last_error", detail)
        if full and detail:
            raise Refused(detail)

    async def poll(self):
        await self._refresh(False)

    async def refresh_children(self):
        await self._refresh(True)
        return {"endpoints": len(self._devices), **{k: len(v) for k, v in self._lists.items()}}

    def _route_body(self, request):
        source, dest, plane, connected = request
        if source == dest:
            raise Refused("Choose two different USB endpoints.")
        tx = self._device(source)
        rx = self._device(dest)
        pair = {
            "transmitterMac": tx["macAddress"],
            "receiverMac": rx["macAddress"],
            "transmitterIp": _word(tx.get("ipAddress")),
            "receiverIp": _word(rx.get("ipAddress")),
        }
        if plane == "usb":
            return _USB, {
                "mode": "Manual",
                "routing": [{**pair, "signal": "Audio/Video" if connected else "None"}],
            }
        return _AV, {**pair, "signal": _SIGNALS[plane], "action": "open" if connected else "close"}

    async def _route(self, request):
        path, body = self._route_body(request)
        await asyncio.sleep(max(0, self._route_at - time.monotonic()))
        await self._api("PUT", path, body)
        self._route_at = time.monotonic() + 0.5
        for delay in (0.1, 0.25, 0.5, 1):
            await asyncio.sleep(delay)
            if _matches(await self._routes(path), request):
                await self._preset_after_route(path)
                return
        raise Refused("The controller accepted the change but did not confirm the requested route.")

    async def _preset_after_route(self, path):
        if path != _AV:
            return
        # A second read checks the preset. A timeout here must not turn a
        # confirmed tie into a failed route, or prompt a second switch.
        try:
            await self._try_section("preset")
        except ConnectionFaultError:
            raise
        except _NETWORK:
            self._problems["preset"] = "The route changed. Could not read the active preset."

    async def _check_item(self, kind, key, flag, expected):
        for delay in (0, 0.2, 0.5):
            await asyncio.sleep(delay)
            items = await self._read_list(kind)
            if items.get(key, {}).get(flag) == expected:
                return
        raise Refused("The controller did not confirm the requested setting.")

    async def _room(self, command, p):
        kind = next(iter(p))
        key = p[kind]
        if command.startswith("get_"):
            if key not in await self._read_list(kind):
                raise Refused("The controller no longer lists this item.")
            return
        if kind == "macro":
            await self._api("POST", "ctrl/macro/invoke", {"macroId": key})
            self.set_state("last_action", self._lists[kind][key]["name"])
            self._details_at = 0
            return
        if kind == "preset":
            await self._api("PUT", "routing/av/preset/enable", {"presetId": key})
            await self._check_item(kind, key, "applied", True)
            await self._routes(_AV)
            return
        await self._toggle(kind, key, p["enabled"])

    async def _toggle(self, kind, key, enabled):
        if kind == "auto_group":
            action = "enable" if enabled else "disable"
            await self._api("PUT", "routing/av/auto/" + action, {"autoId": key})
        else:
            path = _FEEDS[kind]
            await self._api("PUT", "ctrl/" + path, {path + "Id": key, "enable": enabled})
        await self._check_item(kind, key, "enabled", enabled)

    def _configuration(self, kind, targets, values):
        entries = self._entries(targets)
        schema = self._device(targets[0])["type"] if kind == "video" else kind
        fields = _encode(values, schema)
        if kind == "usb":
            body = {**fields, "list": entries}
        elif len(entries) == 1:
            body = {"singleList": [{**entries[0], **fields}]}
        else:
            body = {"batchConfig": fields, "batchList": entries}
        return body

    async def _write_settings(self, kind, targets, values):
        body = self._configuration(kind, targets, values)
        await self._api("PUT", _SETTINGS[kind], body)
        expected = {**values}
        if expected.get("usb_switch") == "follow_video":
            expected.pop("usb_host")
        for delay in (0.1, 0.3, 0.6):
            await asyncio.sleep(delay)
            result = await self._read_settings(kind, targets)
            if all(expected.items() <= row.items() for row in result.values()):
                return
        raise Refused(f"The controller did not confirm all {kind} settings.")

    async def _audio(self, command, p):
        action, role, prop = command.split("_")
        targets = self._targets(p, role)
        rows = await self._read_settings("audio", targets)
        if action == "set":
            values = rows[targets[0]]
            if prop == "volume":
                values["volume"] = p["volume"]
            else:
                values["audio_enabled"] = p["enabled"]
            await self._write_settings("audio", targets, values)

    async def _configure(self, schema, p):
        role = schema if schema in ("encoder", "decoder") else None
        targets = self._targets(p, role)
        if schema == "audio":
            if len({self._device(mac)["type"] for mac in targets}) > 1:
                raise Refused("Select only encoders or only decoders for an audio batch.")
            values = {"volume": p["volume"], "audio_enabled": p["enabled"]}
        else:
            values = {key: p[key] for key in _FIELDS[schema]}
        await self._write_settings("video" if role else schema, targets, values)

    def _params(self, command, raw):
        spec = self.DRIVER_INFO["commands"].get(command)
        if spec is None:
            raise Refused("Unknown controller command.")
        params = {}
        for field, item in spec.get("params", {}).items():
            if not item.get("required") and raw.get(field) in (None, ""):
                continue
            value = _parameter(item, raw.get(field))
            if item["type"] == "child_id":
                value = self._target(item["child_type"], value)
            params[field] = value
        return params

    def _target(self, kind, value):
        if kind in ("encoder", "decoder"):
            mac = _mac(value)
            self._device(mac, kind)
            return mac
        if value not in self._lists.get(kind, {}):
            raise Refused("Choose a listed item. Refresh the room controls if the list changed.")
        return value

    async def _query(self, command, p):
        if command.endswith("_settings"):
            return await self._read_settings(command.split("_")[1], self._targets(p))
        if command == "get_devices":
            return await self._read_devices()
        if command == "get_routes":
            await self._routes(_AV)
            return await self._routes(_USB)
        for kind in _PRESETS if command == "get_presets" else _PAGES:
            await self._read_list(kind)

    async def _execute(self, command, p):
        if command.startswith(("route_", "disconnect_")):
            return await self._route(
                (p["input"], p["output"], command.split("_")[1], command.startswith("route_"))
            )
        if command == "set_usb_route":
            return await self._route((_mac(p["transmitter"]), _mac(p["receiver"]), "usb", p["connected"]))
        if command.startswith("send_"):
            body = {**_display(p), "list": self._entries(self._targets(p))}
            return await self._api("PUT", "devices/advanced/displayControl/test", body)
        if command.startswith("configure_"):
            return await self._configure(command.split("_")[1], p)
        if "encoder" in p or "decoder" in p:
            return await self._audio(command, p)
        if p.keys() & self._lists.keys():
            return await self._room(command, p)
        return await self._query(command, p)

    async def send_command(self, command, params=None):
        try:
            if command == "refresh":
                return await self._refresh(True)
            async with self._io:
                await self._execute(command, self._params(command, params or {}))
                self.set_state("last_error", self._feedback_errors())
        except Refused as exc:
            self.set_state("last_error", str(exc))
            raise

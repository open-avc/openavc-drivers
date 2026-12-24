"""2N IP door stations. One session per intercom.

Python owns a renewable event channel, reconciles active call sessions and
I/O by the device's identifiers, and handles binary JPEGs and multipart
display images. Only the intercom reports door state. Operating a switch
never implies that somebody moved the door.
"""

import asyncio
import re
from contextlib import suppress
from typing import ClassVar
from urllib.parse import urlencode
from uuid import UUID

import httpx
from openavc.drivers.base import (
    BaseDriver,
    CommandParamError,
    CommandRefusedError,
    ConnectionFaultError,
)
from openavc.drivers.command_files import CommandFile, DeviceFile

_MODELS = ("IP Verso 2.0", "IP Force 2.0", "IP Style")
_SWITCH = {
    "trigger_switch": "trigger", "activate_switch": "on", "deactivate_switch": "off",
    "lock_switch": "lock", "unlock_switch": "unlock", "hold_switch": "hold", "release_switch": "release",
}
_READINGS = {
    "switch": ("switch/status", "switches"), "io": ("io/status", "ports"),
    "call": ("call/status", "sessions"), "account": ("phone/status", "accounts"),
    "access": ("accesspoint/blocking/status", "accessPoints"),
}
_CAPS = {"switch": ("switch/caps", "switches"), "io": ("io/caps", "ports"),
         "camera": ("camera/caps", "sources"), "display": ("display/caps", "displays")}
_EVENT_REFRESH = {
    "InputChanged": "io", "OutputChanged": "io", "SwitchStateChanged": "switch",
    "CallStateChanged": "call", "CallSessionStateChanged": "call", "RegistrationStateChanged": "account",
}
_ALARMS = {"TamperSwitchActivated": "tamper", "DoorOpenTooLong": "door_open_too_long",
           "UnauthorizedDoorOpen": "forced_door", "MotionDetected": "motion", "NoiseDetected": "noise"}
_EVENTS = {*_EVENT_REFRESH, *_ALARMS, "AudioLoopTest", "DoorStateChanged"}
_UNKNOWN = {**dict.fromkeys(_ALARMS.values()), "door_state": "unknown", "audio_test": ""}
_NO_CALL = {"call_count": None, "incoming": None, "outgoing": None, "ringing": None, "in_call": None,
            "call_state": "unknown", "peer": "", "session_id": None}
_NO_VIDEO = {"snapshot_url": "", "preview_url": "", "preview_format": "", "resolutions": ""}
_ERRORS = {1: "Unsupported function", 2: "Unknown API path", 3: "Unsupported method",
           4: "Enable this service in HTTP API", 7: "Use HTTPS", 8: "Check the authentication method",
           9: "Check the HTTP API username and password", 10: "Check HTTP API account privileges",
           11: "Missing parameter", 12: "Invalid parameter", 14: "Action failed or switch unavailable", 15: "No data available",
           18: "The intercom cannot do that now"}


class Refusal(CommandRefusedError):
    def __init__(self, service, code):
        self.code = code
        super().__init__(f"{service} — {_ERRORS.get(code, 'Intercom refused the request')} ({code}).")


def _require(value, shape=dict):
    if not isinstance(value, shape):
        raise ConnectionError(f"Invalid {shape.__name__} in the intercom reply.")
    return value


def _records(value):
    return [_require(row) for row in _require(value, list)]


def _decode(response, service, write=False):
    refused = {401: 9, 403: 10, 404: 2}.get(response.status_code)
    if refused:
        raise Refusal(service, refused)
    if response.status_code != 200:
        raise ConnectionError(f"{service} returned HTTP {response.status_code}.")
    try:
        data = response.json()
    except ValueError as exc:
        raise ConnectionError(f"{service} did not return JSON.") from exc
    # Call status examples include both a session array and a wrapped object.
    if isinstance(data, list):
        data = {"success": True, "result": data}
    return _result(_require(data), service, write)


def _result(data, service, write):
    if data.get("success") is False:
        raise Refusal(service, _require(data.get("error")).get("code"))
    if data.get("success") is not True:
        raise ConnectionError(f"Missing success flag from {service}.")
    result = data.get("result", {} if write else None)
    if service == "call/status" and isinstance(result, list):
        return {"sessions": result}
    return _require(result)


async def _exchange(client, method, service, **kwargs):
    try:
        return await client.request(method, "/api/" + service, **kwargs)
    except httpx.HTTPError as exc:
        raise ConnectionError(f"No reply from {service}. Check the address, port and TLS settings.") from exc


async def _read(client, service, **params):
    return _decode(await _exchange(client, "GET", service, params=params), service)


def _identity(info):
    variant = str(info.get("variant", "")).strip()
    name = re.sub(r"^2N[®]?\s+", "", variant, flags=re.IGNORECASE)
    model = next((x for x in _MODELS if x.lower() == name.lower()), None)
    if model is None:
        raise ConnectionFaultError("Expected a 2N IP Verso 2.0, IP Force 2.0 or IP Style.", code="invalid_config")
    return {"model": model, "device_name": info.get("deviceName"), "serial_number": info.get("serialNumber"),
            "firmware_version": info.get("swVersion"), "hardware_version": info.get("hwVersion"),
            "mac_address": info.get("macAddr")}


def _number(raw, low=0, high=4294967295):
    if not str(raw).isdigit() or not low <= int(raw) <= high:
        raise ValueError(f"Expected an integer between {low} and {high}.")
    return int(raw)


def _index(rows, key):
    result = {}
    for row in _records(rows):
        value = str(row[key])
        if key in ("session", "switch", "account", "id"):
            value = str(_number(value))
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", value) or value in result:
            raise ConnectionError(f"Missing, invalid or repeated {key} in the intercom reply.")
        result[value] = row
    return result


def _text(params, key):
    value = params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise CommandParamError(f"Enter a value for {key}.")
    return value.strip()


def _uuid(value):
    try:
        return str(UUID(value.strip()))
    except ValueError as exc:
        raise CommandParamError("Enter a valid 2N user UUID.") from exc


def _size(row):
    return f"{_number(row['width'], 1, 16384)}x{_number(row['height'], 1, 16384)}"


def _frame(size, source):
    width, height = size.split("x")
    return {"width": width, "height": height, "source": source}


def _video(base, sources, sizes):
    if not sources or not sizes:
        return _NO_VIDEO
    source = "internal" if "internal" in sources else next(iter(sources))
    size = "640x480" if "640x480" in sizes else sizes[-1]
    url = base + "/api/camera/snapshot?" + urlencode(_frame(size, source))
    return {"snapshot_url": url, "preview_url": url + "&fps=5", "preview_format": "mjpeg",
            "resolutions": ", ".join(sizes)}


def _call(row):
    legs = _records(row.get("calls", []))
    peers = ", ".join(str(leg["peer"]) for leg in legs if leg.get("peer"))
    return {"direction": row["direction"], "state": row["state"],
            "peer": peers or row.get("peer", ""), "destinations": len(legs)}


def _call_summary(calls):
    rows = list(calls.values())
    states = {r["state"] for r in rows}
    directions = {r["direction"] for r in rows}
    selected = next(iter(calls)) if len(rows) == 1 else None
    state = rows[0]["state"] if selected else ("multiple" if rows else "idle")
    return {"call_count": len(rows), "incoming": "incoming" in directions, "outgoing": "outgoing" in directions,
            "ringing": "ringing" in states, "in_call": "connected" in states,
            "call_state": state, "session_id": int(selected) if selected else None,
            "peer": ", ".join(r["peer"] for r in rows if r.get("peer"))}


def _switch(row, caps):
    return {"enabled": caps.get("enabled"), "mode": caps.get("mode"), "switch_type": caps.get("type"),
            "duration": caps.get("switchOnDuration"), "active": row.get("active"),
            "locked": row.get("locked"), "held": row.get("held"), "hold_timeout": row.get("holdTimeout")}


def _account(row):
    return {"number": row.get("sipNumber"), "enabled": row.get("enabled"),
            "kind": row.get("accountType"), "registered": row.get("registered"),
            "registration_enabled": row.get("registrationEnabled")}


def _ports(rows, caps, direction):
    ports = _index(rows, "port")
    return {key: {"active": {0: False, 1: True}.get(ports.get(key, {}).get("state"))}
            for key, cap in caps.items() if cap.get("type") == direction}


def _entries(kind, rows, caps):
    if kind == "switch":
        states = _index(rows, "switch")
        return {key: _switch(states.get(key, {}), cap) for key, cap in caps.items() if cap.get("enabled")}
    if kind == "call":
        return {key: _call(row) for key, row in _index(rows, "session").items()}
    if kind == "account":
        return {key: _account(row) for key, row in _index(rows, "account").items()}
    return {key: {"blocked": row["blocked"]} for key, row in _index(rows, "id").items() if key in ("0", "1")}


def _label(kind, key):
    if kind == "access":
        return {"0": "Entry", "1": "Exit"}[key]
    if kind in ("input", "output", "display", "camera"):
        return key
    return f"{kind.title()} {key}"


def _event_value(name, params):
    if name == "DoorStateChanged":
        state = params.get("state")
        return {"door_state": state if state in ("opened", "closed") else "unknown"}
    if name == "AudioLoopTest":
        return {"audio_test": params.get("result", "")}
    if name in _ALARMS:
        return {_ALARMS[name]: {"in": True, "out": False}.get(params.get("state"))}
    return {}


def _fault(errors):
    code = "auth_failed" if any(e.code in (8, 9) for e in errors) else "invalid_config"
    return ConnectionFaultError(str(errors[0]) + " Check the HTTP API services and monitoring rights.", code=code)


class TwoNIntercomDriver(BaseDriver):
    DRIVER_INFO: ClassVar[dict] = {
        "id": "2n_ip_intercom", "name": "2N IP Intercom", "manufacturer": "2N",
        "category": "utility", "version": "1.0.0", "author": "OpenAVC",
        "description": "Monitor doors, calls and SIP registration. Control switches, outputs and calls, view the entrance camera and show images on supported displays.",
        "transport": "http", "ports": [443, 80], "protocols": ["http", "https"],
        "source_url": "https://wiki.2n.com/download/attachments/123498082/2N_IP_HTTP_API_manual_EN_3.3.pdf",
        "min_platform_version": "0.37.2", "verified": False, "simulated": True,
        "tags": ["intercom", "door", "sip", "camera", "access-control", "relay"],
        "compatible_models": [
            {"manufacturer": "2N", "models": ["IP Verso 2.0"], "confidence": "untested",
             "notes": "Camera, display and I/O availability depend on the fitted modules."},
            {"manufacturer": "2N", "models": ["IP Force 2.0"], "confidence": "untested",
             "notes": "Camera and I/O availability depend on the variant."},
            {"manufacturer": "2N", "models": ["IP Style"], "confidence": "untested",
             "notes": "Display images and FlexiLayout layers depend on firmware and display configuration."},
        ],
        "discovery": {
            "manufacturer_alias": ["2N", "2N TELEKOMUNIKACE a.s."],
            "tcp_probe": {
                "port": 443, "tls": True, "timeout_ms": 3000,
                "send_ascii": "GET /api/system/info HTTP/1.1\r\nHost: intercom\r\nConnection: close\r\n\r\n",
                "expect_regex": r'"variant"\s*:\s*"2N IP (?:Verso 2\.0|Force 2\.0|Style)"',
                "extract_manufacturer": "2N",
                "extract": {
                    "model": {"regex": r'"variant"\s*:\s*"2N ([^"]+)"', "group": 1},
                    "serial_number": {"regex": r'"serialNumber"\s*:\s*"([^"]+)"', "group": 1},
                    "firmware": {"regex": r'"swVersion"\s*:\s*"([^"]+)"', "group": 1},
                },
            },
        },
        "default_config": {"host": "", "port": 443, "ssl": True, "verify_ssl": False,
                           "auth_type": "digest", "username": "", "password": "",
                           "events": True, "poll_interval": 15},
        "config_schema": {
            "host": {"type": "string", "required": True, "label": "Intercom Address"},
            "port": {"type": "integer", "default": 443, "min": 1, "max": 65535, "label": "Port"},
            "ssl": {"type": "boolean", "default": True, "label": "Use HTTPS"},
            "verify_ssl": {"type": "boolean", "default": False, "label": "Verify TLS Certificate",
                "help": "Turn on when OpenAVC trusts the intercom certificate. Off allows a self-signed certificate."},
            "auth_type": {"type": "enum", "label": "HTTP API Authentication", "values": ["digest", "basic", "none"],
                "default": "digest", "help": "Match the authentication configured on the intercom. Use Basic only with HTTPS."},
            "username": {"type": "string", "label": "HTTP API Username"},
            "password": {"type": "string", "label": "HTTP API Password", "secret": True},
            "events": {"type": "boolean", "default": True, "label": "Listen for Events",
                "help": "Enable Logging on the intercom for door, alarm and immediate call feedback."},
            "poll_interval": {"type": "integer", "default": 15, "min": 1, "label": "Status Interval (s)"},
        },
        "help": {
            "overview": "Control the door station directly. Call commands operate the intercom. Use a SIP phone or answering unit for conversation. Switch activity and physical door position have separate readings.",
            "setup": "In the intercom web interface open Integration or Services, then HTTP API. Enable the services you need. Create an API account with monitoring rights and grant control only where needed. Match the authentication method for those services. Run Check Intercom Access. Refresh after changing modules or rights.",
            "connection": "Use HTTPS on port 443. A door contact and the Door State setting are needed for physical door events. Door readings stay unknown until the first event after connection. For video, use the camera account in Video Streams. The preview address contains no password. A successful switch command confirms the request, not passage through a door.",
        },
        "actions": [{"id": "check_access", "kind": "setup", "label": "Check Intercom Access",
                     "icon": "plug-zap", "availability": "always"}],
        "state_variables": {
            "model": {"type": "string", "label": "Model"},
            "device_name": {"type": "string", "label": "Intercom Name"},
            "serial_number": {"type": "string", "label": "Serial Number"},
            "firmware_version": {"type": "string", "label": "Firmware Version"},
            "hardware_version": {"type": "string", "label": "Hardware Version"},
            "mac_address": {"type": "string", "label": "MAC Address"},
            "available_services": {"type": "string", "label": "Readable Services"},
            "unavailable_services": {"type": "string", "label": "Unavailable Services"},
            "last_error": {"type": "string", "label": "Last Control Error"},
            "event_status": {"type": "string", "label": "Event Subscription", "cloud_priority": "high"},
            "event_error": {"type": "string", "label": "Event Error"},
            "event_types": {"type": "string", "label": "Subscribed Events"},
            "last_event": {"type": "string", "label": "Last Event"},
            "event_id": {"type": "integer", "label": "Event ID"},
            "event_time": {"type": "integer", "label": "Event Time (Unix)"},
            "door_state": {"type": "string", "label": "Door Position", "cloud_priority": "high"},
            "door_open_too_long": {"type": "boolean", "label": "Door Open Too Long", "cloud_priority": "high"},
            "forced_door": {"type": "boolean", "label": "Unauthorized Door Opening", "cloud_priority": "high"},
            "tamper": {"type": "boolean", "label": "Tamper Alarm", "cloud_priority": "high"},
            "motion": {"type": "boolean", "label": "Motion Detected"},
            "noise": {"type": "boolean", "label": "Noise Detected"},
            "audio_test": {"type": "string", "label": "Last Audio Test Result"},
            "call_count": {"type": "integer", "label": "Active Calls"},
            "incoming": {"type": "boolean", "label": "Incoming Call"},
            "outgoing": {"type": "boolean", "label": "Outgoing Call"},
            "ringing": {"type": "boolean", "label": "Ringing", "cloud_priority": "high"},
            "in_call": {"type": "boolean", "label": "Connected Call"},
            "call_state": {"type": "string", "label": "Call State"},
            "session_id": {"type": "integer", "label": "Current Session ID", "help": "Blank when zero or multiple sessions are active."},
            "peer": {"type": "string", "label": "Call Parties"},
            "snapshot_url": {"type": "string", "label": "Snapshot URL"},
            "preview_url": {"type": "string", "label": "Live Camera URL"},
            "preview_format": {"type": "string", "label": "Stream Format"},
            "resolutions": {"type": "string", "label": "Supported Snapshot Sizes"},
            "uptime": {"type": "integer", "label": "Uptime", "unit": "s"},
        },
        "child_entity_types": {
            "switch": {"label": "Switch", "label_plural": "Switches", "id_format": {"type": "string"},
                "summary_fields": ["mode", "active", "locked", "held"],
                "state_variables": {
                    "mode": {"type": "string", "label": "Switch Mode"},
                    "enabled": {"type": "boolean", "label": "Enabled"},
                    "switch_type": {"type": "string", "label": "Switch Type"},
                    "duration": {"type": "integer", "label": "Activation Time", "unit": "s"},
                    "active": {"type": "boolean", "label": "Active", "cloud_priority": "high"},
                    "locked": {"type": "boolean", "label": "Operation Locked"},
                    "held": {"type": "boolean", "label": "Held Active"},
                    "hold_timeout": {"type": "integer", "label": "Hold Timeout", "unit": "s"},
                }},
            "input": {"label": "Input", "label_plural": "Inputs", "id_format": {"type": "string"},
                "summary_fields": ["active"], "state_variables": {"active": {"type": "boolean", "label": "Active"}}},
            "output": {"label": "Output", "label_plural": "Outputs", "id_format": {"type": "string"},
                "summary_fields": ["active"], "state_variables": {"active": {"type": "boolean", "label": "Active"}}},
            "access": {"label": "Access Point", "label_plural": "Access Points", "id_format": {"type": "string"},
                "summary_fields": ["blocked"], "state_variables": {"blocked": {"type": "boolean", "label": "Access Blocked"}}},
            "call": {"label": "Call", "label_plural": "Calls", "id_format": {"type": "string"},
                "summary_fields": ["direction", "state", "peer"],
                "state_variables": {
                    "direction": {"type": "string", "label": "Direction"},
                    "state": {"type": "string", "label": "Call State"},
                    "peer": {"type": "string", "label": "Call Parties"},
                    "destinations": {"type": "integer", "label": "Call Legs"},
                }},
            "account": {"label": "Account", "label_plural": "SIP Accounts", "id_format": {"type": "string"},
                "summary_fields": ["number", "registered"],
                "state_variables": {
                    "number": {"type": "string", "label": "SIP Number"},
                    "kind": {"type": "string", "label": "Account Type"},
                    "enabled": {"type": "boolean", "label": "Enabled"},
                    "registration_enabled": {"type": "boolean", "label": "Registration Enabled"},
                    "registered": {"type": "boolean", "label": "Registered", "cloud_priority": "high"},
                }},
            "camera": {"label": "Camera", "label_plural": "Cameras", "id_format": {"type": "string"},
                "summary_fields": ["source"], "state_variables": {
                    "source": {"type": "string", "label": "Source"},
                    "snapshot_url": {"type": "string", "label": "Snapshot URL"},
                    "preview_url": {"type": "string", "label": "Live Camera URL"},
                    "preview_format": {"type": "string", "label": "Stream Format"},
                }},
            "display": {"label": "Display", "label_plural": "Displays", "id_format": {"type": "string"},
                "summary_fields": ["resolution"], "state_variables": {"resolution": {"type": "string", "label": "Resolution"}}},
        },
        "commands": {
            "refresh": {
                "label": "Refresh Intercom",
                "help": "Check services, connected modules, active calls and current switch states.",
                "params": {},
                "query_for": "model",
            },
            "refresh_calls": {
                "label": "Refresh Calls",
                "help": "Read all active calls, including simultaneous ringing destinations.",
                "params": {},
                "query_for": "call_state",
            },
            "trigger_switch": {
                "label": "Trigger Switch",
                "help": "Pulse a timed switch for its configured duration or toggle a latching switch.",
                "params": {"switch": {"type": "child_id", "child_type": "switch", "label": "Switch", "required": True}},
                "confirm": "Trigger Switch? This can change door access.",
            },
            "activate_switch": {
                "label": "Activate Switch",
                "help": "Request activation of the selected switch.",
                "params": {"switch": {"type": "child_id", "child_type": "switch", "label": "Switch", "required": True}},
                "confirm": "Activate Switch? This can change door access.",
            },
            "deactivate_switch": {
                "label": "Deactivate Switch",
                "help": "Request deactivation of the selected switch.",
                "params": {"switch": {"type": "child_id", "child_type": "switch", "label": "Switch", "required": True}},
                "confirm": "Deactivate Switch? This can change door access.",
            },
            "lock_switch": {
                "label": "Lock Switch Operation",
                "help": "Force the switch inactive and prevent operation. A lock overrides a hold.",
                "params": {"switch": {"type": "child_id", "child_type": "switch", "label": "Switch", "required": True}},
                "confirm": "Lock Switch Operation? This can change door access.",
                "sets": {"locked": True},
            },
            "unlock_switch": {
                "label": "Restore Switch Operation",
                "help": "Remove the lock on the switch. An existing hold may then activate it.",
                "params": {"switch": {"type": "child_id", "child_type": "switch", "label": "Switch", "required": True}},
                "confirm": "Restore Switch Operation? This can change door access.",
                "sets": {"locked": False},
            },
            "hold_switch": {
                "label": "Hold Switch Active",
                "help": "Hold the switch until the timer expires or the hold is released. A lock overrides a hold.",
                "params": {"switch": {"type": "child_id", "child_type": "switch", "label": "Switch", "required": True}, "timeout": {"type": "integer", "label": "Hold Time (s)", "min": 1, "max": 86400, "default": 30}},
                "confirm": "Hold Switch Active? This can change door access.",
                "sets": {"held": True},
            },
            "release_switch": {
                "label": "Release Switch Hold",
                "help": "End the hold and return the switch to normal operation.",
                "params": {"switch": {"type": "child_id", "child_type": "switch", "label": "Switch", "required": True}},
                "confirm": "Release Switch Hold? This can change door access.",
                "sets": {"held": False},
            },
            "output_on": {
                "label": "Turn Output On",
                "help": "Set the selected physical output and read the circuit state back.",
                "params": {"output": {"type": "child_id", "child_type": "output", "label": "Output", "required": True}},
                "confirm": "Change this output? It may operate a door or another connected device.",
                "sets": {"active": True},
            },
            "block_access": {
                "label": "Block Access",
                "help": "Block the selected access point.",
                "params": {"access": {"type": "child_id", "child_type": "access", "label": "Access Point", "required": True}},
                "confirm": "Block access at this entry or exit?",
                "sets": {"blocked": True},
            },
            "output_off": {
                "label": "Turn Output Off",
                "help": "Set the selected physical output and read the circuit state back.",
                "params": {"output": {"type": "child_id", "child_type": "output", "label": "Output", "required": True}},
                "confirm": "Change this output? It may operate a door or another connected device.",
                "sets": {"active": False},
            },
            "unblock_access": {
                "label": "Restore Access",
                "help": "Remove access blocking at the selected access point.",
                "params": {"access": {"type": "child_id", "child_type": "access", "label": "Access Point", "required": True}},
                "confirm": "Restore access at this entry or exit?",
                "sets": {"blocked": False},
            },
            "grant_access": {
                "label": "Request Access for User",
                "help": "Ask the intercom to check this user’s access rights and operate the configured door switch. Requires firmware 2.49 or later.",
                "params": {"access": {"type": "child_id", "child_type": "access", "label": "Access Point", "required": True}, "user": {"type": "string", "label": "2N User UUID", "required": True}},
                "confirm": "Request access for this user? The door may unlock.",
            },
            "dial": {
                "label": "Dial Number or SIP Address",
                "help": "Place a call from the intercom. The intercom returns a session ID.",
                "params": {"number": {"type": "string", "label": "Number or SIP Address", "required": True}},
                "confirm": "Place this call from the intercom?",
            },
            "dial_users": {
                "label": "Call Directory Users",
                "help": "Call one or more directory users by UUID. Separate multiple IDs with commas.",
                "params": {"users": {"type": "string", "label": "2N User UUIDs", "required": True}},
                "confirm": "Call these users from the intercom?",
            },
            "answer_ringing": {
                "label": "Answer Ringing Call",
                "help": "Answer the only incoming ringing call. If several are ringing, choose a session with Answer Call.",
                "params": {}, "confirm": "Answer at the intercom and connect its audio?",
            },
            "end_current": {
                "label": "End Current Call",
                "help": "End the only active call. If several calls are active, use End Call and select a session.",
                "params": {}, "confirm": "End the current intercom call?",
            },
            "answer": {
                "label": "Answer Call",
                "help": "Answer the selected incoming call at the intercom. Only a ringing incoming call can be answered.",
                "params": {"call": {"type": "child_id", "child_type": "call", "label": "Ringing Call", "required": True}},
                "confirm": "Answer at the intercom and connect its audio?",
            },
            "hang_up": {
                "label": "End Call",
                "help": "End the selected session. Use rejected or busy to decline a ringing call.",
                "params": {"call": {"type": "child_id", "child_type": "call", "label": "Active Call", "required": True}, "reason": {"type": "enum", "label": "End Reason", "values": ["normal", "rejected", "busy"], "default": "normal"}},
                "confirm": "End this call?",
            },
            "snapshot": {
                "label": "Download Camera Snapshot",
                "help": "Download one JPEG. Leave the size blank for an automatic choice or enter a reported size such as 640x480. Earlier frames require camera memory.",
                "params": {"camera": {"type": "child_id", "child_type": "camera", "label": "Source", "required": True}, "size": {"type": "string", "label": "Size (width x height)", "default": ""}, "seconds_ago": {"type": "integer", "label": "Seconds Ago", "min": 0, "max": 30, "default": 0}},
                "returns_file": True,
            },
            "show_image": {
                "label": "Show Display Image",
                "help": "Show a baseline JPEG or PNG at the display’s reported resolution. Use zero seconds to keep it visible. Additional layers require IP Style with FlexiLayout.",
                "params": {"display": {"type": "child_id", "child_type": "display", "label": "Display", "required": True}, "image": {"type": "file", "label": "JPEG or PNG", "required": True, "max_bytes": 4194304}, "seconds": {"type": "integer", "label": "Display Time (s)", "min": 0, "max": 86400, "default": 15}, "layer": {"type": "enum", "label": "Display Layer", "values": ["top", "popup", "main", "default"], "default": "top"}},
                "confirm": "Replace the image on the selected display?",
            },
            "clear_image": {
                "label": "Clear Display Image",
                "help": "Remove an uploaded image. Use the top layer on a Verso display.",
                "params": {"display": {"type": "child_id", "child_type": "display", "label": "Display", "required": True}, "layer": {"type": "enum", "label": "Display Layer", "values": ["top", "popup", "main", "default"], "default": "top"}},
                "confirm": "Remove this image from the intercom display?",
            },
            "automation": {
                "label": "Run Intercom Automation",
                "help": "Run the configured HTTP trigger by name. The intercom determines its actions.",
                "params": {"trigger": {"type": "string", "label": "Trigger ID", "required": True}},
                "confirm": "Run this automation? It may operate a door or other equipment.",
            },
            "audio_test": {
                "label": "Test Microphone and Speaker",
                "help": "Start the intercom audio loop test. The result arrives as a live event when Logging is enabled.",
                "params": {},
                "confirm": "Play the intercom audio test now?",
            },
            "restart": {
                "label": "Restart Intercom",
                "help": "Request an intercom restart. Calls and door station services will be interrupted.",
                "params": {},
                "confirm": "Restart this intercom and interrupt service?",
                "restarts_device_for": 120,
            },
        },
        "quick_actions": ["refresh", "refresh_calls"],
    }

    def __init__(self, device_id, config, state, events):
        super().__init__(device_id, {**self.DRIVER_INFO["default_config"], **config}, state, events)
        self._client = None
        self._listener = None
        self._lock = asyncio.Lock()
        self._caps = {}
        self._available = set()
        self._issues = {}
        self._sizes = []
        self._version = ()
        self._identity = {}
        self._has_layers = False
        self._ticks = 0
        self._base = ""

    def _address(self):
        host = str(self.config.get("host") or "").strip()
        if not host or re.search(r"[/@?#\\\s]", host):
            raise ConnectionFaultError("Enter the intercom address without a path or login.", code="invalid_config")
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        scheme = "https" if self.config["ssl"] else "http"
        return f"{scheme}://{host}:{self.config['port']}"

    def _session(self, timeout=6):
        kind = self.config["auth_type"]
        user, password = self.config["username"], self.config["password"]
        auth = None
        if kind != "none":
            if not user or not password:
                raise ConnectionFaultError("Enter the HTTP API username and password.", code="auth_failed")
            factory = {"basic": httpx.BasicAuth, "digest": httpx.DigestAuth}.get(kind)
            if not factory:
                raise ConnectionFaultError("Choose Digest, Basic or None.", code="invalid_config")
            auth = factory(user, password)
        return httpx.AsyncClient(base_url=self._address(), auth=auth, trust_env=False,
                                 verify=self.config["verify_ssl"], timeout=httpx.Timeout(timeout, connect=4))

    async def _create_transport(self, transport_type):
        self._base = self._address()
        if not await self._verify_reachable(self.config["host"], self.config["port"]):
            raise ConnectionError("The intercom is not responding. Check its address and port.")
        self._client = self._session()

    def _link_alive(self):
        return self._client is not None

    async def _liveness_probe(self):
        if not self._lock.locked():
            async with self._lock:
                await _read(self._client, "system/info")

    async def _identify(self):
        info = _identity(await _read(self._client, "system/info"))
        if self._identity and any(self._identity[k] != info[k] for k in ("model", "serial_number")):
            raise ConnectionError("The intercom changed. Check its address before reconnecting.")
        self._identity = info
        match = re.match(r"(\d+)\.(\d+)", str(info["firmware_version"]))
        self._version = tuple(map(int, match.groups())) if match else ()
        self._has_layers = info["model"] == "IP Style" and self._version >= (2, 47)
        self.set_states(info)

    async def _post_connect(self):
        await self._refresh(True)

    async def _initial_sync(self):
        self.set_state("last_error", "")
        self.set_states({**_UNKNOWN, "event_status": "starting" if self.config["events"] else "disabled",
                         "event_error": "", "event_types": ""})
        if self.config["events"]:
            self._listener = asyncio.create_task(self._events())

    async def _close_session(self):
        await self._stop_push()
        client, self._client = self._client, None
        if client:
            await client.aclose()
        self._identity.clear()
        self._issues.clear()
        self._caps.clear()
        self._sizes = []
        self._forget_readings()
        self.set_states({"available_services": "", "unavailable_services": "", "event_status": "offline",
                         "event_types": "", "event_error": "", **_UNKNOWN})

    async def run_setup_action(self, action_id, params, progress):
        if action_id != "check_access":
            raise ValueError("Choose Check Intercom Access.")
        await progress("Reading the intercom model…", 10)
        try:
            async with self._session() as client:
                model = _identity(await _read(client, "system/info"))["model"]
                await progress("Checking HTTP API services without operating the door…", 30)
                message = await self._check_services(client)
        except (ConnectionError, ConnectionFaultError, Refusal, ValueError) as exc:
            return {"success": False, "message": str(exc)}
        await progress("Service check complete.", 100)
        return {"success": True, "message": f"2N {model}. {message}"}

    async def _check_services(self, client):
        checks = {"Switches": "switch/caps", "I/O": "io/caps", "Calls": "call/status", "SIP": "phone/status",
                  "Camera": "camera/caps", "Display": "display/caps", "Access": "accesspoint/blocking/status",
                  "System": "system/status"}
        passed, failed = [], []
        for label, path in checks.items():
            try:
                await _read(client, path)
                passed.append(label)
            except Refusal as exc:
                failed.append(exc)
        if not passed:
            raise _fault(failed)
        message = "Readable services include " + ", ".join(passed) + "."
        if failed:
            message += " " + " ".join(map(str, failed))
        return message + " Control rights were not tested."

    def _sync(self, kind, entries):
        for key, values in entries.items():
            self.register_child(kind, key, initial_state={"label": _label(kind, key), **values})
            self.set_child_state_batch(kind, key, values)
        for key in set(self.list_children(kind)) - entries.keys():
            self.deregister_child(kind, key)

    def _forget_readings(self):
        for kind in self.DRIVER_INFO["child_entity_types"]:
            self._sync(kind, {})
        self._available.clear()
        self.set_states({**_NO_CALL, **_NO_VIDEO, **_UNKNOWN, "uptime": None, "available_services": ""})

    def _unavailable(self, service, error):
        self._issues[service] = error
        self._available.discard(service)
        if service == "system":
            self.set_state("uptime", None)
            return
        if service == "io":
            self._sync("input", {})
            self._sync("output", {})
            return
        self._sync(service, {})
        if service == "call":
            self.set_states(_NO_CALL)
        if service == "camera":
            self._sizes = []
            self.set_states(_NO_VIDEO)

    def _report(self):
        self.set_states({"available_services": ", ".join(sorted(self._available)),
                         "unavailable_services": " ".join(map(str, self._issues.values()))})
        base = type(self).DRIVER_INFO
        commands = dict(base["commands"])
        groups = {
            "switch": tuple(_SWITCH), "output": ("output_on", "output_off"), "camera": ("snapshot",),
            "display": ("show_image", "clear_image"), "access": ("block_access", "unblock_access", "grant_access"),
        }
        hidden = set()
        for kind, names in groups.items():
            if not self.list_children(kind):
                hidden.update(names)
        if "call" not in self._available:
            hidden.update(("refresh_calls", "dial", "dial_users", "answer", "hang_up", "answer_ringing", "end_current"))
        for name in hidden:
            commands.pop(name)
        self._firmware_commands(commands)
        self.DRIVER_INFO = {**base, "commands": commands,
                            "quick_actions": [name for name in base["quick_actions"] if name in commands]}

    def _firmware_commands(self, commands):
        # Before 2.49 remote grants always target Switch 1, even when the
        # installer assigned another switch to the door.
        if self._version < (2, 49):
            commands.pop("grant_access", None)
        if self._version < (2, 36):
            commands.pop("hold_switch", None)
        if self._version < (2, 35):
            commands.pop("dial_users", None)
        if not self._has_layers:
            for name in ("show_image", "clear_image"):
                if name in commands:
                    params = dict(commands[name]["params"])
                    params.pop("layer")
                    commands[name] = {**commands[name], "params": params}

    async def _capabilities(self, kind):
        path, key = _CAPS[kind]
        data = await _read(self._client, path)
        rows = data.get(key)
        if kind == "camera":
            sizes = {_size(row) for row in _records(data.get("jpegResolution"))}
            self._cameras(_index(rows, "source"), sorted(sizes, key=lambda s: int(s.split("x")[0])))
        elif kind == "display":
            panels = _index(rows, "display")
            self._sync("display", {k: {"resolution": _size(p["resolution"])} for k, p in panels.items()})
        else:
            self._caps[kind] = _index(rows, "switch" if kind == "switch" else "port")

    def _cameras(self, sources, sizes):
        self._sizes = sizes
        entries = {}
        for key in sources:
            if sizes and key in ("internal", "external"):
                values = _video(self._base, [key], sizes)
                values.pop("resolutions")
                entries[key] = {"source": key, **values}
        self._sync("camera", entries)
        self.set_states(_video(self._base, entries, sizes))

    async def _status(self, kind):
        if kind == "system":
            self.set_state("uptime", (await _read(self._client, "system/status"))["upTime"])
            return
        path, field = _READINGS[kind]
        rows = (await _read(self._client, path)).get(field)
        caps = self._caps.get(kind, {})
        if kind == "io":
            for direction in ("input", "output"):
                self._sync(direction, _ports(rows, caps, direction))
            return
        entries = _entries(kind, rows, caps)
        if kind == "call":
            self.set_states(_call_summary(entries))
        self._sync(kind, entries)

    async def _read_group(self, kind, discover=False):
        try:
            if discover and kind in _CAPS:
                await self._capabilities(kind)
            if kind in _READINGS or kind == "system":
                await self._status(kind)
        except Refusal as exc:
            self._unavailable(kind, exc)
            return
        except (ConnectionError, KeyError, TypeError, ValueError) as exc:
            self._unavailable(kind, Refusal(kind, "incomplete reply"))
            raise ConnectionError(f"Could not read {kind} status. {exc}") from exc
        self._available.add(kind)
        self._issues.pop(kind, None)

    async def _refresh(self, full):
        try:
            await self._identify()
            groups = ("switch", "io", "call", "account", "access", "camera", "display", "system")
            for kind in groups if full else sorted(self._available):
                await self._read_group(kind, discover=full)
            self._report()
            if not self._available:
                raise _fault(list(self._issues.values()))
        except Refusal as exc:
            self._forget_readings()
            raise _fault([exc]) from exc
        except (ConnectionError, ConnectionFaultError):
            self._forget_readings()
            raise

    async def poll(self):
        async with self._lock:
            self._ticks += 1
            await self._refresh(not self._available or self._ticks % 4 == 0)

    async def refresh_children(self):
        async with self._lock:
            await self._refresh(True)
            return {kind: len(self.list_children(kind)) for kind in self.DRIVER_INFO["child_entity_types"]}

    async def _stop_push(self):
        await super()._stop_push()
        task, self._listener = self._listener, None
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _events(self):
        # A long poll must never queue a door or call command behind it.
        async with self._session(timeout=22) as client:
            while True:
                try:
                    await self._listen(client)
                except (Refusal, ConnectionError, ValueError, KeyError, TypeError) as exc:
                    self.set_states({**_UNKNOWN, "event_status": "retrying", "event_types": "", "event_error": str(exc)})
                    await asyncio.sleep(10)

    async def _listen(self, client):
        names = _require((await _read(client, "log/caps")).get("events"), list)
        selected = sorted(_EVENTS.intersection(names))
        if not selected:
            raise ConnectionError("No supported events. Check Logging and the account’s monitoring rights.")
        channel = await _read(client, "log/subscribe", include="new", duration=90, filter=",".join(selected))
        token = _number(channel["id"])
        try:
            self.set_states({"event_status": "listening", "event_types": ", ".join(selected), "event_error": ""})
            await self._pull(client, token)
        finally:
            with suppress(Refusal, ConnectionError, TimeoutError):
                await asyncio.wait_for(_read(client, "log/unsubscribe", id=token), timeout=2)

    async def _pull(self, client, token):
        while True:
            result = await _read(client, "log/pull", id=token, timeout=15)
            rows = _records(result.get("events"))
            refresh = set()
            for row in rows:
                self._event(row)
                if row["event"] in _EVENT_REFRESH:
                    refresh.add(_EVENT_REFRESH[row["event"]])
            if refresh:
                await self._follow_up(refresh)
            if not rows:
                await asyncio.sleep(.15)

    def _event(self, row):
        name = row["event"]
        if name not in _EVENTS:
            return
        values = _event_value(name, _require(row.get("params", {})))
        self.set_states({**values, "last_event": name, "event_id": row["id"], "event_time": row.get("utcTime")})

    async def _follow_up(self, kinds):
        async with self._lock:
            for kind in sorted(kinds & self._available):
                await self._read_group(kind)
            self._report()

    async def send_command(self, command, params=None):
        if not self.connected:
            raise CommandRefusedError("The intercom is offline.")
        async with self._lock:
            try:
                result = await self._command(command, params or {})
            except (ConnectionError, CommandRefusedError, ValueError) as exc:
                self.set_state("last_error", str(exc))
                raise
            self.set_state("last_error", "")
            return result

    async def _command(self, command, params):
        if command not in self.DRIVER_INFO["commands"]:
            raise CommandRefusedError("This function is unavailable. Refresh the intercom and check API rights.")
        if command == "refresh":
            return await self._refresh(True)
        await self._identify()
        if command in _SWITCH:
            return await self._operate_switch(command, params)
        if command == "refresh_calls":
            return await self._read_back("call")
        if command in ("answer", "hang_up", "dial", "dial_users", "answer_ringing", "end_current"):
            return await self._call_command(command, params)
        if command in ("grant_access", "block_access", "unblock_access"):
            return await self._access_command(command, params)
        return await self._other(command, params)

    async def _other(self, command, params):
        if command in ("output_on", "output_off"):
            return await self._output(command, params)
        if command in ("show_image", "clear_image"):
            return await self._display(command, params)
        if command == "snapshot":
            return await self._snapshot(params)
        if command == "automation":
            return await self._write("automation/trigger", params={"triggerId": _text(params, "trigger")})
        service = {"audio_test": "audio/test", "restart": "system/restart"}[command]
        return await self._write(service)

    def _target(self, kind, params):
        key = str(params.get(kind, ""))
        if key not in self.list_children(kind):
            raise CommandRefusedError(f"Select an available {kind}. Refresh if it is missing.")
        return key

    async def _write(self, service, method="POST", **kwargs):
        response = await _exchange(self._client, method, service, **kwargs)
        return _decode(response, service, write=True)

    async def _read_back(self, kind):
        try:
            await self._read_group(kind)
        finally:
            self._report()
        if kind in self._issues:
            raise self._issues[kind]

    async def _operate_switch(self, command, params):
        await self._read_group("switch", discover=True)
        key = self._target("switch", params)
        action = _SWITCH[command]
        data = {"switch": key, "action": action}
        if action == "hold":
            data["timeout"] = str(_number(params.get("timeout", 30), 1, 86400))
        await self._write("switch/ctrl", data=data)
        await self._read_back("switch")
        status = self.get_child_state("switch", key)
        expected = self.DRIVER_INFO["commands"][command].get("sets", {})
        for field, value in expected.items():
            self._check_value("switch", key, field, value)
        return status

    async def _output(self, command, params):
        key = self._target("output", params)
        active = command == "output_on"
        await self._write("io/ctrl", data={"port": key, "action": "on" if active else "off"})
        await self._read_back("io")
        self._check_value("output", key, "active", active)

    def _check_value(self, kind, key, prop, expected):
        if self.get_child_state(kind, key).get(prop) is not expected:
            raise CommandRefusedError(f"The intercom did not confirm the requested {kind} state.")

    async def _access_command(self, command, params):
        key = self._target("access", params)
        if command == "grant_access":
            if self._version < (2, 49):
                raise CommandRefusedError("Update the intercom to firmware 2.49 or later before granting access.")
            data = {"id": key, "user": _uuid(_text(params, "user"))}
            result = await self._write("accesspoint/grantaccess", params=data)
            if result.get("accessGranted") is not True:
                raise CommandRefusedError("Access was not granted. " + str(result.get("reason", "")))
            if "switch" in self._available:
                await self._read_back("switch")
            return result
        block = command == "block_access"
        await self._write("accesspoint/blocking/ctrl", params={"id": key, "action": "on" if block else "off"})
        await self._read_back("access")
        self._check_value("access", key, "blocked", block)

    async def _call_command(self, command, params):
        if command in ("dial", "dial_users"):
            data = _destinations(command, params)
            result = await self._write("call/dial", data=data)
            await self._read_back("call")
            return _number(result.get("session"))
        # A second call can arrive, or the first can end, while a picker is open.
        await self._read_back("call")
        key = self._session_target(command, params)
        if command in ("answer", "answer_ringing"):
            await self._answer(key)
        else:
            await self._end_call(key, params.get("reason", "normal"))
        await self._read_back("call")

    def _session_target(self, command, params):
        if command in ("answer", "hang_up"):
            return self._target("call", params)
        sessions = self.list_children("call")
        if command == "answer_ringing":
            sessions = [key for key in sessions if self._ringing(key)]
        if len(sessions) != 1:
            raise CommandRefusedError("Expected exactly one matching call. Refresh Calls and select a session.")
        return sessions[0]

    async def _answer(self, key):
        if not self._ringing(key):
            raise CommandRefusedError("Choose an incoming call that is ringing.")
        await self._write("call/answer", data={"session": key})

    async def _end_call(self, key, reason):
        if reason not in ("rejected", "busy", "normal"):
            raise CommandParamError("Choose normal, rejected or busy.")
        await self._write("call/hangup", data={"session": key, "reason": reason})

    def _ringing(self, key):
        call = self.get_child_state("call", key)
        return call.get("state") == "ringing" and call.get("direction") == "incoming"

    async def _snapshot(self, params):
        source = self._target("camera", params)
        size = str(params.get("size") or "").strip().lower().replace(" ", "")
        seconds = _number(params.get("seconds_ago", 0), 0, 30)
        request = _snapshot_params(self._sizes, size, source, seconds)
        response = await _exchange(self._client, "GET", "camera/snapshot", params=request)
        data = response.content
        jpeg = data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")
        if response.status_code != 200 or not jpeg:
            _decode(response, "camera/snapshot")
            raise CommandRefusedError("The camera did not return a JPEG.")
        return DeviceFile("2n-" + source + ".jpg", data, "image/jpeg")

    async def _display(self, command, params):
        key = self._target("display", params)
        query = self._display_target(key, params)
        if command == "clear_image":
            return await self._write("display/image", "DELETE", params=query)
        seconds = _number(params.get("seconds", 15), 0, 86400)
        if seconds:
            query["duration"] = seconds * 1000
        if self._identity["model"] == "IP Style":
            query.pop("display")
        resolution = self.get_child_state("display", key)["resolution"]
        image = await _image(params.get("image"), resolution)
        return await self._write("display/image", "PUT", params=query, files={"blob-image": image})

    def _display_target(self, key, params):
        query = {"display": key}
        layer = params.get("layer", "top")
        if self._has_layers:
            if layer not in ("top", "popup", "main", "default"):
                raise CommandParamError("Choose a supported display layer.")
            query["displayLayer"] = layer
        elif layer != "top":
            raise CommandRefusedError("Display layers require IP Style firmware 2.47 or later.")
        return query


def _destinations(command, params):
    if command == "dial":
        return {"number": _text(params, "number")}
    return {"users": ",".join(_uuid(value) for value in _text(params, "users").split(","))}


def _snapshot_params(sizes, size, source, seconds):
    if seconds:
        sizes = list(filter(_fits_memory, sizes))
    if not sizes:
        raise CommandRefusedError("No compatible size is available for this camera frame.")
    size = size or sizes[-1]
    if size not in sizes:
        raise CommandParamError("Choose one of the reported camera sizes. Earlier frames allow up to 1280x960.")
    result = _frame(size, source)
    if seconds:
        result["time"] = -seconds
    return result


def _fits_memory(size):
    width, height = map(int, size.split("x"))
    return width <= 1280 and height <= 960


async def _image(file, resolution):
    if not isinstance(file, CommandFile):
        raise CommandParamError("Choose a PNG or baseline JPEG image.")
    data = await file.read()
    if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
        width, height = int.from_bytes(data[16:20]), int.from_bytes(data[20:24])
        name, mime = "message.png", "image/png"
    else:
        width, height = _jpeg_size(data)
        name, mime = "message.jpg", "image/jpeg"
    if f"{width}x{height}" != resolution:
        raise CommandParamError(f"Choose an image at the display resolution of {resolution}.")
    return name, data, mime


def _jpeg_size(data):
    if data[:2] + data[-2:] != b"\xff\xd8\xff\xd9":
        raise CommandParamError("Choose a PNG or baseline JPEG.")
    pos = 2
    while pos + 9 < len(data):
        if data[pos] != 255:
            break
        marker = data[pos + 1]
        if marker == 192:
            return int.from_bytes(data[pos+7:pos+9]), int.from_bytes(data[pos+5:pos+7])
        if marker in (194, 218):
            break
        pos += 2 + int.from_bytes(data[pos+2:pos+4])
    raise CommandParamError("Choose a baseline JPEG. Progressive JPEGs are unsupported.")

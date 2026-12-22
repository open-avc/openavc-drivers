"""Yealink SmartVision 80 on the camera's own LAN address.

Python coordinates a password prompt or renewable HTTPS session, verifies
Socket echoes and manages independent stop timers for movement and zoom.
Both APIs are request/reply. Poll position and microphone mute, the two
readable values. A mode or preset acknowledgement is not state feedback.
"""

from __future__ import annotations

import asyncio
import json
import math
import re

import httpx
from openavc.drivers.base import BaseDriver, ConnectionFaultError

try:
    from openavc.drivers.base import CommandRefusedError
except ImportError:  # OpenAVC before 0.37.1
    CommandRefusedError = RuntimeError


class Refused(CommandRefusedError):
    """A reply that cannot supply the requested value."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


_ERRORS = {
    10002: "This device or mode does not support the operation.",
    10003: "Check the parameter values for this model.",
    10004: "The device is busy. Try again after the meeting.",
    10006: "SmartVision 80 denied permission.",
    10010: "SmartVision 80 has too many requests in progress.",
}
_LOGIN_ERROR = "Check the SmartVision 80 password. HTTPS uses the admin password. Socket uses the Central Control password."
_SESSION_ERRORS = (10008, 10009)
_PREFIX = "/centralcontrol/"
_AXES = {"x": "pan", "y": "tilt", "z": "zoom"}
_API = {
    "get_position": ("GET", "camera/position", "camera get position"),
    "get_mute": ("GET", "audio/mute", "audio get mic-mute"),
    "mute": ("POST", "audio/mute", "audio set mute"),
    "camera_move": ("POST", "camera/move", "camera move"),
    "camera_zoom": ("POST", "camera/zoom", "camera zoom"),
    "set_position": ("POST", "camera/position", "camera set position"),
    "recall_preset": ("POST", "camera/preset/recall", "camera recall preset"),
    "save_preset": ("POST", "camera/preset", "camera set preset"),
    "set_camera_mode": ("POST", "camera/ai-mode", "camera set ai-mode"),
}


def _text(value):
    return str(value or "").strip()


def _number(value):
    try:
        if not isinstance(value, bool) and math.isfinite(float(value)):
            return float(value)
    except (ValueError, TypeError, OverflowError):
        pass
    raise Refused("Enter a finite number.")


def _integer(value, low, high):
    number = _number(value)
    if not number.is_integer() or not low <= number <= high:
        raise Refused(f"Enter a whole number from {low} to {high}.")
    return int(number)


def _switch(value):
    word = str(value).strip().lower()
    if word in ("on", "true", "1"):
        return "on"
    if word in ("off", "false", "0"):
        return "off"
    raise Refused("Choose on or off.")


def _rejection(data, status):
    code = str(data.get("error-code", ""))
    number = int(code) if re.fullmatch(r"[0-9]{1,8}", code) else None
    reason = _ERRORS.get(number, "SmartVision 80 refused the request.")
    return Refused(f"{reason} (Code {number or status})", number)


def _check_api_error(body, status):
    # A permission denial must not turn into a second attempt at a write.
    for part in (body.get("data"), body):
        if isinstance(part, dict) and "error-code" in part:
            raise _rejection(part, status)


def _response_body(response):
    body = response.json_data
    if isinstance(body, dict):
        _check_api_error(body, response.status_code)
    if response.status_code == 401:
        raise Refused(_LOGIN_ERROR, 10009)
    if response.status_code == 403:
        raise Refused(_ERRORS[10006], 10006)
    if not isinstance(body, dict):
        raise Refused(
            f"Expected a SmartVision 80 response. Check the service port (HTTP {response.status_code})."
        )
    return body


def _payload(response):
    body = _response_body(response)
    data = body.get("data", {})
    if not isinstance(data, dict):
        raise Refused("Unexpected SmartVision 80 response data.")
    if not response.ok or str(body.get("status")).strip() != "200":
        raise _rejection(data, body.get("status", response.status_code))
    return data


def _mute_ack(response):
    # Allow the bare status with a trailing comma only for mute. The
    # following status query must still confirm the requested state.
    if response.status_code != 200 or response.json_data is not None:
        return False
    return re.fullmatch(r'\s*\{\s*"status"\s*:\s*200\s*,\s*\}\s*', response.text) is not None


def _connection_fault(exc):
    # A meeting or request limit can clear without editing the project.
    if exc.code in (10004, 10010):
        return ConnectionFaultError(str(exc), code="connection_refused")
    if exc.code == 10006:
        return ConnectionFaultError(str(exc), code="auth_failed")
    return ConnectionFaultError(
        f"Check the SmartVision 80 central control service. {exc}",
        code="invalid_config",
    )


def _confirm_write(command, sent, reply):
    # A stale move and its stop share the same verb.
    for key, expected in sent.items():
        actual = reply.get(key)
        if isinstance(expected, str):
            actual = _text(actual)
        if isinstance(actual, bool) or actual != expected:
            raise Refused(f"SmartVision 80 did not confirm {command} ({key}).")


def _socket_result(line, command):
    prefix, opening, payload = line.partition("{")
    if " ".join(prefix.split()) != command or not opening:
        raise Refused(f"SmartVision 80 did not confirm {command}.")
    try:
        data = json.loads(opening + payload)
    except ValueError as exc:
        raise Refused(f"Unreadable response to {command}.") from exc
    _check_api_error(data, "Socket")
    return data


def _password(config):
    password = config.get("password")
    if not isinstance(password, str) or not re.fullmatch(r"[^\r\n]+", password):
        raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed")
    return password


def _token_value(data):
    token = data.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token.strip()):
        raise ConnectionFaultError("SmartVision 80 did not return a sign-in token.", code="invalid_config")
    return token.strip()


def _choices(param):
    return [v["value"] if isinstance(v, dict) else v for v in param["values"]]


def _check_param(key, param, params):
    if key not in params:
        if not param.get("required"):
            return
        raise ValueError(f"Select {param['label']}.")
    if param["type"] == "enum" and params[key] not in _choices(param):
        raise ValueError(f"Choose a listed value for {param['label']}.")


def _named_presets(rows):
    names = {}
    for row in rows or ():
        if not isinstance(row, dict):
            raise Refused("Enter a number and name for each preset.")
        slot = _integer(row.get("preset"), 1, 99)
        name = _text(row.get("name"))
        if not name or slot in names:
            raise Refused("Give each named preset a label and a unique number from 1 to 99.")
        names[slot] = name
    return names


def _preset_choices(rows):
    names = _named_presets(rows)
    choices = [
        {"value": str(i), "label": f"{i} · {names[i]}" if i in names else f"Preset {i}"}
        for i in range(1, 100)
    ]
    return json.dumps(choices, ensure_ascii=False)


def _body(command, params):
    if command == "set_position":
        return {key: _number(params[key]) for key in _AXES}
    if command in ("recall_preset", "save_preset"):
        return {"id": _integer(params["preset"], 1, 99)}
    return {"type": params["mode"]}


_MOTION = ("camera_move", "camera_zoom")
_STOPS = {"stop_move": ("camera_move",), "stop_zoom": ("camera_zoom",), "stop_all": _MOTION}


class YealinkSmartVision80Driver(BaseDriver):
    """Direct control of a single SmartVision 80."""

    DRIVER_INFO = {  # noqa: RUF012 - the catalog reads this literal
        "id": "yealink_smartvision_80",
        "name": "Yealink SmartVision 80",
        "manufacturer": "Yealink",
        "category": "camera",
        "version": "1.1.0",
        "verified": False,
        "author": "OpenAVC",
        "transport": "tcp",
        "transports": ["tcp", "http"],
        "ports": [6024, 443],
        "protocols": ["tcp", "https"],
        "discovery": {
            "port_open": [6024],
            "oui": [
                "00:15:65", "24:9a:d8", "34:97:d7", "44:db:d2", "64:4f:56", "80:5e:0c",
                "80:5e:c0", "b0:61:a9", "c4:fc:22", "ec:1d:a9", "f0:16:53",
            ],
            "hostname": [r"(?:^|[-_.])(?:smart[-_]?vision[-_]?80)(?:[-_.]|$)"],
            "manufacturer_alias": ["Yealink"],
        },
        "web_ui": False,
        "description": "Control the camera directly over the network. Frame a shot, save and recall "
        "presets, switch tracking modes and mute the microphone. Read pan, tilt, zoom and mute.",
        "source_url": "https://support.yealink.com/docs/avhub/socket-api/00e7df4d024f4cbf94d1228dac68474a",
        "tags": [
            "smartvision80",
            "smartvision-80",
            "ptz",
            "intellifocus",
            "auto-framing",
            "speaker-tracking",
            "presenter-tracking",
            "presets",
            "central-control",
        ],
        "help": {
            "overview": "Choose Manual PTZ before adjusting the shot. Try Nudge for a short step. "
            "For a press-and-hold button, send Move or Zoom on press and the matching stop on release. "
            "Get position reads the camera coordinates. The camera does not report its current mode "
            "or preset number over Central Control.",
            "setup": "Use the camera’s LAN address and enable Central Control on the camera. "
            "Use firmware with Socket and HTTPS support, such as 321.435.0.70. "
            "On a trusted network, choose Socket on port 6024 and enter the control password if required. "
            "Socket sends the password in plain text. For HTTPS, enable that API and enter the camera’s "
            "HTTPS port and admin password. Check the port before using 443. "
            "Use Refresh to check the connection without moving the camera. "
            "For a camera controlled by an AVHub or a Windows room PC, use the corresponding "
            "Yealink AVHub or RoomConnect driver instead.",
        },
        "compatible_models": [
            {
                "manufacturer": "Yealink",
                "models": ["SmartVision 80"],
                "confidence": "untested",
                "notes": "Direct camera network control. No hub, serial number or room PC required.",
            }
        ],
        "default_config": {
            "host": "",
            "ssl": False,
            "transport": "tcp",
            "port": 6024,
            "password": "",
            "verify_ssl": True,
            "poll_interval": 3,
            "stop_after": 5,
            "preset_names": [],
        },
        "config_schema": {
            "host": {
                "type": "string",
                "label": "SmartVision 80 address",
                "required": True,
                "description": "IP address or host name of the camera.",
            },
            "transport": {
                "type": "enum",
                "label": "Control API",
                "values": [
                    {"value": "tcp", "label": "Socket (TCP)"},
                    {"value": "http", "label": "HTTPS"},
                ],
                "default": "tcp",
                "description": "Enable the matching API on the camera. Socket "
                "sends commands and passwords in plain text. "
                "HTTPS encrypts the connection.",
            },
            "port": {
                "type": "integer",
                "label": "Control port",
                "default": 6024,
                "min": 1,
                "max": 65535,
                "description": "Use 6024 for Socket. For HTTPS, check the service port on the camera.",
            },
            "password": {
                "type": "string",
                "label": "Control password",
                "default": "",
                "secret": True,
                "description": "Use the SmartVision 80 admin password for HTTPS. For Socket, enter "
                "the control password only if the camera requires one.",
            },
            "verify_ssl": {
                "type": "boolean",
                "label": "Verify HTTPS certificate",
                "default": True,
                "advanced": True,
                "description": "Check that the certificate is trusted and "
                "matches the camera address. Turn off only for a "
                "known device on a trusted network.",
            },
            "poll_interval": {
                "type": "integer",
                "label": "Poll interval (seconds)",
                "default": 3,
                "min": 1,
                "max": 3600,
                "description": "Read the camera position and microphone mute at this interval.",
            },
            "stop_after": {
                "type": "integer",
                "label": "Hold limit (seconds)",
                "default": 5,
                "min": 1,
                "max": 60,
                "advanced": True,
                "description": "If no release arrives, send Stop after this long. Movement and zoom have separate timers. "
                "The control connection must remain open.",
            },
            "preset_names": {
                "type": "table",
                "label": "Preset names",
                "row_label": "name",
                "description": "Optional labels for the preset picker. For example, name preset 1 Lectern. "
                "Adding a label leaves the saved camera shot unchanged.",
                "columns": {
                    "preset": {
                        "type": "integer",
                        "label": "Preset",
                        "required": True,
                        "min": 1,
                        "max": 99,
                    },
                    "name": {"type": "string", "label": "Shot name", "required": True},
                },
            },
        },
        "state_variables": {
            "pan": {
                "type": "number",
                "label": "Pan (X)",
                "cloud_priority": "low",
                "help": "Camera coordinate. The range depends on the zoom.",
            },
            "tilt": {
                "type": "number",
                "label": "Tilt (Y)",
                "cloud_priority": "low",
                "help": "Camera coordinate. The range depends on the zoom.",
            },
            "zoom": {
                "type": "number",
                "label": "Zoom (Z)",
                "cloud_priority": "low",
                "help": "Use the camera’s value, including its sign, when setting a position.",
            },
            "mic_muted": {
                "type": "boolean",
                "label": "Microphone muted",
                "control": True,
                "cloud_priority": "high",
            },
            "last_error": {"type": "string", "label": "Last error"},
            "preset_options": {
                "type": "string",
                "label": "Preset choices",
                "cloud_priority": "low",
                "help": "Preset numbers with your labels. These do not indicate which slots hold shots.",
            },
        },
        "commands": {
            "refresh": {
                "label": "Refresh",
                "help": "Reads the position and microphone mute without changing the shot.",
            },
            "get_position": {
                "label": "Get position",
                "query_for": "pan",
                "help": "Reads pan, tilt and zoom together. Use these three values to reproduce the shot.",
            },
            "nudge": {
                "label": "Nudge",
                "help": "In Manual PTZ, moves or zooms briefly and sends Stop. Use a short time for fine adjustments.",
                "params": {
                    "direction": {
                        "type": "enum",
                        "label": "Direction",
                        "required": True,
                        "values": [
                            "up",
                            "down",
                            "left",
                            "right",
                            {"value": "in", "label": "Zoom in"},
                            {"value": "out", "label": "Zoom out"},
                        ],
                    },
                    "duration_ms": {
                        "type": "integer",
                        "label": "Duration (ms)",
                        "min": 50,
                        "max": 2000,
                        "default": 250,
                        "help": "Choose 50 to 2000 milliseconds. Leave blank for a quarter second.",
                    },
                },
            },
            "camera_move": {
                "label": "Move camera",
                "help": "In Manual PTZ, moves until stopped or the hold limit expires. Send Stop pan and tilt on release.",
                "params": {
                    "direction": {
                        "type": "enum",
                        "label": "Direction",
                        "required": True,
                        "values": ["up", "down", "left", "right", "stop"],
                    }
                },
            },
            "stop_move": {
                "label": "Stop pan and tilt",
                "help": "Stops pan and tilt, leaving zoom alone.",
            },
            "camera_zoom": {
                "label": "Zoom camera",
                "help": "In Manual PTZ, zooms until stopped or the hold limit expires. Send Stop zoom on release.",
                "params": {
                    "direction": {
                        "type": "enum",
                        "label": "Direction",
                        "required": True,
                        "values": ["in", "out", "stop"],
                    }
                },
            },
            "stop_zoom": {
                "label": "Stop zoom",
                "help": "Stops zoom, leaving pan and tilt alone.",
            },
            "stop_all": {
                "label": "Stop all motion",
                "help": "Stops manual pan, tilt and zoom and reads the position.",
            },
            "set_position": {
                "label": "Set position",
                "help": "Moves to a shot in Manual PTZ. Enter all three coordinates from Get position, including any minus sign.",
                "params": {
                    "x": {"type": "number", "label": "Pan (X)", "required": True},
                    "y": {"type": "number", "label": "Tilt (Y)", "required": True},
                    "z": {"type": "number", "label": "Zoom (Z)", "required": True},
                },
                "sets": {"pan": "{x}", "tilt": "{y}", "zoom": "{z}"},
            },
            "recall_preset": {
                "label": "Recall preset",
                "help": "Moves the camera to a shot you saved in this slot. Start with a known preset.",
                "params": {
                    "preset": {
                        "type": "integer",
                        "label": "Preset",
                        "min": 1,
                        "max": 99,
                        "options_state": "preset_options",
                        "required": True,
                        "help": "Choose 1 to 99. Add optional names in Preset names.",
                    }
                },
            },
            "save_preset": {
                "label": "Save preset",
                "help": "Stores the current shot in this slot, replacing any previous shot.",
                "params": {
                    "preset": {
                        "type": "integer",
                        "label": "Preset",
                        "min": 1,
                        "max": 99,
                        "options_state": "preset_options",
                        "required": True,
                        "help": "Choose 1 to 99. Add optional names in Preset names.",
                    }
                },
                "confirm": "Replace the shot saved in this preset?",
            },
            "set_camera_mode": {
                "label": "Set camera mode",
                "help": "Changes the framing. Choose Manual PTZ to steer, or watch the camera frame the room, "
                "follow a speaker or presenter, or show recent speakers with IntelliFocus.",
                "params": {
                    "mode": {
                        "type": "enum",
                        "label": "Mode",
                        "required": True,
                        "values": [
                            {"value": "ptz", "label": "Manual PTZ"},
                            {"value": "auto-frame", "label": "Auto framing"},
                            {"value": "speaker-tracking", "label": "Speaker tracking"},
                            {
                                "value": "presenter-tracking",
                                "label": "Presenter tracking",
                            },
                            {"value": "intellifocus", "label": "IntelliFocus"},
                        ],
                    }
                },
            },
            "mute_on": {
                "label": "Mute microphone",
                "help": "Mutes the microphone and checks that it is muted.",
                "sets": {"mic_muted": True},
            },
            "mute_off": {
                "label": "Unmute microphone",
                "help": "Unmutes the microphone and checks that it is live.",
                "sets": {"mic_muted": False},
            },
            "get_mute": {
                "label": "Get microphone mute",
                "help": "Checks whether the microphone is muted.",
                "query_for": "mic_muted",
            },
        },
        "actions": [
            {"id": "set_camera_mode", "kind": "command"},
            {"id": "nudge", "kind": "command"},
            {"id": "stop_all", "kind": "command"},
            {"id": "recall_preset", "kind": "command"},
            {"id": "mute_on", "kind": "command"},
            {"id": "mute_off", "kind": "command"},
        ],
        "min_platform_version": "0.36.0",
    }

    def __init__(self, device_id, config, state, events):
        super().__init__(device_id, config, state, events)
        self._io = asyncio.Lock()
        self._stops = {}
        self._hold = 5
        self._greeting = asyncio.Event()
        self._banner = ""
        self._token = ""
        self._login_failed = False
        # Simulation checks the TLS flag before the first connection.
        self.config["ssl"] = self.config.get("transport") == "http"
        self._socket = not self.config["ssl"]

    async def _pre_connect(self):
        choice = self.config.get("transport") or self.DRIVER_INFO["transport"]
        if choice not in ("http", "tcp"):
            raise ConnectionFaultError("Choose HTTPS (http) or Socket (tcp).", code="invalid_config")
        self._socket = choice == "tcp"
        self._token = ""
        self._login_failed = False
        self._greeting.clear()
        self._banner = ""
        self.config.setdefault("port", 6024 if self._socket else 443)
        self.config["ssl"] = not self._socket
        if not self._socket:
            _password(self.config)
        try:
            self._hold = _integer(self.config.get("stop_after", 5), 1, 60)
            self.set_state("preset_options", _preset_choices(self.config.get("preset_names")))
        except Refused as exc:
            raise ConnectionFaultError(
                f"Check Hold limit and Preset names. {exc}", code="invalid_config"
            ) from exc

    def _transport_kwargs(self, transport_type, kwargs):
        if transport_type == "tcp":
            kwargs.update(ssl=False, delimiter=b"\r\n")
        else:
            # Never send the token or password over plain HTTP, even on a custom port.
            kwargs["base_url"] = kwargs["base_url"].replace("http://", "https://", 1)
            kwargs["verify_ssl"] = _switch(self.config.get("verify_ssl", True)) == "on"
        return kwargs

    async def on_data_received(self, data):
        if not self._socket or self._greeting.is_set():
            return
        self._banner = data.decode("utf-8", "replace").strip()
        if self._banner:
            self._greeting.set()

    async def _post_connect(self):
        async with self._io:
            if self._socket:
                await self._socket_login()
            else:
                await self._login()
            # A successful TCP connection or an HTTP login alone does not
            # tell us that this endpoint can answer camera commands.
            try:
                await self._position()
            except Refused as exc:
                raise _connection_fault(exc) from exc

    async def _initial_sync(self):
        # Position was read in the handshake. A missing audio device
        # must not keep the camera controls offline.
        await self._read_all(position=False)

    async def _close_session(self):
        self._token = ""
        self._greeting.set()
        for job in self._stops.values():
            if job is not asyncio.current_task():
                job.cancel()
        self._stops.clear()

    async def _socket_login(self):
        # Password authentication is optional. With it disabled there may
        # be no prompt. Never send the password to an unrecognized banner.
        try:
            await asyncio.wait_for(self._greeting.wait(), 1.5)
        except TimeoutError:
            return
        if self._banner == "Password:":
            await self._answer_prompt()

    async def _answer_prompt(self):
        answer = await self._line(_password(self.config))
        if answer.lower().replace(" ", "") != "welcomeyealinkcentralcontrol":
            raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed")

    async def _line(self, line):
        try:
            result = await self.transport.send_and_wait((line + "\r\n").encode(), timeout=5.0)
        except (TimeoutError, asyncio.CancelledError):
            # A late reply carries no request ID and could be the next
            # request's reply. Do not reuse this stream.
            self._force_disconnect()
            raise
        return result.decode("utf-8", "replace").strip()

    def _reject_login(self, exc):
        self._token = ""
        self._login_failed = True
        raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed") from exc

    async def _login(self):
        if self._login_failed:
            raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed")
        response = await self.transport.request(
            "POST",
            _PREFIX + "authentication",
            json_body={"password": self.config["password"]},
        )
        try:
            token = _token_value(_payload(response))
        except Refused as exc:
            if exc.code == 10007 or exc.code in _SESSION_ERRORS:
                self._reject_login(exc)
            if exc.code == 10006:
                self._login_failed = True
            raise _connection_fault(exc) from exc
        self.redact_in_log(token)
        self._token = token

    async def _https(self, method, path, body):
        if self._login_failed:
            raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed")
        response = await self.transport.request(
            method,
            _PREFIX + path,
            json_body=body,
            headers={"Authorization": "Bearer " + self._token},
        )
        if (method, path) == _API["mute"][:2] and _mute_ack(response):
            return {}
        return _payload(response)

    async def _request(self, operation, body=None):
        if self.transport is None:
            raise ConnectionError("SmartVision 80 is disconnected.")
        method, path, command = _API[operation]
        if self._socket:
            return await self._socket_command(command, body, method)
        return await self._with_token(method, path, body)

    async def _socket_command(self, command, body, method):
        if body:
            command_line = command + " " + json.dumps(body, separators=(",", ":"))
        else:
            command_line = command
        line = await self._line(command_line)
        if line == "Password:":
            raise ConnectionFaultError(_LOGIN_ERROR, code="auth_failed")
        response = _socket_result(line, command)
        if method == "POST":
            _confirm_write(command, body, response)
        return response

    async def _with_token(self, method, path, body):
        # Renew a rejected session once. An incorrect password is final.
        for renewed in (False, True):
            if renewed:
                await self._login()
            try:
                return await self._https(method, path, body)
            except Refused as exc:
                if exc.code == 10007:
                    self._reject_login(exc)
                if exc.code not in _SESSION_ERRORS:
                    raise
                if renewed:
                    self._reject_login(exc)

    async def _position(self):
        data = await self._request("get_position")
        axes = {key: _number(data.get(axis)) for axis, key in _AXES.items()}
        self.set_states(axes)
        return axes

    async def _read_mute(self):
        data = await self._request("get_mute")
        status = _text(data.get("status")).lower()
        if status not in ("on", "off"):
            raise Refused("The camera did not report microphone mute.")
        muted = status == "on"
        self.set_state("mic_muted", muted)
        return muted

    async def _set_mute(self, muted):
        await self._request("mute", {"status": "on" if muted else "off"})
        if await self._read_mute() == muted:
            return muted
        # Allow a delayed change to settle. Only repeat the query, never the write.
        await asyncio.sleep(0.2)
        actual = await self._read_mute()
        if actual != muted:
            status = "muted" if actual else "unmuted"
            raise Refused(f"SmartVision 80 still reports the microphone is {status}.")
        return actual

    def _validated_params(self, command, params):
        spec = self.DRIVER_INFO["commands"].get(command)
        if not spec:
            raise ValueError(f"Unknown SmartVision 80 command: {command}")
        # Earlier OpenAVC versions can pass blank optional fields through.
        params = dict(params or {})
        for key, param in spec.get("params", {}).items():
            if "default" in param and params.get(key) in (None, ""):
                params[key] = param["default"]
            _check_param(key, param, params)
        return params

    async def _read_all(self, *, position=True):
        errors = []
        reads = [self._position, self._read_mute] if position else [self._read_mute]
        for read in reads:
            async with self._io:
                try:
                    await read()
                except Refused as exc:
                    errors.append(str(exc))
        detail = " ".join(errors)
        self.set_state("last_error", detail)
        return detail

    async def poll(self):
        await self._read_all()

    async def _liveness_probe(self):
        async with self._io:
            try:
                await self._request("get_position")
            except Refused:
                # A refusal is still a reply from a reachable camera.
                return

    def _disarm(self, axis):
        job = self._stops.pop(axis, None)
        if job and job is not asyncio.current_task():
            job.cancel()

    async def _stop(self, axes):
        # Even if the camera refuses pan/tilt, still try to stop zoom.
        errors = []
        for axis in axes:
            try:
                await self._request(axis, {"direction": "stop"})
                self._disarm(axis)
            except Refused as exc:
                errors.append(str(exc))
        if errors:
            raise Refused("Stop not confirmed. " + " ".join(errors))

    async def _timed_stop(self, axis, delay):
        try:
            await asyncio.sleep(delay)
            async with self._io:
                if self._stops.get(axis) is not asyncio.current_task():
                    return None
                await self._stop([axis])
                await self._position()
        except Refused as exc:
            return self._motion_error(str(exc))
        except (OSError, ValueError, httpx.HTTPError, RuntimeError):
            return self._motion_error("Check the camera. Could not verify the end of movement.")
        finally:
            if self._stops.get(axis) is asyncio.current_task():
                self._stops.pop(axis)

    def _motion_error(self, message):
        self.set_state("last_error", message)
        return message

    async def _start_motion(self, op, direction, delay):
        await self._request(op, {"direction": direction})
        self._disarm(op)
        job = asyncio.create_task(self._timed_stop(op, delay))
        self._stops[op] = job
        return job

    async def _nudge(self, params):
        direction = params["direction"]
        axis = "camera_zoom" if direction in ("in", "out") else "camera_move"
        delay = _integer(params["duration_ms"], 50, 2000) / 1000
        async with self._io:
            job = await self._start_motion(axis, direction, delay)
        # A button release or a second move can supersede this nudge.
        # Cancelling the caller must never cancel the scheduled stop.
        try:
            failure = await asyncio.shield(job)
        except asyncio.CancelledError:
            if job.cancelled():
                return
            raise
        if failure:
            raise Refused(failure)

    async def disconnect(self):
        # A deliberate disconnect can still send Stop before the socket closes.
        try:
            if self._stops and self.connected:
                async with self._io:
                    await self._stop(list(self._stops))
        except (OSError, ValueError, httpx.HTTPError, RuntimeError):
            self.set_state(
                "last_error",
                "Check the camera. Could not stop motion before disconnecting.",
            )
        finally:
            await super().disconnect()

    async def _motion(self, op, direction):
        if direction != "stop":
            await self._start_motion(op, direction, self._hold)
            return None
        await self._stop([op])
        return await self._position()

    async def _camera(self, op, params):
        if op in _MOTION:
            return await self._motion(op, params["direction"])
        if op in _STOPS:
            await self._stop(_STOPS[op])
            return await self._position()
        body = _body(op, params)
        if self._stops:
            await self._stop(list(self._stops))
        await self._request(op, body)
        if op in ("set_position", "recall_preset"):
            return await self._position()

    async def _refresh(self):
        detail = await self._read_all()
        if detail:
            raise Refused(detail)

    async def _execute(self, op, params):
        if op == "refresh":
            return await self._refresh()
        if op == "nudge":
            return await self._nudge(params)
        async with self._io:
            if op == "get_position":
                return await self._position()
            if op == "get_mute":
                return await self._read_mute()
            if op in ("mute_on", "mute_off"):
                return await self._set_mute(op == "mute_on")
            return await self._camera(op, params)

    async def send_command(self, command, params=None):
        params = self._validated_params(command, params)
        try:
            return await self._execute(command, params)
        except Refused as exc:
            self.set_state("last_error", str(exc))
            raise

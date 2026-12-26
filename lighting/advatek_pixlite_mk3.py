"""
OpenAVC Advatek PixLite Mk3 Driver.

Controls the PixLite Mk3 family of pixel controllers: plays the scenes and
playlists on the microSD card, shows a color, blanks or freezes the outputs,
dims them, records incoming data to a scene, runs the test patterns, and
reads the input voltage, the current and power each output draws, the
temperature, the data rates and the network ports. The pixel type, the
patching of each output, the aux ports and the trigger list are read and can
be changed.

Why Python
----------
The control link is a JSON-over-WebSocket session whose URL carries the API
version (chosen from what the controller says it speaks) and the hashed
password. Requests are matched to replies by id, one at a time, on the same
socket the controller pushes its changes on, and a file goes up as binary
frames, each answered before the next. The outputs, the aux ports, the
triggers and the files on the card are all the controller's own lists. The
declarative format has no WebSocket link, so the driver owns the session.

Push vs poll
------------
Both. The controller pushes every change of mode, playback, intensity,
configuration and card contents, whoever made it, and its power, fuses and
temperature once a second. Data rates are read every ``poll_interval`` (5 s),
with the status beside them. The poll does a second job: the controller holds three WebSocket clients, and
a fourth drops the one it heard from least recently (an A4-S on 3.15.0), so
a client that only listens is the one that loses its place.

Sign-in
-------
The URL carries the user (admin or oper) and Base64URL(SHA-256(password)). A
refused sign-in completes the WebSocket upgrade and closes it with code 4001
about 30 ms later, so the first request is where it shows.

Message rules the controller enforces
-------------------------------------
Members are strictly ordered (``req`` first, then ``id``, ``params``, and the
members inside in the documented order): one out of place is refused as
malformed. A configuration change is therefore put in the order of the
configuration the controller sent. A request it does not know gets no answer
at all, so one newer than the link's API version is refused here.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import ssl
import struct
import unicodedata
from collections.abc import Awaitable
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote

import httpx
import websockets
from openavc.drivers.base import BaseDriver, CommandRefusedError, ConnectionFaultError
from openavc.drivers.command_files import CommandFile, DeviceFile
from openavc.utils.logger import get_logger

log = get_logger(__name__)

API_MAJOR = "v1"
API_MINOR = 9  # the newest this driver speaks; an older controller sets a lower one
HTTPS_PORT = 4443
REQUEST_TIMEOUT_S = 5.0
CLOSE_SIGN_IN_REFUSED = 4001

# These answer without the new status, and its notice can take a second to come.
# A status read straight after already has the change (an A4-S on 3.15.0).
STATUS_NOT_IN_REPLY = ("playbackCtrl", "progInt")

ERR_BUSY = 7
ERR_NOT_ALLOWED = 10

# The API version (v1.x) that added what older firmware does not answer.
SINCE_FADE = 4
SINCE_COLOR = 4
REQUEST_SINCE = {
    "modePlayback": 2, "modeRecord": 2, "modeCtrl": 2, "playbackCtrl": 2, "progInt": 2,
    "fileList": 2, "fileRen": 2, "fileDel": 2, "format": 2, "scnFileInfo": 2, "fileUpldStart": 2,
    "restart": 4, "fileAttr": 5,
}

MODES = {"live": "live", "playback": "playback", "record": "record", "testData": "test"}
PRIORITIES = {"Lo": "low", "Hi": "high"}
POWER_WORDS = {"Good": "good", "Inactv": "no_power", "OvrCur": "overcurrent", "FuseBlwn": "fuse_blown"}
# The parts of the controller's readings it is asked to send every second.
EVERY_SECOND = ["pixPwrOuts", "dev"]
AUX_MODES = {"Off": "off", "DMX512Out": "output", "DMX512In": "input"}
CARD_WORDS = {"FAT32": "ready", "Formatting": "formatting", "Unknown": "unsupported"}
TEST_PATTERNS = {"cycle": "rgbwCycle", "fade": "colorFade", "color": "setColor"}
COLOR_COUNT = {"RGB": 3, "RGBW": 4, "RGBWX": 5}
COLOR_STATES = ("red", "green", "blue", "white", "fifth_color")
SCENE_EXT = ".scn"
PLAYLIST_EXT = ".pl"

# A user's password in coded form, as an exported configuration carries it.
USER_KEY = re.compile(r'("key"\s*:\s*")[^"]*')

# Why the controller says it is about to close the connection.
DISCONNECT_REASONS = {
    0: "The PixLite dropped this connection because too many clients are connected. It takes three "
       "at a time, its own web pages included.",
    1: "The PixLite's password or user settings were changed.",
    2: "The PixLite is installing firmware.",
    3: "The PixLite's network settings were changed.",
    4: "The PixLite is restarting.",
}

# Requests that carry nothing from the caller but, where allowed, a duration or a fade.
PLAIN_REQUESTS = {
    "pause_playback": ("playbackCtrl", {"op": "Paus"}),
    "resume_playback": ("playbackCtrl", {"op": "Play"}),
    "toggle_pause": ("playbackCtrl", {"op": "PausTog"}),
    "restart_item": ("playbackCtrl", {"op": "Rst"}),
    "restart_playback": ("modeCtrl", {"op": "Rst"}),
    "blank_outputs": ("modePlayback", {"op": "Blank"}),
    "freeze_outputs": ("modePlayback", {"op": "Freeze"}),
    "return_to_live": ("modeLive", {}),
    "save_configuration": ("configChange", {"action": "save"}),
    "revert_configuration": ("configChange", {"action": "revert"}),
    "factory_reset": ("configChange", {"action": "reset"}),
    "reset_statistics": ("statisticReset", {"path": [""]}),
    "restart": ("restart", {}),
}
SKIPS = {
    ("next", False): "Nxt", ("next", True): "NxtRec",
    ("previous", False): "Prv", ("previous", True): "PrvRec",
}

# Command parameter -> the member of config.pixPort / config.auxPort it writes.
OUTPUT_MEMBERS = {
    "name": "desc", "pixels": "pixCount", "universe": "startUni", "channel": "startCh",
    "null_pixels": "nullPix", "zigzag": "zigZag", "group": "group", "reverse": "reverse",
    "color_order": "colorOrder", "intensity": "intensity",
}
AUX_MEMBERS = {
    "mode": "mode", "data_source": "dataSrc", "universe": "uni", "during_playback": "pbMode",
    "hold_last_frame": "holdLastFrm", "color_type": "colorType", "color_order": "colorOrder",
    "input_format": "inFormat", "live_intensity_source": "liveIntSrc",
    "live_intensity_universe": "liveIntUni", "live_intensity_channel": "liveIntCh",
}
# Device setting -> (config section, member). operator_enabled is written on its own.
SETTING_MEMBERS = {
    "nickname": ("dev", "nickname"),
    "status_lights": ("dev", "indsEn"),
    "data_source": ("pix", "dataSrc"),
    "input_format": ("pix", "inFormat"),
    "expanded_mode": ("pix", "expand"),
    "span_universes": ("pix", "pixsSpanUni"),
    "gamma_correction": ("pix", "gammaOn"),
    "dithering": ("pix", "ditherOn"),
    "drop_early_frames": ("pix", "dropFrmOnOvrn"),
    "hold_last_frame": ("pix", "holdLastFrm"),
    "during_playback": ("pix", "pbMode"),
}

ACTION_WORDS = {
    "modeLive": "Return to live data", "modeTestData": "Run a test pattern", "modeRecord": "Record",
    "modeCtrl": "Stop or restart", "playbackCtrl": "Control playback", "progInt": "Set the intensity",
}
PLAY_WORDS = {"Color": "Show a color", "Blank": "Blank the outputs", "Freeze": "Freeze the outputs"}


class PixliteError(Exception):
    """The controller's own refusal of a request: its code and its sentence."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


    @property
    def for_people(self) -> str:
        if self.code == ERR_NOT_ALLOWED and "unauthorized" in str(self).casefold():
            return "The PixLite's operator cannot do this. It needs the administrator sign-in."
        return str(self)


# ── Reading the controller's values ──


def _result_of(answer: dict[str, Any]) -> dict[str, Any]:
    """What a reply reports, or the refusal it carries."""
    error = answer.get("err")
    if error:
        raise PixliteError(_int(error.get("code")), str(error.get("msg") or "Request refused."))
    return answer.get("result") or {}


def password_hash(password: str) -> str:
    """The sign-in value of a password: Base64URL of its SHA-256. No password
    has one too (the hash of an empty text)."""
    return base64.urlsafe_b64encode(hashlib.sha256(password.encode("utf-8")).digest()).decode("ascii")


def to_percent(factor: Any) -> int:
    """An intensity factor (0-255) as a percentage."""
    return round(_int(factor) / 2.55)


def to_factor(percent: Any) -> int:
    """A percentage as an intensity factor (0-255). Every whole percentage
    reads back as itself."""
    return round(min(max(float(percent), 0.0), 100.0) * 2.55)


def upload_block(request_id: int, offset: int, block: bytes) -> bytes:
    """One binary frame of a file upload: the name in 16 bytes, the id and the
    block's place in the file as big-endian 32-bit numbers, then the bytes."""
    return struct.pack(">16sII", b"fileUpldBlock", request_id, offset) + block


def in_order_of(values: dict[str, Any], like: dict[str, Any]) -> dict[str, Any]:
    """``values`` with its members in the order ``like`` has them, at every
    level: the controller refuses a member out of its place."""
    ordered = {}
    for key in [*(k for k in like if k in values), *(k for k in values if k not in like)]:
        value, model = values[key], like.get(key)
        nested = isinstance(value, dict) and isinstance(model, dict)
        ordered[key] = in_order_of(value, model) if nested else value
    return ordered


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _ms(seconds: Any) -> int:
    return max(0, round(float(seconds or 0) * 1000))


def _at(values: Any, index: int, default: Any = None) -> Any:
    """``values[index]``, or the default where there is no such entry (a
    member a model or an older firmware does not have reads null)."""
    if isinstance(values, list) and 0 <= index < len(values):
        return values[index]
    return default


def _hex_color(color: list[Any], sixteen_bit: bool) -> tuple[str, list[int]]:
    """A color as #RRGGBB and as its 0-255 levels."""
    levels = [_int(value) // 257 if sixteen_bit else _int(value) for value in color]
    red, green, blue = (levels + [0, 0, 0])[:3]
    return f"#{red:02X}{green:02X}{blue:02X}", levels


def _connector_readings(outs: dict[str, Any], banks: list[Any], connector: int) -> dict[str, Any]:
    """What one physical output connector draws. The voltage is measured on a
    model that can, and otherwise the input's where there is only one input:
    with several, the controller does not say which one feeds the connector."""
    milliamps = _at(outs.get("current"), connector)
    measured = _at(outs.get("voltage"), connector)
    millivolts = measured if measured is not None else (banks[0] if len(banks) == 1 else None)
    if milliamps is None:
        return {"current_a": None, "voltage_v": None, "power_w": None, "power_status": None}
    known = millivolts is not None
    return {
        "current_a": round(milliamps / 1000, 3),
        "voltage_v": round(millivolts / 1000, 2) if known else None,
        "power_w": round(milliamps * millivolts / 1_000_000, 1) if known else None,
        "power_status": _power_status(outs, connector),
    }


def _power_status(outs: dict[str, Any], connector: int) -> str | None:
    word = _at(outs.get("stat"), connector)
    if word is not None:
        return POWER_WORDS.get(word, str(word))
    # Before API 1.7 there is only whether the output is powered.
    powered = _at(outs.get("fuseGood"), connector)
    return None if powered is None else ("good" if powered else "no_power")


def _total(readings: list[dict[str, Any]], key: str, places: int) -> float | None:
    values = [r[key] for r in readings if r[key] is not None]
    return round(sum(values), places) if values and len(values) == len(readings) else None


def _universe_rows(table: dict[str, Any] | None) -> list[tuple[Any, ...]]:
    """One protocol's universes: the number, whether it has stopped arriving
    and the source's name. The protocol not in use has no table."""
    columns = [(table or {}).get(member) or [] for member in ("uniNum", "timedOut", "sourceName")]
    return list(zip(*columns))


def _universe_readings(protocols: dict[str, Any]) -> dict[str, Any]:
    """Which of the universes the outputs need are arriving, and from where."""
    tables = (protocols.get("inUni") or {}).values()
    rows = [row for table in tables for row in _universe_rows(table)]
    arriving = [source for _, late, source in rows if not late]
    return {
        "universes_receiving": len(arriving),
        "universes_missing": ", ".join(str(number) for number, late, _ in rows if late),
        "source_name": ", ".join(dict.fromkeys(source for source in arriving if source)),
    }


def _describe_event(event: dict[str, Any]) -> str:
    params = event.get("params") or {}
    number = params.get("idx")
    words = {
        "Start": "The controller starts",
        "Pat": f"Channel {params.get('ch')} on trigger input {number}",
        "Match": f"A network message on trigger input {number}",
        "Trig": f"Trigger {number} {'ends' if params.get('at') == 'End' else 'starts'}",
        "Live": f"Live data {'stops' if str(params.get('av')).endswith('Un') else 'starts'}",
    }
    return words.get(str(event.get("op")), str(event.get("op") or ""))


def _describe_action(action: dict[str, Any]) -> str:
    op, params = str(action.get("op") or ""), action.get("params") or {}
    if op != "modePlayback":
        return ACTION_WORDS.get(op, op)
    if params.get("op") == "File":
        return f"Play {params.get('file', '')}"
    return PLAY_WORDS.get(str(params.get("op")), op)


class SceneFiles:
    """The scenes and playlists on the card: the name each one is offered
    under and its child id. A name is the file's without its extension, or the
    whole file name where a scene and a playlist share one."""

    def __init__(self) -> None:
        self.files: dict[str, dict[str, Any]] = {}
        self.names: dict[str, str] = {}
        self.ids: dict[str, str] = {}

    def load(self, listing: list[dict[str, Any]]) -> None:
        rows = {str(row.get("file") or ""): row for row in listing if isinstance(row, dict)}
        self.files = {name: rows[name] for name in sorted(rows, key=str.casefold) if name}
        stems = [PurePosixPath(name).stem.casefold() for name in self.files]
        self.names = {
            name: stem if stems.count(stem.casefold()) == 1 else name
            for name, stem in ((name, PurePosixPath(name).stem) for name in self.files)
        }
        self.ids = {}
        for name in self.files:
            self.ids[name] = self._free_id(self.names[name])

    def _free_id(self, name: str) -> str:
        """An id no other scene has as its id or its name, so either one names
        one scene in a command."""
        plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
        base = re.sub(r"[^A-Za-z0-9_-]+", "_", plain).strip("_") or "scene"
        taken = {used.casefold() for used in (*self.ids.values(), *self.names.values()) if used != name}
        candidate, number = base, 2
        while candidate.casefold() in taken:
            candidate, number = f"{base}_{number}", number + 1
        return candidate

    def match(self, text: str) -> str | None:
        """The file on the card a name or an id means, letter case apart (the
        controller ignores it too). A list filled with the scene names sends
        the id of the row tapped."""
        wanted = text.casefold()
        for name in self.files:
            if wanted in (name.casefold(), self.names[name].casefold(), self.ids[name].casefold()):
                return name
        return None

    def find(self, text: str) -> str:
        """The file a name means. One that is not on the card is sent as a
        scene file, for the controller to say so."""
        found = self.match(text)
        if found is not None:
            return found
        return text if text.casefold().endswith((SCENE_EXT, PLAYLIST_EXT)) else text + SCENE_EXT

    def name_of(self, file: str) -> str:
        found = self.match(file)
        return self.names[found] if found is not None else PurePosixPath(file).stem

    def id_of(self, file: str) -> str:
        """A file's id, blank for one that is not in the listing yet."""
        found = self.match(file)
        return self.ids[found] if found is not None else ""

    @staticmethod
    def is_playlist(file: str) -> bool:
        return file.casefold().endswith(PLAYLIST_EXT)


class PixliteMk3Driver(BaseDriver):
    """One Advatek PixLite Mk3 controller over its WebSocket API."""

    DRIVER_INFO = {
        "id": "advatek_pixlite_mk3",
        "name": "Advatek PixLite Mk3",
        "manufacturer": "Advatek Lighting",
        "category": "lighting",
        "version": "1.2.0",
        "min_platform_version": "0.41.0",
        "author": "OpenAVC",
        "description": (
            "Control Advatek PixLite Mk3 pixel controllers. Play the scenes and playlists on the "
            "microSD card, show a color, dim or blank the pixels, record incoming data to a scene, "
            "and watch the voltage, current and power of each output, the temperature and the "
            "incoming data."
        ),
        "source_url": (
            "https://cdn.sanity.io/files/3y31615s/production/"
            "d0479426de860ead559553c8704c67109cd50b96.pdf"
        ),
        "tags": ["pixel", "led", "sacn", "art-net", "dmx", "scenes", "architectural-lighting",
                 "showtime"],
        "verified": True,
        "simulated": True,
        "transport": "tcp",
        "ports": [80, 4443],
        "protocols": ["advatek_pixlite_mk3"],
        "web_ui": "http://{host}",
        "compatible_models": [
            {
                "manufacturer": "Advatek Lighting",
                "models": ["PixLite A4-S Mk3"],
                "confidence": "partial",
                "notes": (
                    "Tested on firmware 3.15.0 and 3.15.1, including output current and power with a 12 V load. "
                    "Not tested: pixels, the overcurrent and fuse warnings, and DMX512 from the aux port."
                ),
            },
            {
                "manufacturer": "Advatek Lighting",
                "models": ["PixLite E4-S Mk3", "PixLite E16-S Mk3"],
                "confidence": "untested",
                "notes": (
                    "These use the same control protocol as the A4-S. They do not power the pixels, "
                    "so output current and power stay blank."
                ),
            },
            {
                "manufacturer": "Advatek Lighting",
                "models": ["PixLite T8-S Mk3", "PixLite T16X-S Mk3"],
                "confidence": "untested",
                "notes": (
                    "These use the same control protocol as the A4-S and feed PixLite receivers "
                    "(R1F-S, R2F-S, R4D-S) over Cat5. Add the transmitter to OpenAVC, not the "
                    "receivers."
                ),
            },
        ],
        "discovery": {
            "oui": ["e0:b6:f5:e"],
            # The version request needs no sign-in on any controller.
            "tcp_probe": {
                "port": 80,
                "send_ascii": "GET /ver HTTP/1.1\r\nHost: pixlite\r\nConnection: close\r\n\r\n",
                "expect": '"prodFamilyName":"PixLite Mk3"',
                "extract_manufacturer": "Advatek Lighting",
                "extract": {
                    "model": {"regex": '"prodName"\\s*:\\s*"([^"]+)"', "group": 1},
                    "name": {"regex": '"nickname"\\s*:\\s*"([^"]+)"', "group": 1},
                    "firmware": {"regex": '"fwVer"\\s*:\\s*"([^"]+)"', "group": 1},
                },
            },
        },
        "help": {
            "overview": (
                "The PixLite Mk3 drives addressable LED pixels from sACN, Art-Net or DMX512, and "
                "plays scenes and playlists from a microSD card without a lighting console "
                "(Advatek calls this SHOWTime).\n\n"
                "OpenAVC plays those scenes, shows a color, blanks or freezes the pixels, dims "
                "them, and returns them to live data. It can record live data to a new scene, copy "
                "scenes to and from the card, and run the test patterns.\n\n"
                "Each output, aux port, scene, playlist and trigger is listed under the device "
                "with its own readings. Total Power and each output's power are worked out from "
                "the measured voltage and current."
            ),
            "setup": (
                "1. Power the controller and connect it to the network. It takes an address by "
                "DHCP from the factory.\n"
                "2. Enter its IP address. The PixLite shows up in a device scan, and in Advatek's "
                "own Assistant software.\n"
                "3. If its web page asks for a password, enter the same one here. Sign In As "
                "Operator can play scenes and dim, but cannot change settings, record or manage "
                "files.\n"
                "4. Set up the pixel type and the outputs on the controller's web page (Open Web "
                "UI), or with Set Pixel Type and Configure Output here.\n"
                "5. To play scenes, fit a FAT32 microSD card. Record a scene with Start Recording, "
                "or copy one to the card with Upload Scene.\n\n"
                "The controller takes three connections at a time, its own web pages included. A "
                "fourth drops one of the others."
            ),
            "connection": (
                "Check the IP address, and that the controller's web page opens from this network. "
                "If its web page asks for a password, the same one goes here."
            ),
        },
        "default_config": {
            "host": "",
            "port": 80,
            "ssl": False,
            "username": "admin",
            "password": "",
            "poll_interval": 5,
        },
        "config_schema": {
            "host": {"type": "string", "label": "IP Address", "required": True},
            "username": {
                "type": "enum", "label": "Sign In As", "default": "admin",
                "values": [
                    {"value": "admin", "label": "Administrator"},
                    {"value": "oper", "label": "Operator"},
                ],
                "help": "The operator can play scenes and dim, but cannot change settings, record "
                        "or manage files.",
            },
            "password": {
                "type": "string", "label": "Password", "secret": True, "default": "",
                "help": "Leave blank when the controller has no password, as from the factory.",
            },
            "ssl": {
                "type": "boolean", "label": "Use HTTPS", "default": False, "advanced": True,
                "help": "Encrypts the connection. The controller's certificate is not checked.",
            },
            "port": {
                "type": "integer", "label": "Port", "default": 80, "min": 1, "max": 65535,
                "advanced": True,
                "help": "80. With Use HTTPS on, 80 is taken as the controller's HTTPS port, 4443.",
            },
            "poll_interval": {
                "type": "integer", "label": "Poll Interval (seconds)", "default": 5, "min": 1,
                "max": 60, "advanced": True,
                "help": "How often data rates are read. Power, temperature and changes to what is "
                        "playing arrive on their own.",
            },
        },
        "state_variables": {
            "now_showing": {
                "type": "string", "label": "Now Showing", "cloud_priority": "high",
                "help": "What the pixels are doing in words: Live data, a scene's name, a color.",
            },
            "mode": {
                "type": "enum", "label": "Mode", "cloud_priority": "high",
                "values": [
                    {"value": "live", "label": "Live Data"},
                    {"value": "playback", "label": "Playback"},
                    {"value": "record", "label": "Recording"},
                    {"value": "test", "label": "Test Pattern"},
                ],
            },
            "content": {
                "type": "enum", "label": "Playback Content",
                "values": [
                    {"value": "none", "label": "None"},
                    {"value": "scene", "label": "Scene"},
                    {"value": "playlist", "label": "Playlist"},
                    {"value": "color", "label": "Color"},
                    {"value": "blank", "label": "Blank"},
                    {"value": "freeze", "label": "Frozen"},
                ],
            },
            "playing": {"type": "boolean", "label": "Playing", "control": True},
            "playback_paused": {"type": "boolean", "label": "Playback Paused", "control": True},
            "current_scene": {
                "type": "string", "label": "Current Scene", "control": True, "cloud_priority": "high",
                "help": "The scene or playlist playing. Blank when neither is.",
            },
            "current_scene_id": {
                "type": "string", "label": "Current Scene ID", "cloud_priority": "low",
                "help": "The ID of the scene or playlist playing. In a list that fills itself "
                        "with the scene names, use this as the selected row.",
            },
            "current_item": {
                "type": "integer", "label": "Playlist Position", "min": 0, "cloud_priority": "low",
                "help": "The position in the playlist of the item playing, 0 when no playlist is.",
            },
            "current_item_name": {
                "type": "string", "label": "Playlist Item", "cloud_priority": "low",
            },
            "elapsed_s": {
                "type": "integer", "label": "Elapsed Time", "unit": "s", "min": 0,
                "cloud_priority": "low",
                "help": "Seconds since playback or recording began.",
            },
            "recording": {"type": "boolean", "label": "Recording", "control": True, "cloud_priority": "high"},
            "recording_file": {
                "type": "string", "label": "Recording File", "cloud_priority": "low",
                "help": "The file being recorded, or the last one recorded.",
            },
            "intensity": {
                "type": "integer", "label": "Intensity", "unit": "%", "min": 0, "max": 100,
                "control": True, "cloud_priority": "high", "color_form": "brightness",
                "help": "The dimmer over every pixel output.",
            },
            "live_intensity": {
                "type": "integer", "label": "Live Intensity", "unit": "%", "min": 0, "max": 100,
                "cloud_priority": "low",
                "help": "The dimmer level arriving on the controller's live intensity channel, "
                        "when one is set up.",
            },
            "intensity_priority": {
                "type": "enum", "label": "Intensity Priority", "cloud_priority": "low",
                "values": [{"value": "low", "label": "Low"}, {"value": "high", "label": "High"}],
                "help": "Which dimmer applies while a live intensity channel is arriving. Low: the "
                        "channel. High: Intensity.",
            },
            "color": {
                "type": "string", "label": "Color", "control": True, "color_form": "code",
                "help": "The color showing now, as #RRGGBB. Empty while anything else is.",
            },
            "red": {"type": "integer", "label": "Red", "min": 0, "max": 255, "control": True, "cloud_priority": "low"},
            "green": {
                "type": "integer", "label": "Green", "min": 0, "max": 255, "control": True, "cloud_priority": "low",
            },
            "blue": {
                "type": "integer", "label": "Blue", "min": 0, "max": 255, "control": True, "cloud_priority": "low",
            },
            "white": {
                "type": "integer", "label": "White", "min": 0, "max": 255, "control": True, "cloud_priority": "low",
            },
            "fifth_color": {
                "type": "integer", "label": "Fifth Color", "min": 0, "max": 255, "control": True,
                "cloud_priority": "low", "help": "The X of RGBWX pixels, such as a second white.",
            },
            "scene_options": {
                "type": "string", "label": "Scenes and Playlists", "cloud_priority": "low",
                "help": "JSON list of the names on the card. Fills the scene pickers.",
            },
            "scene_count": {"type": "integer", "label": "Scenes on Card", "min": 0, "cloud_priority": "low"},
            "playlist_count": {"type": "integer", "label": "Playlists on Card", "min": 0, "cloud_priority": "low"},
            "input_voltage_v": {
                "type": "number", "label": "Input Voltage", "unit": "V", "min": 0, "max": 60, "step": 0.01,
                "cloud_priority": "high",
                "help": "The first power input's voltage. A model with several lists each one "
                        "under Power Inputs.",
            },
            "total_current_a": {
                "type": "number", "label": "Total Current", "unit": "A", "min": 0, "step": 0.001,
                "cloud_priority": "high",
                "help": "The current of every output added up. Blank on a model that does not "
                        "power the pixels.",
            },
            "total_power_w": {
                "type": "number", "label": "Total Power", "unit": "W", "min": 0, "step": 0.1,
                "cloud_priority": "high",
                "help": "Worked out from the measured voltage and current of every output. Blank "
                        "on a model that does not power the pixels.",
            },
            "output_fault": {
                "type": "boolean", "label": "Output Power Fault", "cloud_priority": "high",
                "help": "An output has cut its power for an overcurrent, has a blown fuse, or has "
                        "pixels set up but no power coming in. Last Error names it.",
            },
            "temperature_c": {
                "type": "number", "label": "Temperature", "unit": "°C", "min": -40, "max": 125, "step": 0.1,
                "cloud_priority": "high",
            },
            "temperature_f": {
                "type": "number", "label": "Temperature (F)", "unit": "°F", "min": -40, "max": 257, "step": 0.1,
                "cloud_priority": "low",
            },
            "temperature_min_c": {
                "type": "number", "label": "Lowest Temperature", "unit": "°C", "min": -40, "max": 125, "step": 0.1,
                "cloud_priority": "low",
            },
            "temperature_max_c": {
                "type": "number", "label": "Highest Temperature", "unit": "°C", "min": -40, "max": 125, "step": 0.1,
                "cloud_priority": "low",
            },
            "cpu_percent": {
                "type": "integer", "label": "CPU Usage", "unit": "%", "min": 0, "max": 100, "cloud_priority": "low",
            },
            "receiving_data": {
                "type": "boolean", "label": "Receiving Live Data", "cloud_priority": "high",
                "help": "Whether sACN, Art-Net or DMX data for the pixels is arriving.",
            },
            "input_frame_rate": {
                "type": "integer", "label": "Input Frame Rate", "unit": "fps", "min": 0, "cloud_priority": "low",
            },
            "output_frame_rate": {
                "type": "integer", "label": "Output Frame Rate", "unit": "fps", "min": 0, "cloud_priority": "low",
            },
            "universes_receiving": {
                "type": "integer", "label": "Universes Arriving", "min": 0, "cloud_priority": "low",
            },
            "universes_missing": {
                "type": "string", "label": "Universes Missing", "cloud_priority": "low",
                "help": "The universes the outputs use that are not arriving.",
            },
            "source_name": {
                "type": "string", "label": "Data Source Name", "cloud_priority": "low",
                "help": "The name the lighting console or software sends with its sACN data.",
            },
            "dropped_frames": {"type": "integer", "label": "Dropped Frames", "min": 0, "cloud_priority": "low"},
            "partial_frames": {
                "type": "integer", "label": "Partial Frames", "min": 0, "cloud_priority": "low",
                "help": "Frames that arrived with some of their universes missing.",
            },
            "ethernet_1_speed": {
                "type": "integer", "label": "Ethernet 1 Speed", "unit": "Mbps", "min": 0, "cloud_priority": "low",
                "help": "0 when nothing is connected.",
            },
            "ethernet_2_speed": {
                "type": "integer", "label": "Ethernet 2 Speed", "unit": "Mbps", "min": 0, "cloud_priority": "low",
                "help": "0 when nothing is connected.",
            },
            "card_status": {
                "type": "enum", "label": "microSD Card", "cloud_priority": "low",
                "values": [
                    {"value": "none", "label": "No Card"},
                    {"value": "ready", "label": "Ready"},
                    {"value": "formatting", "label": "Formatting"},
                    {"value": "unsupported", "label": "Not FAT32"},
                ],
            },
            "card_free_mb": {
                "type": "integer", "label": "Card Free Space", "unit": "MB", "min": 0, "cloud_priority": "low",
            },
            "card_used_mb": {
                "type": "integer", "label": "Card Used Space", "unit": "MB", "min": 0, "cloud_priority": "low",
            },
            "identifying": {
                "type": "boolean", "label": "Identifying", "cloud_priority": "low",
                "help": "The controller's status light is flashing so it can be found.",
            },
            "config_saved": {
                "type": "boolean", "label": "Configuration Saved", "cloud_priority": "low",
                "help": "Off when a change will be lost at the next restart.",
            },
            "nickname": {"type": "string", "label": "Controller Name", "cloud_priority": "low"},
            "status_lights": {"type": "boolean", "label": "Status Lights", "cloud_priority": "low"},
            "operator_enabled": {"type": "boolean", "label": "Operator Sign-In", "cloud_priority": "low"},
            "data_source": {"type": "string", "label": "Live Data Source", "cloud_priority": "low"},
            "input_format": {"type": "string", "label": "Input Format", "cloud_priority": "low"},
            "pixel_type": {"type": "string", "label": "Pixel Type", "cloud_priority": "low"},
            "pixel_type_options": {
                "type": "string", "label": "Pixel Types", "cloud_priority": "low",
                "help": "JSON list of the pixel types this firmware supports. Fills the pixel type picker.",
            },
            "color_type": {"type": "string", "label": "Color Type", "cloud_priority": "low"},
            "pixel_speed_khz": {
                "type": "integer", "label": "Pixel Speed", "unit": "kHz", "min": 0, "cloud_priority": "low",
            },
            "pixel_total": {"type": "integer", "label": "Pixels Set Up", "min": 0, "cloud_priority": "low"},
            "expanded_mode": {"type": "boolean", "label": "Expanded Mode", "cloud_priority": "low"},
            "span_universes": {"type": "boolean", "label": "Pixels Span Universes", "cloud_priority": "low"},
            "gamma_correction": {"type": "boolean", "label": "Gamma Correction", "cloud_priority": "low"},
            "gamma": {
                "type": "string", "label": "Gamma", "cloud_priority": "low",
                "help": "The gamma of each color in turn: red, green, blue, then white and the fifth color.",
            },
            "dithering": {"type": "boolean", "label": "Dithering", "cloud_priority": "low"},
            "color_balance": {
                "type": "string", "label": "Color Balance", "cloud_priority": "low",
                "help": "The level of each color in percent: red, green, blue, then white and the fifth color.",
            },
            "pixel_current": {
                "type": "string", "label": "Pixel Current Steps", "cloud_priority": "low",
                "help": "For pixels with a current setting: the step for all colors, or the step of each color.",
            },
            "drop_early_frames": {"type": "boolean", "label": "Drop Early Frames", "cloud_priority": "low"},
            "hold_last_frame": {"type": "boolean", "label": "Hold Last Frame", "cloud_priority": "low"},
            "during_playback": {"type": "string", "label": "Pixels During Playback", "cloud_priority": "low"},
            "live_intensity_channel": {
                "type": "string", "label": "Live Intensity Channel", "cloud_priority": "low",
                "help": "Where the live dimmer level comes from. Blank when none is set up.",
            },
            "model": {"type": "string", "label": "Model", "cloud_priority": "low"},
            "firmware_version": {"type": "string", "label": "Firmware Version", "cloud_priority": "low"},
            "hardware_version": {"type": "string", "label": "Hardware Version", "cloud_priority": "low"},
            "api_version": {"type": "string", "label": "API Version", "cloud_priority": "low"},
            "mac_address": {"type": "string", "label": "MAC Address", "cloud_priority": "low"},
            "ip_address": {"type": "string", "label": "IP Address", "cloud_priority": "low"},
            "ip_mode": {"type": "string", "label": "Address Mode", "cloud_priority": "low"},
            "last_error": {"type": "string", "label": "Last Error"},
        },
        "child_entity_types": {
            "scene": {
                "label": "Scene or Playlist",
                "label_plural": "Scenes and Playlists",
                "id_format": {"type": "string"},
                "state_variables": {
                    "name": {"type": "string", "label": "Name", "cloud_priority": "low"},
                    "kind": {
                        "type": "enum", "label": "Type", "cloud_priority": "low",
                        "values": [
                            {"value": "scene", "label": "Scene"},
                            {"value": "playlist", "label": "Playlist"},
                        ],
                    },
                    "playing": {"type": "boolean", "label": "Playing", "cloud_priority": "high"},
                    "duration_s": {
                        "type": "number", "label": "Length", "unit": "s", "min": 0, "step": 0.1,
                        "cloud_priority": "low",
                    },
                    "universes": {"type": "integer", "label": "Universes", "min": 0, "cloud_priority": "low"},
                    "damaged": {
                        "type": "boolean", "label": "Damaged", "cloud_priority": "low",
                        "help": "The controller cannot read this scene file.",
                    },
                    "size_kb": {"type": "integer", "label": "Size", "unit": "KB", "min": 0, "cloud_priority": "low"},
                    "operator_visible": {
                        "type": "boolean", "label": "Shown to Operator", "cloud_priority": "low",
                        "help": "Whether the operator's SHOWTime Dashboard lists it.",
                    },
                    "file": {"type": "string", "label": "File", "cloud_priority": "low"},
                },
                "summary_fields": ["name", "kind", "playing", "duration_s"],
                "label_field": "name",
            },
            "output": {
                "label": "Output",
                "label_plural": "Outputs",
                "id_format": {"type": "integer", "min": 1, "max": 510},
                "state_variables": {
                    "name": {"type": "string", "label": "Name", "cloud_priority": "low"},
                    "power_w": {
                        "type": "number", "label": "Power", "unit": "W", "min": 0, "step": 0.1,
                        "cloud_priority": "low",
                        "help": "Worked out from the voltage and current. In expanded mode two "
                                "outputs share a connector, and both show the connector's power.",
                    },
                    "current_a": {
                        "type": "number", "label": "Current", "unit": "A", "min": 0, "step": 0.001,
                        "cloud_priority": "low",
                    },
                    "voltage_v": {
                        "type": "number", "label": "Voltage", "unit": "V", "min": 0, "max": 60, "step": 0.01,
                        "cloud_priority": "low",
                    },
                    "power_status": {
                        "type": "enum", "label": "Power Status", "cloud_priority": "high",
                        "values": [
                            {"value": "good", "label": "Good"},
                            {"value": "no_power", "label": "No Power"},
                            {"value": "overcurrent", "label": "Overcurrent"},
                            {"value": "fuse_blown", "label": "Fuse Blown"},
                        ],
                    },
                    "intensity": {
                        "type": "integer", "label": "Intensity Limit", "unit": "%", "min": 0, "max": 100,
                        "control": True, "cloud_priority": "low",
                        "help": "How bright this output is at full intensity.",
                    },
                    "pixels": {"type": "integer", "label": "Pixels", "min": 0, "cloud_priority": "low"},
                    "universe": {
                        "type": "integer", "label": "Start Universe", "min": 0, "cloud_priority": "low",
                        "help": "Counted from 1. Art-Net universe 0 is 1 here.",
                    },
                    "channel": {"type": "integer", "label": "Start Channel", "min": 0, "cloud_priority": "low"},
                    "color_order": {"type": "string", "label": "Color Order", "cloud_priority": "low"},
                    "null_pixels": {"type": "integer", "label": "Null Pixels", "min": 0, "cloud_priority": "low"},
                    "group": {"type": "integer", "label": "Pixels per Group", "min": 0, "cloud_priority": "low"},
                    "zigzag": {"type": "integer", "label": "Zigzag Row Length", "min": 0, "cloud_priority": "low"},
                    "reverse": {"type": "boolean", "label": "Reversed", "cloud_priority": "low"},
                },
                "summary_fields": ["name", "pixels", "power_w", "power_status"],
                "label_field": "name",
            },
            "aux_port": {
                "label": "Aux Port",
                "label_plural": "Aux Ports",
                "id_format": {"type": "integer", "min": 1, "max": 255},
                "state_variables": {
                    "name": {"type": "string", "label": "Name", "cloud_priority": "low"},
                    "mode": {
                        "type": "enum", "label": "Mode", "cloud_priority": "low",
                        "values": [
                            {"value": "off", "label": "Off"},
                            {"value": "output", "label": "DMX512 Output"},
                            {"value": "input", "label": "DMX512 Input"},
                        ],
                    },
                    "intensity": {
                        "type": "integer", "label": "Intensity", "unit": "%", "min": 0, "max": 100,
                        "control": True, "cloud_priority": "low",
                    },
                    "live_intensity": {
                        "type": "integer", "label": "Live Intensity", "unit": "%", "min": 0, "max": 100,
                        "cloud_priority": "low",
                    },
                    "intensity_priority": {
                        "type": "enum", "label": "Intensity Priority", "cloud_priority": "low",
                        "values": [{"value": "low", "label": "Low"}, {"value": "high", "label": "High"}],
                    },
                    "receiving_data": {"type": "boolean", "label": "Receiving Data", "cloud_priority": "low"},
                    "input_frame_rate": {
                        "type": "integer", "label": "Input Frame Rate", "unit": "fps", "min": 0,
                        "cloud_priority": "low",
                    },
                    "output_frame_rate": {
                        "type": "integer", "label": "Output Frame Rate", "unit": "fps", "min": 0,
                        "cloud_priority": "low",
                    },
                    "data_source": {"type": "string", "label": "Data Source", "cloud_priority": "low"},
                    "universe": {"type": "integer", "label": "Universe", "min": 0, "cloud_priority": "low"},
                    "during_playback": {"type": "string", "label": "During Playback", "cloud_priority": "low"},
                    "hold_last_frame": {"type": "boolean", "label": "Hold Last Frame", "cloud_priority": "low"},
                },
                "summary_fields": ["name", "mode", "intensity"],
                "label_field": "name",
            },
            "power_input": {
                "label": "Power Input",
                "label_plural": "Power Inputs",
                "id_format": {"type": "integer", "min": 1, "max": 255},
                "state_variables": {
                    "voltage_v": {
                        "type": "number", "label": "Voltage", "unit": "V", "min": 0, "max": 60, "step": 0.01,
                        "cloud_priority": "low",
                    },
                },
                "summary_fields": ["voltage_v"],
            },
            "trigger": {
                "label": "Trigger",
                "label_plural": "Triggers",
                "id_format": {"type": "integer", "min": 1, "max": 25},
                "state_variables": {
                    "name": {"type": "string", "label": "Name", "cloud_priority": "low"},
                    "enabled": {"type": "boolean", "label": "Enabled", "control": True, "cloud_priority": "low"},
                    "event": {"type": "string", "label": "When", "cloud_priority": "low"},
                    "action": {"type": "string", "label": "Action", "cloud_priority": "low"},
                },
                "summary_fields": ["name", "enabled", "event", "action"],
                "label_field": "name",
            },
        },
        "device_settings": {
            "nickname": {
                "type": "string", "label": "Controller Name", "state_key": "nickname",
                "regex": "^.{0,63}$", "help": "The name shown on the controller's web page, up to 63 characters.",
            },
            "status_lights": {
                "type": "boolean", "label": "Status Lights", "state_key": "status_lights",
                "help": "Turn off to darken the status light and the network port lights.",
            },
            "operator_enabled": {
                "type": "boolean", "label": "Operator Sign-In", "state_key": "operator_enabled",
                "help": "Whether the operator user can sign in to the controller.",
            },
            "data_source": {
                "type": "enum", "label": "Live Data Source", "state_key": "data_source",
                "values": [
                    {"value": "sACN", "label": "sACN"},
                    {"value": "Art-Net", "label": "Art-Net"},
                    {"value": "Aux:1", "label": "DMX512 on Aux Port 1"},
                ],
                "help": "Where the pixels' live data comes from. DMX512 needs the aux port set to "
                        "input, and carries one universe.",
            },
            "input_format": {
                "type": "enum", "label": "Input Format", "state_key": "input_format",
                "values": [
                    {"value": "8Bit", "label": "8-bit"},
                    {"value": "16BitHL", "label": "16-bit, high byte first"},
                    {"value": "16BitLH", "label": "16-bit, low byte first"},
                ],
                "help": "16-bit uses two channels for each color, and needs a pixel type that takes it.",
            },
            "expanded_mode": {
                "type": "boolean", "label": "Expanded Mode", "state_key": "expanded_mode",
                "help": "Doubles the number of outputs by using each connector's clock pin for "
                        "data, with half the pixels on each. For pixels without a clock wire.",
            },
            "span_universes": {
                "type": "boolean", "label": "Pixels Span Universes", "state_key": "span_universes",
                "help": "Lets one pixel's channels run from the end of a universe into the next.",
            },
            "gamma_correction": {
                "type": "boolean", "label": "Gamma Correction", "state_key": "gamma_correction",
                "help": "Evens out how dimming looks to the eye. Set Gamma sets the amount.",
            },
            "dithering": {
                "type": "boolean", "label": "Dithering", "state_key": "dithering",
                "help": "Smooths low levels. Used with Gamma Correction on.",
            },
            "drop_early_frames": {
                "type": "boolean", "label": "Drop Early Frames", "state_key": "drop_early_frames",
                "help": "Skips a frame that arrives before the last one has gone out, which keeps "
                        "the outputs in step with the data.",
            },
            "hold_last_frame": {
                "type": "boolean", "label": "Hold Last Frame", "state_key": "hold_last_frame",
                "help": "When live data stops: on keeps the last picture, off goes dark.",
            },
            "during_playback": {
                "type": "enum", "label": "Pixels During Playback", "state_key": "during_playback",
                "values": [
                    {"value": "Play", "label": "Play the scene"},
                    {"value": "Live", "label": "Stay on live data"},
                    {"value": "Blank", "label": "Go dark"},
                    {"value": "Freeze", "label": "Freeze"},
                ],
                "help": "What the pixel outputs do while a scene plays. Use another choice for a "
                        "scene meant only for the aux port.",
            },
        },
        "commands": {
            # ── Playback ──
            "play_scene": {
                "label": "Play Scene",
                "params": {
                    "scene": {
                        "type": "string", "label": "Scene or Playlist", "required": True,
                        "options_state": "scene_options",
                        "help": "A name on the card, or a row's value from a list of the scene names. "
                                "A name can be typed before the scene is there.",
                    },
                    "times": {
                        "type": "integer", "label": "Times to Play", "min": 0, "max": 65535, "default": 0,
                        "help": "0 repeats until something else is chosen.",
                    },
                    "duration_s": {
                        "type": "number", "label": "Play For", "unit": "s", "min": 0, "max": 86400, "default": 0,
                        "help": "Stops after this long. 0 for no limit. For a scene, and not together "
                                "with Times to Play.",
                    },
                    "fade_s": {
                        "type": "number", "label": "Fade", "unit": "s", "min": 0, "max": 3600, "default": 0,
                    },
                },
                "sets": {"current_scene": "{scene}", "playing": True},
                "help": "Plays a scene or playlist from the microSD card. After a set number of "
                        "times or seconds the pixels go back to what they were doing before.",
            },
            "return_to_live": {
                "label": "Return to Live Data",
                "params": {
                    "fade_s": {
                        "type": "number", "label": "Fade", "unit": "s", "min": 0, "max": 3600, "default": 0,
                    },
                },
                "sets": {"mode": "live"},
                "help": "Ends playback, a color or a test pattern. The pixels follow the incoming "
                        "sACN, Art-Net or DMX data again, and stay dark when there is none.",
            },
            "stop": {
                "label": "Stop",
                "params": {
                    "fade_s": {
                        "type": "number", "label": "Fade", "unit": "s", "min": 0, "max": 3600, "default": 0,
                    },
                },
                "help": "Stops what is running. Something started for a set time or number of "
                        "times, or a recording, goes back to what was on before it. Anything else "
                        "goes back to live data.",
            },
            "show_color": {
                "label": "Show Color",
                "params": {
                    "color": {
                        "type": "string", "label": "Color", "required": True,
                        "pattern": "^#?[0-9A-Fa-f]{6}$", "color_form": "code",
                        "help": "Red, green and blue as six hex digits, such as #FF8000 for orange.",
                    },
                    "white": {
                        "type": "integer", "label": "White", "min": 0, "max": 255, "default": 0,
                        "help": "For RGBW and RGBWX pixels.",
                    },
                    "fifth_color": {
                        "type": "integer", "label": "Fifth Color", "min": 0, "max": 255, "default": 0,
                        "help": "For RGBWX pixels.",
                    },
                    "duration_s": {
                        "type": "number", "label": "Show For", "unit": "s", "min": 0, "max": 86400, "default": 0,
                        "help": "0 shows it until something else is chosen.",
                    },
                    "fade_s": {
                        "type": "number", "label": "Fade", "unit": "s", "min": 0, "max": 3600, "default": 0,
                    },
                },
                "sets": {"color": "{color}", "content": "color"},
                "help": "Turns every pixel to one color. No card is needed.",
            },
            "set_color_level": {
                "label": "Set Color Level",
                "params": {
                    "channel": {
                        "type": "enum", "label": "Color Channel", "required": True,
                        "values": [
                            {"value": "red", "label": "Red"},
                            {"value": "green", "label": "Green"},
                            {"value": "blue", "label": "Blue"},
                            {"value": "white", "label": "White"},
                            {"value": "fifth_color", "label": "Fifth Color"},
                        ],
                    },
                    "level": {"type": "integer", "label": "Level", "required": True, "min": 0, "max": 255},
                },
                "help": "Changes one part of the color and shows it, keeping the others. For red, "
                        "green, blue and white faders.",
            },
            "blank_outputs": {
                "label": "Blank Outputs",
                "params": {
                    "duration_s": {
                        "type": "number", "label": "For", "unit": "s", "min": 0, "max": 86400, "default": 0,
                        "help": "0 stays dark until something else is chosen.",
                    },
                    "fade_s": {
                        "type": "number", "label": "Fade", "unit": "s", "min": 0, "max": 3600, "default": 0,
                    },
                },
                "sets": {"content": "blank"},
                "help": "Turns every pixel off. Return to Live Data or Play Scene brings them back.",
            },
            "freeze_outputs": {
                "label": "Freeze Outputs",
                "params": {
                    "duration_s": {
                        "type": "number", "label": "For", "unit": "s", "min": 0, "max": 86400, "default": 0,
                        "help": "0 stays frozen until something else is chosen.",
                    },
                },
                "sets": {"content": "freeze"},
                "help": "Holds the pixels exactly as they are now.",
            },
            "pause_playback": {
                "label": "Pause",
                "params": {},
                "sets": {"playback_paused": True},
                "help": "Holds the scene or playlist where it is.",
            },
            "resume_playback": {
                "label": "Resume",
                "params": {},
                "sets": {"playback_paused": False},
                "help": "Carries on from where the scene or playlist was paused.",
            },
            "toggle_pause": {
                "label": "Pause or Resume",
                "params": {},
                "help": "Pauses what is playing, or resumes it when it is paused.",
            },
            "skip_item": {
                "label": "Skip in Playlist",
                "params": {
                    "direction": {
                        "type": "enum", "label": "To", "default": "next",
                        "values": [
                            {"value": "next", "label": "Next Item"},
                            {"value": "previous", "label": "Previous Item"},
                        ],
                    },
                    "scenes_only": {
                        "type": "boolean", "label": "Scenes Only", "default": False,
                        "help": "Passes over the colors, blanks and freezes in the playlist.",
                    },
                    "fade_s": {
                        "type": "number", "label": "Fade", "unit": "s", "min": 0, "max": 3600, "default": 0,
                    },
                },
                "help": "Moves to another item of the playlist that is playing.",
            },
            "restart_item": {
                "label": "Restart Item",
                "params": {},
                "help": "Plays the current scene, or the current item of the playlist, from its beginning.",
            },
            "restart_playback": {
                "label": "Restart From Beginning",
                "params": {},
                "help": "Plays the scene or the whole playlist from its beginning, or starts the "
                        "recording over.",
            },
            # ── Intensity ──
            "set_intensity": {
                "label": "Set Intensity",
                "params": {
                    "level": {
                        "type": "integer", "label": "Intensity", "required": True, "min": 0, "max": 100, "unit": "%",
                        "color_form": "brightness",
                    },
                    "fade_s": {
                        "type": "number", "label": "Fade", "unit": "s", "min": 0, "max": 3600, "default": 0,
                    },
                },
                "sets": {"intensity": "{level}"},
                "help": "Dims every pixel output together, whatever is playing.",
            },
            "raise_intensity": {
                "label": "Raise Intensity",
                "params": {
                    "step": {"type": "integer", "label": "Step", "min": 1, "max": 100, "default": 10, "unit": "%"},
                },
                "help": "Brightens every pixel output by one step.",
            },
            "lower_intensity": {
                "label": "Lower Intensity",
                "params": {
                    "step": {"type": "integer", "label": "Step", "min": 1, "max": 100, "default": 10, "unit": "%"},
                },
                "help": "Dims every pixel output by one step.",
            },
            "set_intensity_priority": {
                "label": "Set Intensity Priority",
                "params": {
                    "priority": {
                        "type": "enum", "label": "Priority", "required": True,
                        "values": [{"value": "low", "label": "Low"}, {"value": "high", "label": "High"}],
                    },
                },
                "sets": {"intensity_priority": "{priority}"},
                "help": "Chooses the dimmer that applies when the controller has a live intensity "
                        "channel. Low follows the channel, high follows Set Intensity.",
            },
            "set_aux_intensity": {
                "label": "Set Aux Port Intensity",
                "params": {
                    "aux_port": {"type": "child_id", "child_type": "aux_port", "label": "Aux Port", "required": True},
                    "level": {
                        "type": "integer", "label": "Intensity", "required": True, "min": 0, "max": 100, "unit": "%",
                    },
                    "fade_s": {
                        "type": "number", "label": "Fade", "unit": "s", "min": 0, "max": 3600, "default": 0,
                    },
                },
                "help": "Dims the DMX512 fixtures on an aux port that is set to output.",
            },
            "set_aux_intensity_priority": {
                "label": "Set Aux Port Intensity Priority",
                "params": {
                    "aux_port": {"type": "child_id", "child_type": "aux_port", "label": "Aux Port", "required": True},
                    "priority": {
                        "type": "enum", "label": "Priority", "required": True,
                        "values": [{"value": "low", "label": "Low"}, {"value": "high", "label": "High"}],
                    },
                },
                "help": "The same choice as Set Intensity Priority, for an aux port.",
            },
            "set_output_intensity": {
                "label": "Set Output Intensity Limit",
                "params": {
                    "output": {"type": "child_id", "child_type": "output", "label": "Output", "required": True},
                    "level": {
                        "type": "integer", "label": "Intensity Limit", "required": True, "min": 0, "max": 100,
                        "unit": "%",
                    },
                },
                "help": "Dims one output below the others. It lasts until the controller restarts; "
                        "Save Configuration keeps it.",
            },
            # ── Recording and files ──
            "start_recording": {
                "label": "Start Recording",
                "params": {
                    "name": {
                        "type": "string", "label": "Scene Name", "default": "",
                        "help": "A scene of the same name is replaced. Blank lets the controller "
                                "pick one, such as Auto-00001.",
                    },
                    "duration_s": {
                        "type": "number", "label": "Record For", "unit": "s", "min": 0, "max": 86400, "default": 0,
                        "help": "0 records until Stop.",
                    },
                    "wait_for_change": {
                        "type": "boolean", "label": "Wait for the Data to Change", "default": False,
                        "help": "Starts at the first change in the incoming data.",
                    },
                },
                "sets": {"recording": True},
                "help": "Records the incoming live data to a new scene on the card. Stop ends it.",
            },
            "start_cued_recording": {
                "label": "Start Cued Recording",
                "params": {
                    "name": {"type": "string", "label": "Scene Name", "default": ""},
                    "universe": {"type": "integer", "label": "Cue Universe", "required": True, "min": 1, "max": 63999},
                    "channel": {"type": "integer", "label": "Cue Channel", "required": True, "min": 1, "max": 512},
                    "start_from": {
                        "type": "integer", "label": "Start From", "min": 0, "max": 255, "default": 128,
                        "help": "Recording starts when the cue channel is from this level...",
                    },
                    "start_to": {
                        "type": "integer", "label": "Start To", "min": 0, "max": 255, "default": 255,
                        "help": "...to this one.",
                    },
                    "stop_from": {
                        "type": "integer", "label": "Stop From", "min": 0, "max": 255, "default": 0,
                        "help": "Recording stops when the cue channel is from this level...",
                    },
                    "stop_to": {
                        "type": "integer", "label": "Stop To", "min": 0, "max": 255, "default": 127,
                        "help": "...to this one.",
                    },
                    "stop_count": {
                        "type": "integer", "label": "Stop After", "min": 0, "max": 65535, "default": 0,
                        "help": "How many times the channel has to reach the stop level. 0 stops at the first.",
                    },
                },
                "sets": {"recording": True},
                "help": "Records a scene between two levels of a DMX channel, so a lighting console "
                        "can mark exactly where it starts and ends. The cue channel comes from the "
                        "controller's live data source.",
            },
            "upload_scene": {
                "label": "Upload Scene",
                "params": {
                    "file": {
                        "type": "file", "label": "Scene or Playlist File", "required": True,
                        "accept": [".scn", ".pl"],
                    },
                },
                "help": "Copies a scene (.scn) or playlist (.pl) to the card. A file of the same "
                        "name is replaced.",
            },
            "download_scene": {
                "label": "Download Scene",
                "params": {
                    "scene": {
                        "type": "string", "label": "Scene or Playlist", "required": True,
                        "options_state": "scene_options",
                    },
                },
                "returns_file": True,
                "help": "Copies a scene or playlist from the card, to keep or to put on another PixLite.",
            },
            "rename_scene": {
                "label": "Rename Scene",
                "params": {
                    "scene": {
                        "type": "string", "label": "Scene or Playlist", "required": True,
                        "options_state": "scene_options",
                    },
                    "new_name": {"type": "string", "label": "New Name", "required": True},
                },
                "help": "Renames a scene or playlist on the card. Playlists and buttons that play "
                        "it by its old name need changing too.",
            },
            "delete_scene": {
                "label": "Delete Scene",
                "params": {
                    "scene": {
                        "type": "string", "label": "Scene or Playlist", "required": True,
                        "options_state": "scene_options",
                    },
                },
                "confirm": "Deletes the scene or playlist from the card. It cannot be recovered.",
                "help": "Deletes a scene or playlist from the card.",
            },
            "set_scene_visibility": {
                "label": "Show Scene to Operator",
                "params": {
                    "scene": {
                        "type": "string", "label": "Scene or Playlist", "required": True,
                        "options_state": "scene_options",
                    },
                    "visible": {"type": "boolean", "label": "Shown", "required": True},
                },
                "help": "Shows a scene or playlist on the operator's SHOWTime Dashboard, or hides "
                        "it there. OpenAVC can play it either way.",
            },
            "format_card": {
                "label": "Format microSD Card",
                "params": {},
                "confirm": "Erases every scene, playlist and other file on the controller's microSD card.",
                "help": "Formats the card as FAT32, the only format the controller reads.",
            },
            # ── Outputs, aux ports and triggers ──
            "run_test_pattern": {
                "label": "Run Test Pattern",
                "params": {
                    "pattern": {
                        "type": "enum", "label": "Pattern", "default": "cycle",
                        "values": [
                            {"value": "cycle", "label": "Red, Green, Blue, White in Turn"},
                            {"value": "fade", "label": "Color Fade"},
                            {"value": "color", "label": "One Color"},
                        ],
                    },
                    "output": {
                        "type": "integer", "label": "Output", "min": 0, "max": 510, "default": 0,
                        "help": "0 tests every output. With one chosen, the others go dark.",
                    },
                    "pixel": {
                        "type": "integer", "label": "Pixel", "min": 0, "max": 1020, "default": 0,
                        "help": "0 tests every pixel. With one chosen, only that pixel lights.",
                    },
                    "color": {
                        "type": "string", "label": "Color", "default": "#FFFFFF",
                        "pattern": "^#?[0-9A-Fa-f]{6}$", "color_form": "code", "help": "For One Color.",
                    },
                },
                "sets": {"mode": "test"},
                "help": "Lights the pixels without any incoming data, to check the wiring. Return "
                        "to Live Data ends it.",
            },
            "configure_output": {
                "label": "Configure Output",
                "params": {
                    "output": {"type": "child_id", "child_type": "output", "label": "Output", "required": True},
                    "name": {"type": "string", "label": "Name", "help": "Up to 31 characters."},
                    "pixels": {
                        "type": "integer", "label": "Pixels", "min": 0, "max": 1020,
                        "help": "The pixels wired to this output. 0 for an unused one.",
                    },
                    "universe": {
                        "type": "integer", "label": "Start Universe", "min": 1, "max": 63999,
                        "help": "Counted from 1. Enter 1 for Art-Net universe 0.",
                    },
                    "channel": {"type": "integer", "label": "Start Channel", "min": 1, "max": 512},
                    "color_order": {
                        "type": "string", "label": "Color Order", "pattern": "^[RGBWXrgbwx]{3,5}$",
                        "help": "The order the pixels are wired in, such as GRB.",
                    },
                    "null_pixels": {
                        "type": "integer", "label": "Null Pixels", "min": 0, "max": 1020,
                        "help": "Pixels at the start to keep dark.",
                    },
                    "group": {
                        "type": "integer", "label": "Pixels per Group", "min": 1, "max": 1020,
                        "help": "How many pixels act as one. 1 for no grouping.",
                    },
                    "zigzag": {
                        "type": "integer", "label": "Zigzag Row Length", "min": 1, "max": 1020,
                        "help": "The row length of a matrix wired back and forth. 1 for a straight run.",
                    },
                    "reverse": {
                        "type": "boolean", "label": "Reversed", "help": "Starts from the far end of the run.",
                    },
                    "intensity": {
                        "type": "integer", "label": "Intensity Limit", "min": 0, "max": 100, "unit": "%",
                    },
                },
                "help": "Sets up one output and saves it. Anything left blank stays as it is.",
            },
            "configure_aux_port": {
                "label": "Configure Aux Port",
                "params": {
                    "aux_port": {"type": "child_id", "child_type": "aux_port", "label": "Aux Port", "required": True},
                    "mode": {
                        "type": "enum", "label": "Mode",
                        "values": [
                            {"value": "off", "label": "Off"},
                            {"value": "output", "label": "DMX512 Output"},
                            {"value": "input", "label": "DMX512 Input"},
                        ],
                    },
                    "data_source": {"type": "enum", "label": "Data Source", "values": ["sACN", "Art-Net"]},
                    "universe": {
                        "type": "integer", "label": "Universe", "min": 1, "max": 63999,
                        "help": "Counted from 1. Enter 1 for Art-Net universe 0.",
                    },
                    "during_playback": {
                        "type": "enum", "label": "During Playback",
                        "values": [
                            {"value": "Play", "label": "Play the scene"},
                            {"value": "Live", "label": "Stay on live data"},
                            {"value": "Blank", "label": "Go dark"},
                            {"value": "Freeze", "label": "Freeze"},
                        ],
                    },
                    "hold_last_frame": {
                        "type": "boolean", "label": "Hold Last Frame",
                        "help": "When live data stops: on keeps the last levels, off goes dark.",
                    },
                    "color_type": {
                        "type": "enum", "label": "Fixture Color Type", "values": ["RGB", "RGBW", "RGBWX"],
                        "help": "Used when a color is shown.",
                    },
                    "color_order": {
                        "type": "string", "label": "Fixture Color Order", "pattern": "^[RGBWXrgbwx]{3,5}$",
                    },
                    "input_format": {
                        "type": "enum", "label": "Fixture Resolution",
                        "values": [
                            {"value": "8Bit", "label": "8-bit"},
                            {"value": "16BitHL", "label": "16-bit, high byte first"},
                            {"value": "16BitLH", "label": "16-bit, low byte first"},
                        ],
                    },
                },
                "help": "Sets up one aux port and saves it. Anything left blank stays as it is.",
            },
            "set_live_intensity": {
                "label": "Set Live Intensity Channel",
                "params": {
                    "target": {
                        "type": "string", "label": "Dims", "default": "pixels",
                        "pattern": "^(pixels|aux [0-9]{1,3})$",
                        "help": "pixels, or an aux port such as aux 1.",
                    },
                    "source": {
                        "type": "enum", "label": "Source", "required": True,
                        "values": [
                            {"value": "off", "label": "Off"},
                            {"value": "sACN", "label": "sACN"},
                            {"value": "Art-Net", "label": "Art-Net"},
                            {"value": "Aux:1", "label": "DMX512 on Aux Port 1"},
                        ],
                    },
                    "universe": {"type": "integer", "label": "Universe", "min": 1, "max": 63999, "default": 1},
                    "channel": {"type": "integer", "label": "Channel", "min": 1, "max": 512, "default": 1},
                },
                "help": "Lets one DMX channel dim the pixels or an aux port, and saves it.",
            },
            "set_trigger_enabled": {
                "label": "Enable or Disable Trigger",
                "params": {
                    "trigger": {"type": "child_id", "child_type": "trigger", "label": "Trigger", "required": True},
                    "enabled": {"type": "boolean", "label": "Enabled", "required": True},
                },
                "help": "Turns one of the controller's triggers on or off and saves it. Triggers "
                        "are created on the controller's web page.",
            },
            # ── Pixels ──
            "set_pixel_type": {
                "label": "Set Pixel Type",
                "params": {
                    "pixel_type": {
                        "type": "string", "label": "Pixel Type", "required": True,
                        "options_state": "pixel_type_options",
                        "help": "The chip in the pixels, such as WS2811.",
                    },
                    "color_type": {
                        "type": "enum", "label": "Color Type", "values": ["RGB", "RGBW", "RGBWX"],
                        "help": "Left blank, stays as it is when the pixel type allows.",
                    },
                    "speed_khz": {
                        "type": "integer", "label": "Speed", "unit": "kHz", "min": 1, "max": 100000,
                        "help": "Left blank, stays as it is when the pixel type allows, or takes its "
                                "highest. A lower speed can help over a long cable.",
                    },
                },
                "sets": {"pixel_type": "{pixel_type}"},
                "help": "Sets the type of pixel on every output and saves it.",
            },
            "set_gamma": {
                "label": "Set Gamma",
                "params": {
                    "red": {"type": "number", "label": "Red", "min": 1, "max": 3, "decimals": 1},
                    "green": {"type": "number", "label": "Green", "min": 1, "max": 3, "decimals": 1},
                    "blue": {"type": "number", "label": "Blue", "min": 1, "max": 3, "decimals": 1},
                    "white": {"type": "number", "label": "White", "min": 1, "max": 3, "decimals": 1},
                    "fifth_color": {"type": "number", "label": "Fifth Color", "min": 1, "max": 3, "decimals": 1},
                },
                "help": "Sets the gamma of each color, 1.0 to 3.0, and saves it. Anything left "
                        "blank stays as it is. Used with Gamma Correction on.",
            },
            "set_color_balance": {
                "label": "Set Color Balance",
                "params": {
                    "red": {"type": "integer", "label": "Red", "min": 0, "max": 100, "unit": "%"},
                    "green": {"type": "integer", "label": "Green", "min": 0, "max": 100, "unit": "%"},
                    "blue": {"type": "integer", "label": "Blue", "min": 0, "max": 100, "unit": "%"},
                    "white": {"type": "integer", "label": "White", "min": 0, "max": 100, "unit": "%"},
                    "fifth_color": {"type": "integer", "label": "Fifth Color", "min": 0, "max": 100, "unit": "%"},
                },
                "help": "Scales each color on every output to correct the white point, and saves "
                        "it. Anything left blank stays as it is.",
            },
            "set_pixel_current": {
                "label": "Set Pixel Current",
                "params": {
                    "level": {
                        "type": "integer", "label": "All Colors", "min": 0, "max": 255,
                        "help": "For a pixel type with one setting for all colors.",
                    },
                    "red": {"type": "integer", "label": "Red", "min": 0, "max": 255},
                    "green": {"type": "integer", "label": "Green", "min": 0, "max": 255},
                    "blue": {"type": "integer", "label": "Blue", "min": 0, "max": 255},
                    "white": {"type": "integer", "label": "White", "min": 0, "max": 255},
                    "fifth_color": {"type": "integer", "label": "Fifth Color", "min": 0, "max": 255},
                },
                "help": "Sets the drive current step of pixels that have one, and saves it. "
                        "Anything left blank stays as it is.",
            },
            # ── Controller ──
            "identify": {
                "label": "Identify",
                "params": {
                    "duration_s": {
                        "type": "integer", "label": "Flash For", "unit": "s", "min": 0, "max": 120, "default": 15,
                        "help": "0 stops it.",
                    },
                },
                "help": "Flashes the controller's status light so it can be found.",
            },
            "save_configuration": {
                "label": "Save Configuration",
                "params": {},
                "sets": {"config_saved": True},
                "help": "Keeps the changes made since the last save through a restart.",
            },
            "revert_configuration": {
                "label": "Revert Configuration",
                "params": {},
                "sets": {"config_saved": True},
                "help": "Goes back to the last saved configuration.",
            },
            "export_configuration": {
                "label": "Export Configuration",
                "params": {},
                "returns_file": True,
                "help": "Downloads the controller's configuration, in the file its web page also "
                        "imports. It carries the passwords in coded form: keep it somewhere safe.",
            },
            "import_configuration": {
                "label": "Import Configuration",
                "params": {
                    "file": {
                        "type": "file", "label": "Configuration File", "required": True, "accept": [".json"],
                        "max_bytes": 1048576,
                    },
                    "keep_address": {
                        "type": "boolean", "label": "Keep This Address and Name", "default": True,
                        "help": "Off also takes the network settings and the name in the file.",
                    },
                },
                "confirm": "Replaces the controller's configuration, its passwords included, with "
                           "the one in the file.",
                "help": "Loads a configuration exported here or on the controller's web page, and "
                        "saves it. A file from another PixLite Mk3 model is adapted by the controller.",
            },
            "set_network": {
                "label": "Set Network Address",
                "params": {
                    "mode": {
                        "type": "enum", "label": "Address Mode", "required": True,
                        "values": [
                            {"value": "dhcp", "label": "DHCP"},
                            {"value": "static", "label": "Static"},
                        ],
                    },
                    "ip_address": {
                        "type": "string", "label": "IP Address", "pattern": "^([0-9]{1,3}[.]){3}[0-9]{1,3}$",
                    },
                    "netmask": {
                        "type": "string", "label": "Subnet Mask", "default": "255.255.255.0",
                        "pattern": "^([0-9]{1,3}[.]){3}[0-9]{1,3}$",
                    },
                    "gateway": {
                        "type": "string", "label": "Gateway", "default": "0.0.0.0",
                        "pattern": "^([0-9]{1,3}[.]){3}[0-9]{1,3}$", "help": "0.0.0.0 for none.",
                    },
                },
                "confirm": "Changes the controller's address. OpenAVC loses the connection until this "
                           "device's IP Address is changed to match.",
                "help": "Changes how the controller gets its address, and saves it. The three "
                        "addresses are for Static.",
            },
            "reset_statistics": {
                "label": "Reset Statistics",
                "params": {},
                "help": "Sets the frame counters and the lowest and highest temperature back to the start.",
            },
            "restart": {
                "label": "Restart Controller",
                "params": {},
                "restarts_device_for": 15,
                "confirm": "The pixels go dark while the controller restarts.",
                "help": "Restarts the controller. It is back in a few seconds.",
            },
            "factory_reset": {
                "label": "Factory Reset",
                "params": {},
                "restarts_device_for": 15,
                "confirm": "Erases the controller's whole configuration, passwords included, and "
                           "returns it to DHCP. The files on the card stay.",
                "help": "Returns every setting to its factory value.",
            },
            "refresh": {
                "label": "Refresh",
                "params": {},
                "help": "Reads everything from the controller again.",
            },
        },
        "quick_actions": ["play_scene", "return_to_live", "blank_outputs", "show_color", "set_intensity"],
        "actions": [{"id": "refresh", "kind": "command", "icon": "refresh-cw"}],
    }

    HEALTH_FAULT_MESSAGE = "The PixLite stopped answering status requests."

    def __init__(self, device_id: str, config: dict[str, Any], state: Any, events: Any) -> None:
        super().__init__(device_id, config, state, events)
        self._ws: Any = None
        self._reader_task: asyncio.Task | None = None
        # The request in flight: its name, its id and the reply awaited. The
        # lock keeps it to one, which is all the controller takes.
        self._awaiting: tuple[str, int, asyncio.Future] | None = None
        self._request_lock = asyncio.Lock()
        self._request_id = 0
        self._api_minor = API_MINOR
        self._closing = False
        # What the controller last reported of itself.
        self._constants: dict[str, Any] = {}
        self._pixel_types: dict[str, dict[str, Any]] = {}
        self._config: dict[str, Any] = {}
        self._status: dict[str, Any] = {}
        self._statistics: dict[str, Any] = {}
        self._scenes = SceneFiles()
        # (file, size) -> the length and universes the controller read from
        # it, asked once for each file.
        self._scene_details: dict[tuple[str, int], dict[str, Any]] = {}
        self._files_due = False
        self._files_task: asyncio.Task | None = None

    # ── Connection ──

    def _address(self, scheme: str) -> str:
        host = str(self.config.get("host") or "").strip()
        port = _int(self.config.get("port"), 80)
        if self._secure() and port == 80:
            port = HTTPS_PORT
        host = f"[{host}]" if ":" in host else host
        return f"{scheme}{'s' if self._secure() else ''}://{host}:{port}"

    def _secure(self) -> bool:
        return bool(self.config.get("ssl"))

    def _tls(self) -> ssl.SSLContext | None:
        """The controller's certificate names its MAC address and is signed by
        Advatek's own authority, so it can never match the address dialed."""
        if not self._secure():
            return None
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context

    def _user(self) -> str:
        return str(self.config.get("username") or "admin")

    def _credentials(self) -> str:
        hashed = password_hash(str(self.config.get("password") or ""))
        self.redact_in_log(hashed)
        return f"user={self._user()}&auth={hashed}"

    def _web_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(verify=self._tls() or False, timeout=REQUEST_TIMEOUT_S)

    async def _pre_connect(self) -> None:
        self._closing = False
        if not str(self.config.get("host") or "").strip():
            raise ConnectionFaultError("No IP address is set for the PixLite.", code="invalid_config")

    async def _create_transport(self, transport_type: str) -> None:
        self._api_minor = await self._agree_version()
        ip = self.local_address()
        # The controller does not answer Ping frames or take compression.
        self._ws = await websockets.connect(
            f"{self._address('ws')}/{API_MAJOR}.{self._api_minor}?{self._credentials()}",
            local_addr=(ip, 0) if ip else None,
            ssl=self._tls(),
            open_timeout=REQUEST_TIMEOUT_S,
            close_timeout=2,
            ping_interval=None,
            compression=None,
            max_size=None,
        )

    async def _agree_version(self) -> int:
        """The newest API minor version both sides speak. The version request
        needs no sign-in on any controller."""
        reply = await self._ask_version()
        try:
            result = reply.json()["result"]
            offered = [entry["min"] for entry in result["apiVer"] if entry["maj"] == API_MAJOR]
        except (ValueError, KeyError, TypeError) as exc:
            raise ConnectionError("The device at this address is not a PixLite Mk3 controller.") from exc
        if not offered:
            raise ConnectionError(
                "This PixLite's firmware has a newer control protocol than this driver supports.")
        lowest, highest = min(offered[0]), max(offered[0])
        return max(lowest, min(API_MINOR, highest))

    async def _ask_version(self) -> httpx.Response:
        # A timeout carries no words of its own, so it is named here.
        host = str(self.config.get("host")).strip()
        try:
            async with self._web_client() as client:
                return await client.get(f"{self._address('http')}/ver")
        except httpx.ConnectTimeout as exc:
            raise ConnectionFaultError(
                f"Can't reach the PixLite at {host}. Check the IP address, and the controller's "
                "power and network cable.", code="unreachable") from exc
        except httpx.TimeoutException as exc:
            raise ConnectionFaultError(
                f"The device at {host} does not answer as a PixLite Mk3.", code="no_response") from exc

    async def _post_connect(self) -> None:
        """Prove the sign-in before anything else reads the socket: a refused
        one is a normal upgrade followed by a close."""
        try:
            await self._send(self._message("statusRead", 0, {"path": [""]}))
            while "resp" not in json.loads(await asyncio.wait_for(self._receive(), REQUEST_TIMEOUT_S)):
                pass  # a change pushed meanwhile: the full read that follows has it
        except websockets.exceptions.ConnectionClosed as exc:
            if _close_code(exc) == CLOSE_SIGN_IN_REFUSED:
                who = "operator" if self._user() == "oper" else "administrator"
                raise ConnectionFaultError(
                    f"The PixLite refused the {who} password.", code="auth_failed") from exc
            raise ConnectionError("The PixLite closed the connection at sign-in.") from exc
        self._reader_task = asyncio.create_task(self._read_loop(self._ws))

    async def _initial_sync(self) -> None:
        await self._read_everything()

    def _link_alive(self) -> bool:
        return getattr(getattr(self._ws, "state", None), "name", "") == "OPEN"

    async def disconnect(self) -> None:
        self._closing = True
        await super().disconnect()

    def _handle_transport_disconnect(self) -> None:
        self._drop_request()
        self._ws = None
        super()._handle_transport_disconnect()

    async def _close_session(self) -> None:
        self._drop_request()
        reader, self._reader_task = self._reader_task, None
        if reader is not None and reader is not asyncio.current_task():
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        self._files_task = None
        socket, self._ws = self._ws, None
        if socket is not None:
            await asyncio.gather(socket.close(), return_exceptions=True)

    async def _liveness_probe(self) -> None:
        try:
            await self._request("statusRead", {"path": ["mode"]})
        except PixliteError:
            pass  # a refusal is an answer

    # ── Requests ──

    async def _send(self, message: str | bytes) -> None:
        self._note_traffic("tx", message)
        await self._ws.send(message)

    async def _receive(self) -> str | bytes:
        message = await self._ws.recv()
        self._note_traffic("rx", message)
        return message

    def _note_traffic(self, direction: str, message: str | bytes) -> None:
        if isinstance(message, str):
            message = USER_KEY.sub(r"\1***", message)
        self.record_traffic(direction, message)

    @staticmethod
    def _message(name: str, request_id: int, params: dict[str, Any] | None) -> str:
        message: dict[str, Any] = {"req": name, "id": request_id}
        if params:
            message["params"] = params
        # No spaces, and letters as they are: the controller reads \" and \\
        # but no other escape is documented.
        return json.dumps(message, separators=(",", ":"), ensure_ascii=False)

    async def _request(self, name: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send one request and return its ``result``. Raises PixliteError
        with the controller's own words when it refuses."""
        needed = REQUEST_SINCE.get(name, 0)
        if needed > self._api_minor:
            raise self._too_old(needed)
        return await self._exchange(name, lambda number: self._message(name, number, params))

    async def _exchange(self, name: str, build: Any) -> dict[str, Any]:
        async with self._request_lock:
            if self._ws is None:
                raise ConnectionError("The PixLite is not connected.")
            self._request_id += 1
            reply = asyncio.get_running_loop().create_future()
            self._awaiting = (name, self._request_id, reply)
            try:
                await self._send(build(self._request_id))
                answer = await asyncio.wait_for(reply, REQUEST_TIMEOUT_S)
            except TimeoutError as exc:
                raise TimeoutError(f"The PixLite did not answer ({name}).") from exc
            except websockets.exceptions.ConnectionClosed as exc:
                raise ConnectionError("The connection to the PixLite dropped.") from exc
            finally:
                self._awaiting = None
        return _result_of(answer)

    def _drop_request(self) -> None:
        awaiting, self._awaiting = self._awaiting, None
        if awaiting is not None and not awaiting[2].done():
            awaiting[2].set_exception(ConnectionError("The connection to the PixLite dropped."))

    @staticmethod
    def _too_old(minor: int) -> CommandRefusedError:
        return CommandRefusedError(
            f"This PixLite's firmware is too old for that. It needs firmware with API {API_MAJOR}.{minor} or later.")

    async def _command(self, name: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """A request made for a person: a refusal reaches them in the
        controller's words, and what the reply reports is applied."""
        try:
            result = await self._request(name, params)
        except PixliteError as exc:
            raise CommandRefusedError(exc.for_people) from exc
        if "status" in result:
            self._apply_status(result["status"])
        if "config" in result:
            self._apply_config(result["config"], result.get("saved"))
        if name in STATUS_NOT_IN_REPLY:
            await self._read_status()
        return result

    async def _read_status(self) -> None:
        self._apply_status((await self._request("statusRead", {"path": [""]}))["status"])

    # ── What the controller sends ──

    async def _read_loop(self, socket: Any) -> None:
        why = "The PixLite closed the connection."
        try:
            async for raw in socket:
                self._note_traffic("rx", raw)
                self._take_message(raw)
        except websockets.exceptions.ConnectionClosed as exc:
            if _close_code(exc) is None:  # no goodbye: a cable or a power cut
                why = "The connection to the PixLite dropped."
        if not self._closing and socket is self._ws:
            if self.last_fault is None:
                self._stash_fault("transport_disconnected", why)
            self._handle_transport_disconnect()

    def _take_message(self, raw: str | bytes) -> None:
        try:
            message = json.loads(raw)
        except ValueError:
            log.debug(f"[{self.device_id}] A message that is not JSON was skipped")
            return
        if "resp" in message:
            self._take_reply(message)
            return
        handler = self._NOTICES.get(str(message.get("notify")))
        if handler is None:
            return
        try:
            handler(self, message)
        except (AttributeError, KeyError, TypeError, ValueError):
            log.warning(f"[{self.device_id}] Could not read a {message.get('notify')} notice", exc_info=True)

    def _take_reply(self, message: dict[str, Any]) -> None:
        """Hand a reply to the request waiting for it. One that comes after
        its request gave up has another id and is dropped. A request the
        operator may not make is refused with no id at all (an A4-S on
        3.15.0), so that one is known by its name."""
        if self._awaiting is None:
            return
        name, number, reply = self._awaiting
        answers = message.get("id") == number or ("id" not in message and message["resp"] == name)
        if answers and not reply.done():
            reply.set_result(message)

    def _on_status(self, message: dict[str, Any]) -> None:
        self._apply_status(message["params"]["status"])

    def _on_config(self, message: dict[str, Any]) -> None:
        self._apply_config(message["params"]["config"], message["params"].get("saved"))

    def _on_files(self, message: dict[str, Any]) -> None:
        self._files_due = True
        self._read_files_if_due()

    def _on_disconnect(self, message: dict[str, Any]) -> None:
        # The document puts the reason under params; an A4-S on 3.15.0 sends
        # it beside notify.
        reason = message.get("reason") or (message.get("params") or {}).get("reason") or {}
        text = DISCONNECT_REASONS.get(_int(reason.get("code"), -1)) or str(reason.get("msg") or "")
        self._stash_fault("transport_disconnected", text or "The PixLite closed the connection.")

    def _on_statistics(self, message: dict[str, Any]) -> None:
        self._statistics.update(message["params"]["statistic"])
        self._apply_power()
        self._apply_device()
        self._apply_faults()

    _NOTICES = {
        "statusChange": _on_status,
        "configChange": _on_config,
        "fileChange": _on_files,
        "disconnect": _on_disconnect,
        "statisticSub": _on_statistics,
    }

    # ── Reading everything ──

    async def _read_everything(self) -> None:
        self._apply_constants((await self._request("constantRead", {"path": [""]}))["constant"])
        config = await self._request("configRead", {"path": [""]})
        self._apply_config(config["config"], config.get("saved"))
        await self.poll()
        await self._follow_power()
        if self._api_minor >= REQUEST_SINCE["fileList"]:
            await self._list_files()
            self._files_task = self.spawn_task(self._behind(self._read_scene_details()))

    async def poll(self) -> None:
        readings = await self._request("statisticRead", {"path": [""]})
        self._statistics = readings["statistic"]
        self._apply_statistics()
        await self._read_status()
        self._apply_faults()

    async def _follow_power(self) -> None:
        """Ask for the power, fuses and temperature every second. A controller
        that refuses still has them read by the poll."""
        try:
            await self._request("statisticSub", {"sub": True, "period": 1, "path": EVERY_SECOND})
        except PixliteError as exc:
            log.debug(f"[{self.device_id}] No readings every second: {exc.for_people}")

    def _apply_faults(self) -> None:
        self.set_state("last_error", " ".join(self._standing_faults()))

    async def refresh_children(self) -> None:
        await self._read_everything()

    def _standing_faults(self) -> list[str]:
        """What is wrong at the controller now, in words."""
        faults = [
            f"{self.get_child_state('output', number).get('name')} {word}."
            for number, word in self._faulty_outputs()
        ]
        error = (self._status.get("state") or {}).get("err") or {}
        diagnostic = self._statistics.get("diag") or {}
        faults += [str(text) for text in (error.get("msg"), diagnostic.get("err")) if text]
        if self.get_state("card_status") == "unsupported":
            faults.append("The microSD card is not FAT32. Format it to use it.")
        return faults

    def _faulty_outputs(self) -> list[tuple[int, str]]:
        words = {
            "overcurrent": "has cut its power for an overcurrent",
            "fuse_blown": "has a blown fuse",
            "no_power": "has pixels set up but no power coming in",
        }
        faulty = []
        for number in self.list_children("output"):
            output = self.get_child_state("output", number)
            status = output.get("power_status")
            unused = status == "no_power" and not output.get("pixels")
            if status in words and not unused:
                faulty.append((number, words[status]))
        return faulty

    # ── Constants and configuration ──

    def _apply_constants(self, constants: dict[str, Any]) -> None:
        self._constants = constants.get("dev") or {}
        versions = constants.get("ver") or {}
        self._pixel_types = {str(row.get("pixType")): row for row in constants.get("pixTypes") or []}
        self.set_states({
            "model": self._constants.get("prodName"),
            "mac_address": ":".join(re.findall("..", re.sub(r"[^0-9A-Fa-f]", "", str(
                self._constants.get("macAddr") or "")))).upper(),
            "firmware_version": versions.get("fw"),
            "hardware_version": versions.get("hw"),
            "api_version": f"{API_MAJOR}.{self._api_minor}",
            "pixel_type_options": json.dumps(sorted(self._pixel_types, key=str.casefold)),
        })

    def _section(self, name: str) -> dict[str, Any]:
        """One section of the configuration; empty until it is read."""
        return self._config.get(name) or {}

    def _apply_config(self, config: dict[str, Any], saved: Any) -> None:
        self._config = config
        pix = self._section("pix")
        count = COLOR_COUNT.get(str(pix.get("colorType")), 3)
        self.set_states({
            "config_saved": saved if saved is None else bool(saved),
            "operator_enabled": any(
                user.get("typ") == "oper" and user.get("en") for user in self._section("dev").get("user") or []),
            "ip_mode": self._section("net").get("ipMode"),
            "pixel_type": pix.get("pixType"),
            "color_type": pix.get("colorType"),
            "pixel_speed_khz": pix.get("freq"),
            "gamma": _per_color(pix.get("gamma"), count, str),
            "color_balance": _per_color(pix.get("colIntScale"), count, to_percent),
            "pixel_current": self._pixel_current(pix, count),
            "live_intensity_channel": _live_channel(
                pix.get("liveIntSrc"), pix.get("liveIntUni"), pix.get("liveIntCh")),
            **{key: self._section(section).get(member) for key, (section, member) in SETTING_MEMBERS.items()},
        })
        self._apply_outputs()
        self._apply_aux_ports()
        self._apply_triggers()
        self._apply_statistics()

    def _pixel_current(self, pix: dict[str, Any], count: int) -> str:
        chip = self._pixel_types.get(str(pix.get("pixType"))) or {}
        if chip.get("curSclGbl"):
            return f"{pix.get('curCtrlGbl')} of {chip['curSclGbl']}"
        if chip.get("curSclCol"):
            return f"{_per_color(pix.get('curCtrlCol'), count, str)} of {chip['curSclCol']}"
        return ""

    def _sync_children(self, child_type: str, rows: dict[Any, dict[str, Any]]) -> None:
        """Make the registered children of a type the ones in ``rows``."""
        for local_id in self.list_children(child_type):
            if local_id not in rows:
                self.deregister_child(child_type, local_id)
        for local_id, values in rows.items():
            self.register_child(child_type, local_id, {"online": True, **values})
        self.set_children_state_batch([(child_type, local_id, values) for local_id, values in rows.items()])

    def _apply_outputs(self) -> None:
        ports = self._section("pixPort")
        fed_by_aux = str(self._section("pix").get("dataSrc")).startswith("Aux")
        rows = {}
        for index in range(self._output_count()):
            row = {key: _at(ports.get(member), index) for key, member in OUTPUT_MEMBERS.items()}
            row["name"] = row["name"] or f"Output {index + 1}"
            if fed_by_aux:
                row["universe"] = None
            rows[index + 1] = row
        self._sync_children("output", rows)
        self.set_state("pixel_total", sum(_int(row["pixels"]) for row in rows.values()))

    def _outputs_per_connector(self) -> int:
        return 2 if self._section("pix").get("expand") else 1

    def _output_count(self) -> int:
        return _int(self._constants.get("pixPorts")) * self._outputs_per_connector()

    def _apply_aux_ports(self) -> None:
        ports = self._section("auxPort")
        rows = {}
        for index in range(_int(self._constants.get("auxPorts"))):
            mode = str(_at(ports.get("mode"), index, "Off"))
            rows[index + 1] = {
                "name": f"Aux Port {index + 1}",
                "mode": AUX_MODES.get(mode, mode),
                "data_source": _at(ports.get("dataSrc"), index) if mode == "DMX512Out" else "",
                "universe": _at(ports.get("uni"), index) if mode == "DMX512Out" else None,
                "during_playback": _at(ports.get("pbMode"), index),
                "hold_last_frame": _at(ports.get("holdLastFrm"), index),
            }
        self._sync_children("aux_port", rows)

    def _apply_triggers(self) -> None:
        table = self._section("trig")
        rows = {}
        for index, event in enumerate(table.get("ev") or []):
            rows[index + 1] = {
                "name": _at(table.get("desc"), index) or f"Trigger {index + 1}",
                "enabled": bool(event.get("en", True)),
                "event": _describe_event(event),
                "action": _describe_action(_at(table.get("act"), index, {})),
            }
        self._sync_children("trigger", rows)

    # ── Statistics ──

    def _apply_statistics(self) -> None:
        if not self._statistics:
            return
        self._apply_power()
        self._apply_data_rates()
        self._apply_device()
        self.set_state("ip_address", (self._statistics.get("net") or {}).get("ipAddr"))

    def _apply_device(self) -> None:
        device = self._statistics.get("dev") or {}
        temperature = device.get("temp") or {}
        current = temperature.get("current")
        self.set_states({
            "temperature_c": current,
            "temperature_f": None if current is None else round(current * 9 / 5 + 32, 1),
            "temperature_min_c": temperature.get("min"),
            "temperature_max_c": temperature.get("max"),
            "cpu_percent": device.get("cpu"),
        })

    def _apply_power(self) -> None:
        outs = self._statistics.get("pixPwrOuts") or {}
        banks = (self._statistics.get("dev") or {}).get("bankVolt") or []
        count = _int(self._constants.get("pixPorts"))
        connectors = [_connector_readings(outs, banks, index) for index in range(count)]
        shared = self._outputs_per_connector()
        self.set_children_state_batch([
            ("output", number, connectors[(number - 1) // shared]) for number in self.list_children("output")
        ])
        volts = [round(millivolts / 1000, 2) for millivolts in banks]
        self._apply_power_inputs(volts)
        self.set_states({
            "input_voltage_v": _at(volts, 0),
            "total_current_a": _total(connectors, "current_a", 3),
            "total_power_w": _total(connectors, "power_w", 1),
            "output_fault": bool(self._faulty_outputs()),
        })

    def _apply_power_inputs(self, volts: list[float]) -> None:
        """The inputs are listed on a model with more than one; the only one
        of any other is the device's Input Voltage."""
        if len(volts) > 1:
            self._sync_children("power_input", {index: {"voltage_v": v} for index, v in enumerate(volts, 1)})

    def _apply_data_rates(self) -> None:
        pixels, aux = self._statistics.get("pixData") or {}, self._statistics.get("auxData") or {}
        ports = (self._statistics.get("eth") or {}).get("extp") or {}
        self.set_states({
            "receiving_data": bool(pixels.get("inFrmRate")),
            "input_frame_rate": pixels.get("inFrmRate"),
            "output_frame_rate": pixels.get("outFrmRate"),
            "dropped_frames": pixels.get("overrunDrop"),
            "partial_frames": pixels.get("inPartial"),
            "ethernet_1_speed": _link_speed(ports, 0),
            "ethernet_2_speed": _link_speed(ports, 1),
            **_universe_readings(self._statistics.get("ethProt") or {}),
        })
        self.set_children_state_batch([
            ("aux_port", number, {
                "receiving_data": bool(_at(aux.get("inFrmRate"), number - 1)),
                "input_frame_rate": _at(aux.get("inFrmRate"), number - 1),
                "output_frame_rate": _at(aux.get("outFrmRate"), number - 1),
            })
            for number in self.list_children("aux_port")
        ])

    # ── Status ──

    def _apply_status(self, status: dict[str, Any]) -> None:
        self._status = status
        card_before = self.get_state("card_status")
        self.set_states({
            **self._playback_readings(),
            **self._card_readings(),
            "identifying": bool(status.get("identify")),
        })
        self._apply_intensity(status.get("outInt") or [])
        self._apply_color()
        playing = self._playing_file()
        self.set_children_state_batch([
            ("scene", local_id, {"playing": playing is not None and file == self._scenes.match(playing)})
            for file, local_id in self._scenes.ids.items()
        ])
        if self.get_state("card_status") != card_before:
            self._files_due = True  # fitted, taken out, or formatted
        self._read_files_if_due()

    def _playing_file(self) -> str | None:
        """The scene or playlist playing now."""
        params = self._status.get("params") or {}
        if self._status.get("mode") != "playback" or params.get("op") != "File":
            return None
        return str(params.get("file") or "")

    def _content(self) -> str:
        if self._status.get("mode") != "playback":
            return "none"
        file = self._playing_file()
        if file is not None:
            return "playlist" if self._scenes.is_playlist(file) else "scene"
        return str((self._status.get("params") or {}).get("op") or "none").casefold()

    def _playback_readings(self) -> dict[str, Any]:
        mode, state = str(self._status.get("mode") or ""), self._status.get("state") or {}
        file = self._playing_file()
        readings = {
            "mode": MODES.get(mode, mode),
            "content": self._content(),
            "playing": mode == "playback",
            "playback_paused": mode == "playback" and bool(state.get("paus")),
            "current_scene": self._scenes.name_of(file) if file is not None else "",
            "current_scene_id": self._scenes.id_of(file) if file is not None else "",
            "current_item": _int(state.get("item")),
            "current_item_name": self._item_name(state),
            "elapsed_s": _int(state.get("timS")),
            "recording": mode == "record",
        }
        if mode == "record":
            readings["recording_file"] = str((self._status.get("params") or {}).get("file") or "")
        return {**readings, "now_showing": self._now_showing(readings)}

    def _item_name(self, state: dict[str, Any]) -> str:
        if "item" not in state:
            return ""
        if state.get("op") == "File":
            return self._scenes.name_of(str(state.get("file") or ""))
        return str(state.get("op") or "")

    def _now_showing(self, readings: dict[str, Any]) -> str:
        if readings["mode"] == "record":
            return f"Recording {PurePosixPath(readings['recording_file']).stem}".strip()
        if readings["mode"] != "playback":
            return {"live": "Live data", "test": "Test pattern"}.get(readings["mode"], readings["mode"])
        if readings["content"] == "color":
            return f"Color {self._status_color()[0]}"
        words = {"blank": "Blank", "freeze": "Frozen"}
        return readings["current_scene"] or words.get(readings["content"], readings["content"])

    def _status_color(self) -> tuple[str, list[int]]:
        params = self._status.get("params") or {}
        return _hex_color(params.get("color") or [], params.get("colorRes") == "16Bit")

    def _apply_color(self) -> None:
        """The color is empty once something else shows. Its levels stay, so
        a color fader has them to go on from."""
        if self._content() != "color":
            self.set_state("color", None)
            return
        text, levels = self._status_color()
        self.set_states({"color": text, **dict(zip(COLOR_STATES, levels))})

    def _card_readings(self) -> dict[str, Any]:
        cards = self._status.get("store") or []
        if not cards:
            return {"card_status": "none", "card_free_mb": None, "card_used_mb": None}
        word = str(cards[0].get("fs") or "Unknown")
        return {
            "card_status": CARD_WORDS.get(word, "unsupported"),
            "card_free_mb": _int(cards[0].get("avail")) // 1_000_000,
            "card_used_mb": _int(cards[0].get("used")) // 1_000_000,
        }

    def _apply_intensity(self, outputs: list[dict[str, Any]]) -> None:
        for entry in outputs:
            live, programmed = (entry.get("fc") or [255, 255])[:2]
            readings = {
                "intensity": to_percent(programmed),
                "live_intensity": to_percent(live),
                "intensity_priority": PRIORITIES.get(entry.get("progPri"), "low"),
            }
            kind, _, number = str(entry.get("out")).partition(":")
            if kind == "Pix":
                self.set_states(readings)
            elif self.is_child_registered("aux_port", _int(number, 1)):
                self.set_child_state_batch("aux_port", _int(number, 1), readings)

    # ── Files on the card ──

    def _read_files_if_due(self) -> None:
        """List the card again after a change to it, once the controller can:
        it refuses while it records or formats."""
        waits = (
            not self._files_due,
            self._files_task is not None and not self._files_task.done(),
            self._status.get("mode") == "record",
            self.get_state("card_status") == "formatting",
        )
        if not any(waits):
            self._files_task = self.spawn_task(self._behind(self._read_files()))

    async def _behind(self, reading: Awaitable[None]) -> None:
        """A reading nobody waits for. One the connection cuts off is read
        again once it is back."""
        try:
            await reading
        except TimeoutError:
            self._files_due = True
        except ConnectionError as exc:
            log.debug(f"[{self.device_id}] A reading was cut off: {exc}")

    async def _read_files(self) -> None:
        await self._list_files()
        await self._read_scene_details()

    async def _list_files(self) -> None:
        self._files_due = False
        try:
            listing = (await self._request("fileList", {"pattern": ["*.scn", "*.pl"]}))["files"]
        except PixliteError as exc:
            if exc.code == ERR_BUSY:
                self._files_due = True
                return
            listing = []  # no card, or not one it can read
        self._scenes.load(listing)
        self._publish_scenes()

    async def _read_scene_details(self) -> None:
        """Ask the length of each scene not asked before. One request a file,
        so a full card fills in behind everything else."""
        for file, row in list(self._scenes.files.items()):
            key = (file, _int(row.get("size")))
            if key in self._scene_details or self._scenes.is_playlist(file):
                continue
            try:
                self._scene_details[key] = await self._request("scnFileInfo", {"file": file})
            except PixliteError as exc:
                if exc.code == ERR_BUSY:
                    self._files_due = True
                    break
                self._scene_details[key] = {"valid": False}
        self._publish_scenes()

    def _publish_scenes(self) -> None:
        rows = {self._scenes.ids[file]: self._scene_row(file) for file in self._scenes.files}
        playlists = sum(1 for file in self._scenes.files if self._scenes.is_playlist(file))
        playing = self._playing_file()
        self._sync_children("scene", rows)
        self.set_states({
            "scene_options": json.dumps(list(self._scenes.names.values()), ensure_ascii=False),
            "current_scene_id": self._scenes.id_of(playing) if playing is not None else "",
            "scene_count": len(rows) - playlists,
            "playlist_count": playlists,
        })

    def _scene_row(self, file: str) -> dict[str, Any]:
        row = self._scenes.files[file]
        size = _int(row.get("size"))
        details = self._scene_details.get((file, size)) or {}
        length = details.get("durMs")
        playing = self._playing_file()
        return {
            "name": self._scenes.names[file],
            "file": file,
            "kind": "playlist" if self._scenes.is_playlist(file) else "scene",
            "playing": playing is not None and self._scenes.match(playing) == file,
            "size_kb": round(size / 1000),
            "operator_visible": not str(row.get("attr") or "v").startswith("h"),
            "duration_s": round(length / 1000, 1) if length else None,
            "universes": details.get("unis"),
            "damaged": details.get("valid") is False,
        }

    # ── Playback commands ──

    def _fade(self, p: dict[str, Any]) -> dict[str, Any]:
        fade = _ms(p.get("fade_s"))
        if fade and self._api_minor < SINCE_FADE:
            raise self._too_old(SINCE_FADE)
        return {"fadeMs": fade} if fade else {}

    @staticmethod
    def _lasting(p: dict[str, Any]) -> dict[str, Any]:
        duration = _ms(p.get("duration_s"))
        return {"durMs": duration} if duration else {}

    async def _plain(self, command: str, p: dict[str, Any]) -> None:
        name, params = PLAIN_REQUESTS[command]
        await self._command(name, {**params, **self._lasting(p), **self._fade(p)})

    async def _play_scene(self, p: dict[str, Any]) -> None:
        times = _int(p.get("times"))
        await self._command("modePlayback", {
            "op": "File", "file": self._scenes.find(str(p["scene"])),
            **({"cnt": times} if times else {}), **self._lasting(p), **self._fade(p),
        })

    async def _stop(self, p: dict[str, Any]) -> None:
        """The controller's own Stop ends only what has an end (a count, a
        duration, a recording) and ignores the rest."""
        if (self._status.get("state") or {}).get("cont", True):
            await self._plain("return_to_live", p)
        else:
            await self._command("modeCtrl", {"op": "Stop", **self._fade(p)})

    async def _show_color(self, p: dict[str, Any]) -> None:
        red_green_blue = bytes.fromhex(str(p["color"]).lstrip("#"))
        await self._show_levels([*red_green_blue, _int(p.get("white")), _int(p.get("fifth_color"))], p)

    async def _set_color_level(self, p: dict[str, Any]) -> None:
        levels = {key: _int(self.get_state(key)) for key in COLOR_STATES}
        levels[p["channel"]] = _int(p["level"])
        await self._show_levels(list(levels.values()), {})

    async def _show_levels(self, levels: list[int], p: dict[str, Any]) -> None:
        if self._api_minor < SINCE_COLOR:
            raise self._too_old(SINCE_COLOR)
        await self._command("modePlayback", {
            "op": "Color", "color": levels[:self._color_count()], **self._lasting(p), **self._fade(p),
        })

    def _color_count(self) -> int:
        """How many levels a color takes: as many as the pixels, or the
        fixtures on an aux port, have colors."""
        aux = self._section("auxPort")
        types = [str(self._section("pix").get("colorType"))]
        types += [
            str(kind) for kind, mode in zip(aux.get("colorType") or [], aux.get("mode") or []) if mode == "DMX512Out"
        ]
        return max(COLOR_COUNT.get(kind, 3) for kind in types)

    async def _skip_item(self, p: dict[str, Any]) -> None:
        op = SKIPS[(p.get("direction") or "next", bool(p.get("scenes_only")))]
        await self._command("playbackCtrl", {"op": op, **self._fade(p)})

    async def _run_test_pattern(self, p: dict[str, Any]) -> None:
        op = TEST_PATTERNS[p.get("pattern") or "cycle"]
        color = list(bytes.fromhex(str(p.get("color") or "#FFFFFF").lstrip("#")))
        await self._command("modeTestData", {
            "op": op, **({"color": color} if op == "setColor" else {}),
            "pixPortNum": _int(p.get("output")), "pixNum": _int(p.get("pixel")),
        })

    # ── Intensity commands ──

    async def _dim(self, output: str, level: Any, p: dict[str, Any]) -> None:
        fade = _ms(p.get("fade_s"))
        item = {"out": output, "op": "Set", "fc": to_factor(level), **({"durMs": fade} if fade else {})}
        await self._command("progInt", {"item": [item]})
        if fade:
            self.spawn_task(self._behind(self._read_status_after(fade / 1000)))

    async def _read_status_after(self, seconds: float) -> None:
        """The controller works a fading level out once a second, so its last
        report can come before the end, and the end shows up to a second late
        (a 1.5 s fade read 251 of 255 until 2.6 s, an A4-S on 3.15.0)."""
        await asyncio.sleep(seconds + 1.2)
        await self._read_status()

    @staticmethod
    def _light(p: dict[str, Any]) -> str:
        """The controller's name for what a command dims: the pixels, or the
        aux port it names."""
        return f"Aux:{_int(p['aux_port'])}" if "aux_port" in p else "Pix"

    async def _set_intensity(self, p: dict[str, Any]) -> None:
        await self._dim(self._light(p), p["level"], p)

    async def _raise_intensity(self, p: dict[str, Any]) -> None:
        await self._step_intensity(_int(p.get("step"), 10))

    async def _lower_intensity(self, p: dict[str, Any]) -> None:
        await self._step_intensity(-_int(p.get("step"), 10))

    async def _step_intensity(self, step: int) -> None:
        await self._dim("Pix", _int(self.get_state("intensity"), 100) + step, {})

    async def _set_priority(self, p: dict[str, Any]) -> None:
        op = "Hi" if p["priority"] == "high" else "Lo"
        await self._command("progInt", {"item": [{"out": self._light(p), "op": op}]})

    # ── Recording and file commands ──

    @staticmethod
    def _recording_name(p: dict[str, Any]) -> dict[str, Any]:
        name = str(p.get("name") or "").strip()
        if not name:
            return {}
        return {"file": name if name.casefold().endswith(SCENE_EXT) else name + SCENE_EXT}

    async def _start_recording(self, p: dict[str, Any]) -> None:
        start = {"start": {"op": "Any"}} if p.get("wait_for_change") else {}
        await self._command("modeRecord", {**self._recording_name(p), **start, **self._lasting(p)})

    async def _start_cued_recording(self, p: dict[str, Any]) -> None:
        source = str(self._section("pix").get("dataSrc") or "sACN")
        universe = {} if source.startswith("Aux") else {"uni": _int(p["universe"])}
        cue = {"op": "Uni", "src": source, **universe, "ch": _int(p["channel"])}
        start = sorted((_int(p.get("start_from"), 128), _int(p.get("start_to"), 255)))
        stop = sorted((_int(p.get("stop_from")), _int(p.get("stop_to"), 127)))
        await self._command("modeRecord", {
            **self._recording_name(p),
            "start": {**cue, "val": start, "sens": True},
            "stop": {**cue, "val": stop, "sens": True, "cnt": _int(p.get("stop_count"))},
        })

    async def _upload_scene(self, p: dict[str, Any]) -> dict[str, Any]:
        file: CommandFile = p["file"]
        name = PurePosixPath(file.name.replace("\\", "/")).name
        self._scene_details.pop((name, file.size), None)
        opened = await self._command("fileUpldStart", {"file": name, "size": file.size})
        offset = 0
        async for block in file.chunks(_int(opened.get("blockLen"), 1024)):
            await self._send_block(offset, block)
            offset += len(block)
        await self._read_files()
        return {"file": name, "bytes": offset}

    async def _send_block(self, offset: int, block: bytes) -> None:
        try:
            await self._exchange("fileUpldBlock", lambda number: upload_block(number, offset, block))
        except PixliteError as exc:
            raise CommandRefusedError(f"The upload stopped: {exc}") from exc

    async def _download_scene(self, p: dict[str, Any]) -> DeviceFile:
        file = self._scenes.find(str(p["scene"]))
        url = f"{self._address('http')}/{API_MAJOR}.{self._api_minor}/microsd/{quote(file, safe='')}"
        async with self._web_client() as client:
            reply = await client.get(f"{url}?{self._credentials()}")
        if reply.status_code != 200:
            raise CommandRefusedError(f"The PixLite did not send {file} (HTTP {reply.status_code}).")
        return DeviceFile(file, reply.content)

    async def _rename_scene(self, p: dict[str, Any]) -> None:
        file, new = self._scenes.find(str(p["scene"])), str(p["new_name"]).strip()
        extension = PurePosixPath(file).suffix
        if not new.casefold().endswith(extension.casefold()):
            new += extension
        await self._command("fileRen", {"file": file, "newFile": new})
        await self._read_files()

    async def _delete_scene(self, p: dict[str, Any]) -> None:
        await self._command("fileDel", {"file": [self._scenes.find(str(p["scene"]))]})
        await self._list_files()

    async def _set_scene_visibility(self, p: dict[str, Any]) -> None:
        file = self._scenes.find(str(p["scene"]))
        await self._command("fileAttr", {"file": file, "attr": "v" if p["visible"] else "h"})
        await self._list_files()

    async def _format_card(self, p: dict[str, Any]) -> None:
        await self._command("format", {"fs": "FAT32"})
        self._files_due = True
        self._read_files_if_due()

    # ── Configuration commands ──

    async def _write_config(self, changes: dict[str, Any], action: str = "save") -> None:
        """Change part of the configuration. ``save`` also keeps any change
        made before it that was only applied."""
        await self._command("configChange", {"action": action, "config": in_order_of(changes, self._config)})

    async def _write_port(self, section: str, number: int, changes: dict[str, Any], action: str = "save") -> None:
        """Change one port's entries. A member is one list over every port,
        so the list goes back whole with one entry changed."""
        current = self._section(section)
        lists = {member: list(current.get(member) or []) for member in changes}
        for member, value in changes.items():
            if number > len(lists[member]):
                raise CommandRefusedError(f"This PixLite has no port {number}.")
            lists[member][number - 1] = value
        await self._write_config({section: lists}, action)

    @staticmethod
    def _given(p: dict[str, Any], members: dict[str, str]) -> dict[str, Any]:
        """The values the caller filled in, under the controller's names."""
        given = {member: p.get(key) for key, member in members.items()}
        given = {member: value for member, value in given.items() if value is not None and value != ""}
        if "colorOrder" in given:
            given["colorOrder"] = str(given["colorOrder"]).upper()
        return given

    async def _configure_output(self, p: dict[str, Any]) -> None:
        number = self._output_number(p)
        changes = self._given(p, OUTPUT_MEMBERS)
        if changes:
            await self._write_port("pixPort", number, changes)

    def _output_number(self, p: dict[str, Any]) -> int:
        number = _int(p["output"])
        if not self.is_child_registered("output", number):
            raise CommandRefusedError(f"This PixLite has {self._output_count()} outputs.")
        return number

    async def _set_output_intensity(self, p: dict[str, Any]) -> None:
        # Applied and not saved: a fader writes this many times in a row, and
        # a save writes the controller's flash.
        await self._write_port("pixPort", self._output_number(p), {"intensity": _int(p["level"])}, "apply")

    async def _configure_aux_port(self, p: dict[str, Any]) -> None:
        number = _int(p["aux_port"])
        changes = self._given(p, AUX_MEMBERS)
        if "mode" in changes:
            changes["mode"] = {word: wire for wire, word in AUX_MODES.items()}[changes["mode"]]
        source = _at(self._section("auxPort").get("dataSrc"), number - 1)
        if changes.get("mode") == "DMX512Out" and not source:
            changes.setdefault("dataSrc", "sACN")  # refused without one
        if changes:
            await self._write_port("auxPort", number, changes)

    async def _set_live_intensity(self, p: dict[str, Any]) -> None:
        source = "" if p["source"] == "off" else p["source"]
        changes: dict[str, Any] = {"liveIntSrc": source}
        if source:
            changes.update({"liveIntUni": _int(p.get("universe"), 1), "liveIntCh": _int(p.get("channel"), 1)})
        target = str(p.get("target") or "pixels")
        if target == "pixels":
            await self._write_config({"pix": changes})
        else:
            await self._write_port("auxPort", _int(target.split()[-1]), changes)

    async def _set_trigger_enabled(self, p: dict[str, Any]) -> None:
        number = _int(p["trigger"])
        events = [dict(event) for event in self._section("trig").get("ev") or []]
        if not 1 <= number <= len(events):
            raise CommandRefusedError(f"This PixLite has no trigger {number}.")
        events[number - 1]["en"] = bool(p["enabled"])
        await self._write_config({"trig": {"ev": events}})

    async def _set_pixel_type(self, p: dict[str, Any]) -> None:
        wanted = str(p["pixel_type"]).casefold()
        chip = next((row for name, row in self._pixel_types.items() if name.casefold() == wanted), None)
        if chip is None:
            raise CommandRefusedError(f"This PixLite's firmware does not list the pixel type {p['pixel_type']}.")
        now = self._section("pix")
        colors = chip.get("colorTypes") or ["RGB"]
        color = p.get("color_type") or (now.get("colorType") if now.get("colorType") in colors else colors[0])
        speed = _int(p.get("speed_khz")) or _usable_speed(chip, _int(now.get("freq")))
        await self._write_config({"pix": {"pixType": chip["pixType"], "colorType": color, "freq": speed}})

    async def _write_color_list(self, member: str, p: dict[str, Any], convert: Any) -> None:
        """Change the entries of a one-per-color list the caller filled in."""
        values = list(self._section("pix").get(member) or [])
        for index, key in enumerate(COLOR_STATES[:len(values)]):
            if p.get(key) is not None:
                values[index] = convert(p[key])
        await self._write_config({"pix": {member: values}})

    async def _set_gamma(self, p: dict[str, Any]) -> None:
        await self._write_color_list("gamma", p, lambda value: round(float(value), 1))

    async def _set_color_balance(self, p: dict[str, Any]) -> None:
        await self._write_color_list("colIntScale", p, to_factor)

    async def _set_pixel_current(self, p: dict[str, Any]) -> None:
        if p.get("level") is not None:
            await self._write_config({"pix": {"curCtrlGbl": _int(p["level"])}})
        if any(p.get(key) is not None for key in COLOR_STATES):
            await self._write_color_list("curCtrlCol", p, _int)

    async def _set_network(self, p: dict[str, Any]) -> None:
        net: dict[str, Any] = {"ipMode": "DHCP/AutoIP"}
        if p["mode"] == "static":
            if not p.get("ip_address"):
                raise CommandRefusedError("Enter the IP Address for Static.")
            net = {
                "ipMode": "Static", "staticIpAddr": p["ip_address"],
                "staticNetmask": p.get("netmask") or "255.255.255.0",
                "staticGateway": p.get("gateway") or "0.0.0.0",
            }
        await self._write_config({"net": net})

    async def _export_configuration(self, p: dict[str, Any]) -> DeviceFile:
        exported = (await self._command("export"))["exportDat"]
        name = re.sub(r"[^\w -]+", "", str(self.get_state("nickname") or "")).strip() or "PixLite"
        # The layout the controller's own web page downloads and reads.
        text = json.dumps(exported, separators=(",", ":"), ensure_ascii=False)
        return DeviceFile(f"{name} configuration.json", text.encode("utf-8"), "application/json")

    async def _import_configuration(self, p: dict[str, Any]) -> None:
        try:
            data = json.loads(await p["file"].read())
            config = dict(data["config"])
        except (ValueError, KeyError, TypeError) as exc:
            raise CommandRefusedError("That file is not a PixLite Mk3 configuration.") from exc
        if p.get("keep_address", True):
            # Left out, they would go back to their factory values.
            config["net"] = self._section("net")
            nickname = self._section("dev").get("nickname")
            config["dev"] = {**(config.get("dev") or {}), "nickname": nickname}
        await self._command("import", {
            "action": "save", "exportDat": {**data, "config": in_order_of(config, self._config)},
        })

    async def set_device_setting(self, key: str, value: Any) -> Any:
        if key == "operator_enabled":
            changes = {"dev": {"user": [{"typ": "oper", "en": bool(value)}]}}
        else:
            section, member = SETTING_MEMBERS[key]
            changes = {section: {member: value}}
        await self._write_config(changes)
        return value

    # ── Controller commands ──

    async def _identify(self, p: dict[str, Any]) -> None:
        await self._command("identify", {"duration": _int(p.get("duration_s"), 15)})

    async def _refresh(self, p: dict[str, Any]) -> None:
        await self._read_everything()

    _DISPATCH = {
        "play_scene": _play_scene, "stop": _stop, "show_color": _show_color,
        "set_color_level": _set_color_level, "skip_item": _skip_item, "set_intensity": _set_intensity,
        "raise_intensity": _raise_intensity, "lower_intensity": _lower_intensity,
        "set_intensity_priority": _set_priority, "set_aux_intensity": _set_intensity,
        "set_aux_intensity_priority": _set_priority, "set_output_intensity": _set_output_intensity,
        "start_recording": _start_recording, "start_cued_recording": _start_cued_recording,
        "upload_scene": _upload_scene, "download_scene": _download_scene, "rename_scene": _rename_scene,
        "delete_scene": _delete_scene, "set_scene_visibility": _set_scene_visibility,
        "format_card": _format_card, "run_test_pattern": _run_test_pattern,
        "configure_output": _configure_output, "configure_aux_port": _configure_aux_port,
        "set_live_intensity": _set_live_intensity, "set_trigger_enabled": _set_trigger_enabled,
        "set_pixel_type": _set_pixel_type, "set_gamma": _set_gamma, "set_color_balance": _set_color_balance,
        "set_pixel_current": _set_pixel_current, "identify": _identify,
        "export_configuration": _export_configuration, "import_configuration": _import_configuration,
        "set_network": _set_network, "refresh": _refresh,
    }

    async def send_command(self, command: str, params: dict[str, Any] | None = None) -> Any:
        if command in PLAIN_REQUESTS:
            return await self._plain(command, params or {})
        handler = self._DISPATCH.get(command)
        if handler is None:
            raise ValueError(f"Unknown command: {command}")
        return await handler(self, params or {})


def _per_color(values: Any, count: int, convert: Any) -> str:
    """The entries of a one-per-color list that the pixels have."""
    return ", ".join(str(convert(value)) for value in (values or [])[:count])


def _close_code(exc: websockets.exceptions.ConnectionClosed) -> int | None:
    return exc.rcvd.code if exc.rcvd is not None else None


def _link_speed(ports: dict[str, Any], index: int) -> int | None:
    up = _at(ports.get("linkUp"), index)
    if up is None:
        return None
    return _int(_at(ports.get("linkSpeed"), index)) if up else 0


def _live_channel(source: Any, universe: Any, channel: Any) -> str:
    if not source:
        return ""
    where = "" if str(source).startswith("Aux") else f" universe {universe}"
    return f"{source}{where} channel {channel}"


def _usable_speed(chip: dict[str, Any], now: int) -> int:
    """The speed a pixel type runs at: the present one where it allows it,
    else its highest. With no step, only the two ends are allowed."""
    low, high, step = (_int(chip.get(key)) for key in ("freqMin", "freqMax", "freqStep"))
    fits = now in (low, high) or (step > 0 and low <= now <= high and (now - low) % step == 0)
    return now if fits else high

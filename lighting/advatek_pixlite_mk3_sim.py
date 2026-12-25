"""PixLite A4-S Mk3 simulator: four pixel outputs, one aux port, and a card with
two scenes and a playlist.

It answers the controller's WebSocket API with the replies an A4-S on firmware
3.15.0 gives. The habits a driver has to live with are kept: a member out of
its order is refused, an unknown request gets no answer, a wrong password
closes the connection just after it opens, an operator's refusal carries no
id, and a fourth client pushes out the quietest of the three.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import struct
import time
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote

from aiohttp import WSMsgType, web

from openavc.simulator.websocket_simulator import WebSocketSimulator

API_MINOR = 9
FAMILY = 1349089331
MAX_CLIENTS = 3
BLOCK_BYTES = 4096
RESTART_S = 1.5
OUTPUTS = 4
# What an exported configuration carries for each user's password.
USER_KEY = "c2ltdWxhdGVkIHBhc3N3b3Jk"

CONSTANTS: dict[str, Any] = {
    "ver": {"fw": "3.15.0", "boot": "1.1.0", "hw": "1.1"},
    "dev": {
        "prodName": "PixLite A4-S Mk3", "prodCode": 1, "prodFamily": FAMILY, "prodFamilyName": "PixLite Mk3",
        "oem": 0, "fwCheckBit": 0, "pixPorts": OUTPUTS, "auxPorts": 1, "pwrOut": True, "pwrBanksIn": 1,
        "pwrPixVolts": False, "maxPixs": 1020, "maxPixUnis": 24, "ethPorts": 2, "factIpAddr": "192.168.0.50",
        "macAddr": "E0B6F5E00001",
    },
}


def _pixel_type(name: str, colors: list[str], bits: int, freq: tuple[int, int, int]) -> dict[str, Any]:
    low, high, step = freq
    return {
        "pixType": name, "colorTypes": colors, "bitRes": bits, "canExpand": True, "canDither": bits == 8,
        "freqMin": low, "freqMax": high, "freqStep": step, "curSclGbl": 0, "curSclCol": 0,
        "pixMax": 1020, "pixMaxExp": 510,
    }


PIXEL_TYPES = [
    {**_pixel_type("APA102/APA102C", ["RGB"], 8, (100, 2500, 100)), "curSclGbl": 31, "canExpand": False},
    _pixel_type("SK6812", ["RGB", "RGBW"], 8, (800, 800, 0)),
    _pixel_type("TLS3001", ["RGB"], 12, (500, 1000, 0)),
    _pixel_type("UCS8904", ["RGBW"], 16, (833, 833, 0)),
    _pixel_type("WS2811", ["RGB"], 8, (400, 800, 0)),
    _pixel_type("WS2812B", ["RGB"], 8, (800, 800, 0)),
]

CONFIG: dict[str, Any] = {
    "net": {"ipMode": "DHCP/AutoIP", "staticIpAddr": "0.0.0.0", "staticNetmask": "0.0.0.0",
            "staticGateway": "0.0.0.0"},
    "dev": {"nickname": "Lobby Pixels", "indsEn": True, "user": [{"typ": "oper", "en": True}]},
    "operIf": {"layout": "", "logo": "", "pal": [[255, 0, 0, 0, 0], [0, 0, 255, 0, 0]], "colorRes": "8Bit",
               "fadeMs": 0},
    "pix": {"dataSrc": "sACN", "pixType": "WS2811", "colorType": "RGB", "freq": 800, "expand": False,
            "inFormat": "8Bit", "pixsSpanUni": False, "gammaOn": True, "gamma": [2.0, 2.0, 2.0, 2.0, 3.0],
            "ditherOn": False, "dropFrmOnOvrn": False, "holdLastFrm": False, "liveIntSrc": "", "liveIntUni": 0,
            "liveIntCh": 0, "pbMode": "Play", "curCtrlGbl": 0, "curCtrlCol": [0] * 5, "colIntScale": [255] * 5},
    "pixPort": {"pixCount": [50] * 4 + [0] * 4, "startUni": [1] * 8, "startCh": [1, 151, 301, 451, 1, 1, 1, 1],
                "nullPix": [0] * 8, "zigZag": [1] * 8, "group": [1] * 8, "reverse": [False] * 8,
                "colorOrder": ["RGB"] * 8, "intensity": [100] * 8,
                "desc": ["Bar Front", "Bar Back", "Ceiling", "Sign", "", "", "", ""]},
    "auxPort": {"mode": ["DMX512Out"], "dataSrc": ["sACN"], "uni": [10], "dropFrmOnOvrn": [False],
                "holdLastFrm": [False], "liveIntSrc": [""], "liveIntUni": [0], "liveIntCh": [0],
                "pbMode": ["Play"], "colorType": ["RGB"], "inFormat": ["8Bit"], "colorOrder": ["RGB"]},
    "trig": {"src": ["UDP"], "uniPort": [5000], "srcDesc": ["Control"],
             "ev": [{"op": "Start", "en": True},
                    {"op": "Match", "en": True, "params": {"idx": 1, "dat": "R08=", "len": 2, "typ": "Exact"}}],
             "act": [{"op": "modeLive", "params": {"fadeMs": 0}},
                     {"op": "modePlayback", "params": {"op": "File", "file": "Lobby Welcome.scn", "cnt": 1,
                                                       "durMs": 0, "fadeMs": 0}}],
             "desc": ["Start live", "Play welcome"]},
}

# File on the card -> how long it plays (a scene), or what it plays (a playlist).
FILES: dict[str, Any] = {
    "Color Chase.scn": 3425,
    "Evening Loop.pl": ["Lobby Welcome.scn", "Color Chase.scn"],
    "Lobby Welcome.scn": 5025,
}

# The members each request takes, in the order it takes them.
MEMBERS: dict[str, tuple[str, ...]] = {
    "statusRead": ("path",), "constantRead": ("path",), "configRead": ("path",), "statisticRead": ("path",),
    "statisticReset": ("path",), "statisticSub": ("sub", "period", "path"),
    "configChange": ("action", "config"), "export": (),
    "import": ("action", "exportDat"), "identify": ("duration",), "restart": (),
    "modeLive": ("fadeMs",), "modeTestData": ("op", "color", "colorRes", "pixPortNum", "pixNum"),
    "modePlayback": ("op", "file", "cnt", "color", "colorRes", "durMs", "fadeMs"),
    "modeRecord": ("file", "start", "stop", "durMs"), "modeCtrl": ("op", "fadeMs"),
    "playbackCtrl": ("op", "fadeMs"), "progInt": ("item",), "format": ("fs",), "fileAttr": ("file", "attr"),
    "fileRen": ("file", "newFile"), "fileDel": ("file",), "fileList": ("pattern",), "scnFileInfo": ("file",),
    "fileUpldStart": ("file", "size"),
}
OPERATOR_MAY = {
    "statusRead", "constantRead", "configRead", "statisticRead", "statisticSub", "modeLive", "modePlayback",
    "modeCtrl", "playbackCtrl", "progInt", "fileList", "scnFileInfo",
}
NEEDS_CARD = {"modeRecord", "format", "fileAttr", "fileRen", "fileDel", "fileList", "scnFileInfo", "fileUpldStart"}


class Refusal(Exception):
    """A request the controller answers with an error."""

    def __init__(self, code: int, text: str) -> None:
        super().__init__(text)
        self.code = code


def check_order(values: dict[str, Any], allowed: Any) -> None:
    """The controller reads members in one order and refuses any other."""
    places = [list(allowed).index(key) if key in allowed else -1 for key in values]
    if -1 in places or places != sorted(places):
        raise Refusal(1, "The request is malformed or unrecognised.")


def merge(config: dict[str, Any], changes: dict[str, Any]) -> None:
    """Take a configuration change the way the controller does: a list shorter
    than its own changes only the first entries."""
    check_order(changes, config)
    for key, value in changes.items():
        held = config[key]
        plain_list = isinstance(held, list) and not any(isinstance(entry, dict) for entry in value)
        if isinstance(held, dict):
            merge(held, value)
        elif plain_list:
            config[key] = [*value, *held[len(value):]]
        else:
            config[key] = copy.deepcopy(value)


def speeds(chip: dict[str, Any]) -> set[int]:
    """The speeds a pixel type takes: its two ends, and the steps between."""
    low, high, step = chip["freqMin"], chip["freqMax"], chip["freqStep"]
    return {low, high, *(range(low, high, step) if step else ())}


def check_config(config: dict[str, Any]) -> None:
    """The combinations the controller refuses, in its own words."""
    pix, aux = config["pix"], config["auxPort"]
    chip = {row["pixType"]: row for row in PIXEL_TYPES}[pix["pixType"]]
    problems = {
        f"Color type {pix['colorType']} is invalid for pixel type {chip['pixType']}.":
            pix["colorType"] not in chip["colorTypes"],
        f"Frequency {pix['freq']} is invalid for pixel type {chip['pixType']}.": pix["freq"] not in speeds(chip),
        "Dithering is not possible without Gamma Correction.": pix["ditherOn"] and not pix["gammaOn"],
        "Aux:1 data source is missing.": aux["mode"][0] == "DMX512Out" and not aux["dataSrc"][0],
    }
    for sentence, wrong in problems.items():
        if wrong:
            raise Refusal(2, sentence)


class Mode:
    """What the outputs are doing, and for how long it has been."""

    def __init__(self, name: str, params: dict[str, Any], length_s: float | None = None,
                 items: list[str] | None = None) -> None:
        self.name = name
        self.params = params
        self.length_s = length_s
        self.items = items or []
        self.item = 0
        self.since = time.monotonic()
        self.held: float | None = None

    @property
    def elapsed(self) -> float:
        return self.held if self.held is not None else time.monotonic() - self.since

    def restart(self) -> None:
        self.since, self.held = time.monotonic(), None

    def pause(self, on: bool) -> None:
        if on and self.held is None:
            self.held = self.elapsed
        elif not on and self.held is not None:
            self.since, self.held = time.monotonic() - self.held, None

    def state(self) -> dict[str, Any]:
        lasting = {"cont": self.length_s is None}
        if self.name in ("live", "testData"):
            return lasting
        if self.name == "record":
            return {**lasting, "timS": int(self.elapsed)}
        playing = {"item": self.item + 1, "op": "File", "file": self.items[self.item]} if self.items else {}
        return {**lasting, **playing, "timS": int(self.elapsed), "paus": self.held is not None}


class AdvatekPixliteMk3Simulator(WebSocketSimulator):
    """One PixLite A4-S Mk3."""

    SIMULATOR_INFO: dict[str, Any] = {
        "driver_id": "advatek_pixlite_mk3",
        "name": "PixLite A4-S Mk3 Simulator",
        "category": "lighting",
        "transport": "tcp",
        "default_port": 80,
        "initial_state": {
            "now_showing": "Live data",
            "intensity": 100,
            "live_data": True,
            "card_present": True,
            "input_voltage_v": 12.0,
            "temperature_c": 32.0,
            "output_1_current_a": 1.2,
            "output_2_current_a": 1.1,
            "output_3_current_a": 2.4,
            "output_4_current_a": 0.6,
        },
        "controls": [
            {"type": "indicator", "key": "now_showing", "label": "Now Showing"},
            {"type": "slider", "key": "intensity", "label": "Intensity (%)", "min": 0, "max": 100},
            {"type": "toggle", "key": "live_data", "label": "Live Data Arriving"},
            {"type": "toggle", "key": "card_present", "label": "microSD Card Fitted"},
            {"type": "slider", "key": "input_voltage_v", "label": "Input Voltage (V)", "min": 0, "max": 28,
             "step": 0.1},
            {"type": "slider", "key": "temperature_c", "label": "Temperature (C)", "min": 0, "max": 100},
            {"type": "slider", "key": "output_1_current_a", "label": "Output 1 Current (A)", "min": 0, "max": 7,
             "step": 0.1},
            {"type": "slider", "key": "output_2_current_a", "label": "Output 2 Current (A)", "min": 0, "max": 7,
             "step": 0.1},
            {"type": "slider", "key": "output_3_current_a", "label": "Output 3 Current (A)", "min": 0, "max": 7,
             "step": 0.1},
            {"type": "slider", "key": "output_4_current_a", "label": "Output 4 Current (A)", "min": 0, "max": 7,
             "step": 0.1},
        ],
        "error_modes": {
            "communication_timeout": {
                "description": "The controller stops answering",
                "behavior": "no_response",
            },
            "authentication_failed": {
                "description": "The controller refuses the password",
                "behavior": "auth_reject",
            },
            "overcurrent": {
                "description": "Output 2 cuts its power for an overcurrent",
                "behavior": "overcurrent",
            },
            "fuse_blown": {
                "description": "Output 3 has a blown fuse",
                "behavior": "fuse_blown",
            },
        },
    }

    def __init__(self, device_id: str, config: dict | None = None) -> None:
        super().__init__(device_id, config)
        self._config = copy.deepcopy(CONFIG)
        self._saved = copy.deepcopy(CONFIG)
        self._files = dict(FILES)
        self._hidden: set[str] = set()
        self._mode = Mode("live", {"fadeMs": 0})
        self._lasting = self._mode
        self._factors = {"Pix": 255, "Aux:1": 255}
        self._priorities = {"Pix": "Lo", "Aux:1": "Lo"}
        self._identify_until = 0.0
        self._down_until = 0.0
        self._upload: tuple[str, int, int] | None = None
        # Client -> (when it was last heard from, the user it signed in as).
        self._sessions: dict[web.WebSocketResponse, tuple[float, str]] = {}
        # Client -> what it is sent on its own, over and over.
        self._subscriptions: dict[web.WebSocketResponse, asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()
        self._ending: asyncio.Task | None = None
        self.add_change_listener(self._on_change)

    # ── Serving ──

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        """The controller serves its version, its files and its control
        session on one port. The base answers text frames only, and an upload
        is binary ones, so this pumps the session itself."""
        if time.monotonic() < self._down_until:
            return web.Response(status=503)
        if self._silenced:
            await asyncio.sleep(30)
            return web.Response(status=504)
        if request.headers.get("Upgrade", "").casefold() != "websocket":
            return self._web_page(request)
        client = web.WebSocketResponse(max_msg_size=0)
        await client.prepare(request)
        user = request.query.get("user", "admin")
        if not self._signed_in(request):
            await asyncio.sleep(0.03)
            await client.close(code=4001, message=b"Unauthorized")
            return client
        await self._admit(client, user)
        try:
            async for frame in client:
                if frame.type in (WSMsgType.TEXT, WSMsgType.BINARY):
                    await self._take_frame(client, frame.data)
        finally:
            self._clients.discard(client)
            self._sessions.pop(client, None)
            self._unsubscribe(client)
        return client

    def _signed_in(self, request: web.Request) -> bool:
        if self.has_error_behavior("auth_reject"):
            return False
        password = str(self.config.get("password") or "")
        hashed = base64.urlsafe_b64encode(hashlib.sha256(password.encode("utf-8")).digest()).decode("ascii")
        given = request.query.get("auth")
        return not password if given is None else given.rstrip("=") == hashed.rstrip("=")

    async def _admit(self, client: web.WebSocketResponse, user: str) -> None:
        if len(self._sessions) >= MAX_CLIENTS:
            quietest = min(self._sessions, key=lambda held: self._sessions[held][0])
            await self._dismiss(quietest, 0, "Too many clients.")
        self._clients.add(client)
        self._sessions[client] = (time.monotonic(), user)

    async def _dismiss(self, client: web.WebSocketResponse, code: int, text: str) -> None:
        await self.send(client, json.dumps({"notify": "disconnect", "reason": {"code": code, "msg": text}}))
        self._sessions.pop(client, None)
        self._clients.discard(client)
        self._start(client.close())

    def _web_page(self, request: web.Request) -> web.Response:
        self.log_protocol("in", f"GET {request.path}")
        if request.path == "/ver":
            dev = CONSTANTS["dev"]
            return web.json_response({"resp": "version", "result": {
                "apiVer": [{"maj": "v1", "min": [0, API_MINOR]}], "fwVer": CONSTANTS["ver"]["fw"],
                "prodName": dev["prodName"], "prodFamily": FAMILY, "prodFamilyName": dev["prodFamilyName"],
                "nickname": self._config["dev"]["nickname"], "oem": 0, "fwCheckBit": 0,
                "authReqd": bool(self.config.get("password")),
            }}, dumps=lambda body: json.dumps(body, separators=(",", ":")))
        name = self._file_named(unquote(request.path.rsplit("/", 1)[-1]))
        if "/microsd/" not in request.path or name is None:
            return web.Response(status=404)
        return web.Response(body=self._content(name), content_type="application/octet-stream")

    def _start(self, work: Any) -> asyncio.Task:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await super().stop()

    # ── Requests ──

    async def handle_message(self, client: web.WebSocketResponse, message: str) -> None:
        request = json.loads(message)
        name, params = str(request.get("req")), request.get("params") or {}
        if name not in MEMBERS:
            return  # the controller does not answer a request it does not know
        reply: dict[str, Any] = {"resp": name, "id": request.get("id")}
        user = self._sessions[client][1]
        if user == "oper" and name not in OPERATOR_MAY:
            reply = {"resp": name, "err": {"code": 10, "msg": "The user is unauthorized."}}
        else:
            reply.update(self._answer(name, params, client))
        await self.send(client, json.dumps(reply, separators=(",", ":"), ensure_ascii=False))

    def _answer(self, name: str, params: dict[str, Any], client: Any) -> dict[str, Any]:
        try:
            check_order(params, MEMBERS[name])
            if name in NEEDS_CARD and not self.get_state("card_present"):
                raise Refusal(14, "The microSD card was not found.")
            result = self._ANSWERS[name](self, params, client)
        except Refusal as exc:
            return {"err": {"code": exc.code, "msg": str(exc)}}
        except (KeyError, TypeError, ValueError):
            return {"err": {"code": 2, "msg": "Value error."}}
        return {} if result is None else {"result": result}

    async def _take_frame(self, client: web.WebSocketResponse, data: str | bytes) -> None:
        shown = data if isinstance(data, str) else f"<{len(data)} bytes of a file>"
        self.log_protocol("in", shown)
        self._sessions[client] = (time.monotonic(), self._sessions[client][1])
        if self._silenced or await self._lost_on_the_way():
            return
        if isinstance(data, str):
            await self.handle_message(client, data)
        else:
            await self._take_block(client, data)

    async def _lost_on_the_way(self) -> bool:
        """What the Simulator UI's network conditions do to a message."""
        if not self._network_layer:
            return False
        if self._network_layer.should_drop(self.device_id):
            return True
        await self._network_layer.apply_latency(self.device_id)
        return False

    async def _take_block(self, client: web.WebSocketResponse, data: bytes) -> None:
        name, number, offset = struct.unpack(">16sII", data[:24])
        reply: dict[str, Any] = {"resp": name.rstrip(b"\0").decode("ascii"), "id": number}
        if self._upload is not None and offset == self._upload[1]:
            self._keep_block(client, len(data) - 24)
        else:
            reply["err"] = {"code": 2, "msg": "Value error."}
        await self.send(client, json.dumps(reply))

    def _keep_block(self, client: web.WebSocketResponse, count: int) -> None:
        file, got, size = self._upload or ("", 0, 0)
        self._upload = (file, got + count, size)
        if got + count >= size:
            self._upload = None
            self._files[file] = ["Lobby Welcome.scn"] if file.casefold().endswith(".pl") else size // 42
            self._tell("fileChange", {"file": file}, but=client)

    def _tell(self, notice: str, params: dict[str, Any], but: Any = None) -> None:
        """Notify every client except the one whose request caused it."""
        text = json.dumps({"notify": notice, "params": params}, separators=(",", ":"), ensure_ascii=False)
        for client in list(self._clients):
            if client is not but:
                self._start(self.send(client, text))

    # ── Status ──

    def _status(self) -> dict[str, Any]:
        card = [{"typ": "MicroSD", "speed": 10, "fs": "FAT32", "used": 12_527_616, "avail": 520_148_992}]
        return {
            "mode": self._mode.name, "params": self._mode.params, "state": self._mode.state(),
            "store": card if self.get_state("card_present") else [],
            "outInt": [
                {"out": out, "progPri": self._priorities[out], "fc": [255, factor]}
                for out, factor in self._factors.items()
            ],
            "identify": max(0, round(self._identify_until - time.monotonic())),
        }

    def _read_status(self, params: dict, client: Any) -> dict:
        return {"status": self._status()}

    def _report(self, client: Any = None) -> dict[str, Any]:
        """Tell the other clients the new status, and give it as the reply."""
        self.set_state("now_showing", self._showing())
        self.set_state("intensity", round(self._factors["Pix"] / 2.55))
        status = self._status()
        self._tell("statusChange", {"status": status}, but=client)
        return {"status": status}

    def _showing(self) -> str:
        params = self._mode.params
        words = {"live": "Live data", "testData": "Test pattern", "record": f"Recording {params.get('file')}"}
        return words.get(self._mode.name) or str(params.get("file") or params.get("op"))

    def _on_change(self, kind: str, change: dict[str, Any]) -> None:
        """A control moved in the Simulator UI that the controller would
        report by itself."""
        key, value = change.get("key"), change.get("value")
        if kind != "state" or not self._running:
            return
        if key == "intensity" and round(self._factors["Pix"] / 2.55) != round(float(value)):
            self._factors["Pix"] = round(float(value) * 2.55)
            self._report()
        elif key == "card_present":
            self._report()

    # ── Modes ──

    def _enter(self, mode: Mode, client: Any = None) -> dict[str, Any]:
        if mode.length_s is None:
            self._lasting = mode
        self._mode = mode
        if self._ending is not None:
            self._ending.cancel()
        self._ending = None if mode.length_s is None else self._start(self._end_of(mode))
        return self._report(client)

    async def _end_of(self, mode: Mode) -> None:
        """Go back to what was on before once a mode with an end is over."""
        while mode.elapsed < (mode.length_s or 0):
            await asyncio.sleep(0.05)
        self._ending = None
        self._finish(mode)

    def _finish(self, mode: Mode, client: Any = None) -> dict[str, Any]:
        if mode.name == "record":
            self._files[mode.params["file"]] = max(1, int(mode.elapsed * 1000))
            self._tell("fileChange", {"file": mode.params["file"]})
        return self._enter(self._lasting, client)

    def _live(self, params: dict, client: Any) -> dict:
        return self._enter(Mode("live", {"fadeMs": params.get("fadeMs", 0)}), client)

    def _test(self, params: dict, client: Any) -> dict:
        port, count = params.get("pixPortNum", 0), OUTPUTS * (2 if self._config["pix"]["expand"] else 1)
        if not 0 <= port <= count:
            raise Refusal(2, f"Pixel port number {port} is out of range (0, 1..{count}) for this configuration.")
        return self._enter(Mode("testData", {
            "op": params["op"], "color": params.get("color", [0, 0, 0]), "colorRes": "8Bit",
            "pixPortNum": port, "pixNum": params.get("pixNum", 0),
        }), client)

    def _play(self, params: dict, client: Any) -> dict:
        op, fade, length = params["op"], params.get("fadeMs", 0), params.get("durMs", 0)
        if op == "File":
            return self._play_file(params, client)
        color = {"color": params["color"], "colorRes": params.get("colorRes", "8Bit")} if op == "Color" else {}
        shown = {"op": op, **color, "durMs": length, "fadeMs": fade}
        return self._enter(Mode("playback", shown, length / 1000 if length else None), client)

    def _play_file(self, params: dict, client: Any) -> dict:
        file, count, length = self._need_file(params["file"]), params.get("cnt", 0), params.get("durMs", 0)
        if count and length:
            raise Refusal(2, "Scene file operation cannot have both count and duration.")
        self._need_card()
        shown = {"op": "File", "file": file, "cnt": count, "durMs": length, "fadeMs": params.get("fadeMs", 0)}
        held = self._files[file]
        items = held if isinstance(held, list) else []
        if items:
            shown.pop("durMs")
        once = sum(self._files.get(item, 0) for item in items) if items else held
        total = length or count * once
        return self._enter(Mode("playback", shown, total / 1000 if total else None, items), client)

    def _record(self, params: dict, client: Any) -> dict:
        file = params.get("file") or f"Auto-{len(self._files):05d}.scn"
        length = params.get("durMs", 0)
        shown = {"file": file, "start": params.get("start"), "stop": params.get("stop"), "durMs": length}
        return self._enter(Mode("record", shown, length / 1000 if length else 86_400), client)

    def _control_mode(self, params: dict, client: Any) -> dict:
        if params["op"] == "Rst":
            self._mode.restart()
        elif self._mode.length_s is not None:
            return self._finish(self._mode, client)
        return self._report(client)

    def _control_playback(self, params: dict, client: Any) -> None:
        mode, op = self._mode, params["op"]
        if mode.name != "playback":
            raise Refusal(10, f"Not allowed in {mode.name} mode.")
        if op in ("Nxt", "Prv", "NxtRec", "PrvRec"):
            if not mode.items:
                raise Refusal(10, f"{op} only allowed in playlists.")
            mode.item = max(0, mode.item - 1) if op.startswith("Prv") else (mode.item + 1) % len(mode.items)
            mode.restart()
        elif op == "Rst":
            mode.restart()
        else:
            mode.pause({"Paus": True, "Play": False}.get(op, mode.held is None))
        self._report()

    def _set_intensity(self, params: dict, client: Any) -> None:
        for item in params["item"]:
            check_order(item, ("out", "op", "fc", "durMs"))
            out, op = item["out"], item["op"]
            if out != "Pix" and self._config["auxPort"]["mode"][0] != "DMX512Out":
                raise Refusal(2, f"Aux port {out} is not DMX512Out.")
            if op in ("Hi", "Lo"):
                self._priorities[out] = op
            else:
                self._factors[out] = min(255, max(0, int(item["fc"])))
        self._report()

    def _identify(self, params: dict, client: Any) -> dict:
        self._identify_until = time.monotonic() + params["duration"]
        return self._report(client)

    # ── The card ──

    def _need_card(self) -> None:
        if not self.get_state("card_present"):
            raise Refusal(14, "The microSD card was not found.")

    def _file_named(self, name: str) -> str | None:
        return next((file for file in self._files if file.casefold() == name.casefold()), None)

    def _need_file(self, name: str) -> str:
        file = self._file_named(name)
        if file is None:
            raise Refusal(16, f'File "{name}" does not exist.')
        return file

    def _content(self, file: str) -> bytes:
        held = self._files[file]
        return json.dumps(held).encode("utf-8") if isinstance(held, list) else bytes(held * 42)

    def _list_files(self, params: dict, client: Any) -> dict:
        if self._mode.name == "record":
            raise Refusal(7, "The microSD card is busy.")
        return {"files": [
            {"file": file, "size": len(self._content(file)), "attr": "h" if file in self._hidden else "v"}
            for file in self._files if file.casefold().endswith((".scn", ".pl"))
        ]}

    def _file_info(self, params: dict, client: Any) -> dict:
        held = self._files[self._need_file(params["file"])]
        scene = isinstance(held, int)
        return {"durMs": held if scene else 0, "unis": 2 if scene else 0, "pixPorts": OUTPUTS if scene else 0,
                "auxPorts": 0, "valid": scene}

    def _rename(self, params: dict, client: Any) -> None:
        file, new = self._need_file(params["file"]), params["newFile"]
        if PurePosixPath(new).suffix.casefold() != PurePosixPath(file).suffix.casefold():
            raise Refusal(2, "Value error.")
        self._files[new] = self._files.pop(file)
        self._tell("fileChange", {"file": new}, but=client)

    def _delete(self, params: dict, client: Any) -> None:
        for name in params["file"]:
            file = self._need_file(name)
            if file in (self._mode.params.get("file"), *self._mode.items):
                raise Refusal(7, f'File "{file}" is being played.')
            del self._files[file]
        self._tell("fileChange", {"file": ""}, but=client)

    def _hide(self, params: dict, client: Any) -> None:
        file = self._need_file(params["file"])
        self._hidden.discard(file)
        if params["attr"] == "h":
            self._hidden.add(file)
        self._tell("fileChange", {"file": file}, but=client)

    def _format(self, params: dict, client: Any) -> None:
        self._files.clear()
        self._report()
        self._tell("fileChange", {"file": ""}, but=client)

    def _open_upload(self, params: dict, client: Any) -> dict:
        self._upload = (params["file"], 0, int(params["size"]))
        return {"blockLen": BLOCK_BYTES}

    # ── Configuration ──

    def _config_reply(self, client: Any) -> dict[str, Any]:
        reply = {"saved": self._config == self._saved, "config": copy.deepcopy(self._config)}
        self._tell("configChange", reply, but=client)
        return reply

    def _read_config(self, params: dict, client: Any) -> dict:
        return {"saved": self._config == self._saved, "config": self._config}

    def _change_config(self, params: dict, client: Any) -> dict:
        action, before = params["action"], self._config["net"]
        changed = copy.deepcopy(self._config)
        if action in ("revert", "reset"):
            changed = copy.deepcopy(self._saved if action == "revert" else CONFIG)
        merge(changed, params.get("config") or {})
        check_config(changed)
        self._config = changed
        if action in ("save", "reset"):
            self._saved = copy.deepcopy(changed)
        if action == "reset":
            self._drop_everyone(1, "User settings changed.")
        elif changed["net"] != before:
            self._drop_everyone(3, "Network settings changed.")
        return self._config_reply(client)

    def _export(self, params: dict, client: Any) -> dict:
        dev = CONSTANTS["dev"]
        config = copy.deepcopy(self._config)
        config["dev"]["user"] = [
            {"typ": "admin", "key": USER_KEY},
            *({"typ": user["typ"], "key": USER_KEY, "en": user["en"]} for user in self._config["dev"]["user"]),
        ]
        return {"saved": self._config == self._saved, "exportDat": {
            "apiVer": {"maj": "v1", "min": API_MINOR}, "prodFamily": FAMILY,
            "pixPorts": dev["pixPorts"], "auxPorts": dev["auxPorts"], "config": config,
        }}

    def _import(self, params: dict, client: Any) -> dict:
        data = params["exportDat"]
        if data.get("prodFamily") != FAMILY:
            raise Refusal(2, "Value error.")
        config = copy.deepcopy(data["config"])
        if "user" in config.get("dev", {}):
            config["dev"]["user"] = [
                {"typ": user["typ"], "en": user["en"]} for user in config["dev"]["user"] if user["typ"] == "oper"]
        self._config = copy.deepcopy(CONFIG)
        return self._change_config({"action": params["action"], "config": config}, client)

    def _drop_everyone(self, code: int, text: str) -> None:
        async def close() -> None:
            await asyncio.sleep(0.02)
            for client in list(self._clients):
                await self._dismiss(client, code, text)

        self._start(close())

    def _restart(self, params: dict, client: Any) -> None:
        self._mode = self._lasting = Mode("live", {"fadeMs": 0})
        self._drop_everyone(4, "Restarting.")
        self._down_until = time.monotonic() + RESTART_S

    # ── Constants and statistics ──

    def _read_constants(self, params: dict, client: Any) -> dict:
        return {"constant": {**CONSTANTS, "pixTypes": PIXEL_TYPES}}

    def _read_statistics(self, params: dict, client: Any) -> dict:
        live, aux_on = bool(self.get_state("live_data")), self._config["auxPort"]["mode"][0] == "DMX512Out"
        rate, temperature = 40 if live else 0, float(self.get_state("temperature_c"))
        return {"statistic": {
            "net": {"ipAddr": "127.0.0.1", "netmask": "255.0.0.0", "gateway": "0.0.0.0"},
            "dev": {"bankVolt": [round(float(self.get_state("input_voltage_v")) * 1000)],
                    "temp": {"current": temperature, "min": 25.0, "max": max(40.0, temperature)}, "cpu": 4},
            "pixPwrOuts": self._power(),
            "pixData": {"outFrmRate": rate or 1, "inFrmRate": rate, "overrunDrop": 0, "inPartial": 0},
            "auxData": {"outFrmRate": [rate if aux_on else 0], "inFrmRate": [rate if aux_on else 0]},
            "eth": {"extp": {"linkUp": [True, False], "linkSpeed": [1000, 0]}},
            "ethProt": {"inUni": {
                "sACN": {"uniNum": [1, 2], "timedOut": [not live] * 2, "sourceName": ["Console" if live else ""] * 2},
                "artNet": None,
            }},
            "trig": {"fr": [], "av": []},
            "diag": {"errCnt": 0, "err": ""},
        }}

    def _subscribe(self, params: dict, client: Any) -> None:
        self._unsubscribe(client)
        if params["sub"]:
            self._subscriptions[client] = self._start(self._send_statistics(client, params["period"], params["path"]))

    def _unsubscribe(self, client: Any) -> None:
        sending = self._subscriptions.pop(client, None)
        if sending is not None:
            sending.cancel()

    async def _send_statistics(self, client: Any, period: int, paths: list[str]) -> None:
        while True:
            await asyncio.sleep(period)
            statistics = self._read_statistics({}, client)["statistic"]
            due = {name: statistics[name] for name in paths} if any(paths) else statistics
            await self.send(client, json.dumps(
                {"notify": "statisticSub", "params": {"statistic": due}}, separators=(",", ":")))

    def _power(self) -> dict[str, Any]:
        cut = {1: self.has_error_behavior("overcurrent"), 2: self.has_error_behavior("fuse_blown")}
        words = {1: "OvrCur", 2: "FuseBlwn"}
        powered = float(self.get_state("input_voltage_v")) >= 4
        stat, current = [], []
        for index in range(OUTPUTS):
            fault = cut.get(index, False)
            stat.append(words[index] if fault else ("Good" if powered else "Inactv"))
            drawn = float(self.get_state(f"output_{index + 1}_current_a")) if powered and not fault else 0
            current.append(round(drawn * 1000))
        return {"current": current, "fuseGood": [word == "Good" for word in stat], "stat": stat, "voltage": None}

    def _reset_statistics(self, params: dict, client: Any) -> None:
        """Counters go back to zero; this simulator keeps none."""

    _ANSWERS = {
        "statusRead": _read_status, "constantRead": _read_constants, "configRead": _read_config,
        "statisticRead": _read_statistics, "statisticReset": _reset_statistics,
        "statisticSub": _subscribe, "configChange": _change_config,
        "export": _export, "import": _import, "identify": _identify, "restart": _restart,
        "modeLive": _live, "modeTestData": _test, "modePlayback": _play, "modeRecord": _record,
        "modeCtrl": _control_mode, "playbackCtrl": _control_playback, "progInt": _set_intensity,
        "format": _format, "fileAttr": _hide, "fileRen": _rename, "fileDel": _delete, "fileList": _list_files,
        "scnFileInfo": _file_info, "fileUpldStart": _open_upload,
    }

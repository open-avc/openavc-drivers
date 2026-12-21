"""SkySound TCP endpoint with per-connection event subscriptions.

The model follows the configured profile. Choose a profile and reconnect
to exercise a different control surface. The password "invalid" fails.
System maintenance requests are displayed without affecting the host.
"""

from __future__ import annotations

import asyncio
import json
import time
from contextvars import ContextVar

from openavc.simulator.tcp_simulator import TCPSimulator

_CLIENT = ContextVar("skysound_client", default="")
_MICS = {"CM20", "CM50"}
_MIXERS = {"AP08", "AVBridge"} | _MICS
_LIGHTS = {"CM20", "CM50", "CS10", "CS10-D", "CLS120"}
_FIELDS = {
    "channel mute": "channel_mute",
    "channel volume": "arr_gain_info",
    "channel gain": "arr_gain_info",
    "noise-reduction": "noise_reduction",
    "noise-reduction-bypass": "noise_bypass",
}
_PRESETS = [
    {"preset_type": "custom_preset", "preset_name": "Presentation", "preset_id": "P1"},
    {"preset_type": "official_preset", "preset_name": "general_preset", "preset_id": "general_preset"},
]


def _seq(prefix, count, start=1):
    return [prefix + str(i) for i in range(start, count + 1)]


def _channels(model):
    if model == "CM20":
        return ["Microphone Input"]
    if model == "CM50":
        return (
            _seq("Pickup Area ", 8)
            + _seq("Dante Output-", 8)
            + ["Dante Output-Mix-Out", "Analog Output-Mix-Out"]
        )
    if model not in _MIXERS:
        return []
    ap = model == "AP08"
    count = 16 if ap else 4
    mic = 8 if ap else 4
    inputs = (
        _seq("Dante Input-", count)
        + _seq("YealinkAudio Input(Mic)-", mic)
        + _seq("YealinkAudio Input-", mic * 2, mic + 1)
    )
    inputs += (
        ["Analog Input-1", "Analog Input-2", "RCA Input-L", "RCA Input-R", "USB Input-1", "USB Input-2"]
        if ap
        else ["Analog Input", "USB Input"]
    )
    outputs = (
        _seq("Dante Output-", count)
        + _seq("YealinkAudio Output-", 8 if ap else 4)
        + ["Analog Output-1", "Analog Output-2"]
    )
    outputs += ["RCA Output-L", "RCA Output-R", "USB Output-1", "USB Output-2"] if ap else ["USB Output"]
    return inputs + outputs


def _events(model):
    result = [("audio", "mute")]
    if model in _MIXERS:
        result.extend(("audio", e) for e in ("channel-volume", "channel-mute", "channel-signal"))
    if model in ("AP08", "AVBridge"):
        result.extend([("device", "usb"), ("device", "call")])
    if model == "AP08":
        result.append(("audio", "division-room"))
    return result


def _blocks(model, channels):
    if model == "AP08":
        return {("AEC (" + n + ")", "traditional"): "close" for n in channels[:8]}
    if model in _MICS:
        return {(n, mode): "low" for n in channels[:1] for mode in ("traditional", "ai")}
    return {}


def _switch(value):
    return "on" if value else "off"


def _enabled(value):
    return {"on": True, "off": False}[value]


def _wire(verb, body):
    return (verb + " " + json.dumps(body, separators=(",", ":")) + "\r\n").encode()


def _volume(value, old, mode, volume):
    if type(value) is not int:
        raise ValueError("Expected integer")
    low, high = (0, 100) if volume else (-60, 20)
    if not low <= value <= high:
        raise ValueError("Outside channel range")
    target = value + old if mode == "adjust" else value
    return min(high, max(low, target))


def _reading(row):
    return {**row, "value": int(_enabled(row["value"]))}


def _groups(layout):
    return {"room_info": [{"room_id": list(map(int, group.split("+")))} for group in layout.split("|")]}


def _require(valid):
    if not valid:
        raise ValueError("Unsupported parameter")


class YealinkSkySoundSimulator(TCPSimulator):
    """Choose the profile in device settings. Auto simulates AP08."""

    SIMULATOR_INFO = {  # noqa: RUF012 - the catalog reads this literal
        "driver_id": "yealink_skysound",
        "name": "Yealink SkySound Simulator",
        "category": "audio",
        "transport": "tcp",
        "default_port": 6024,
        "delimiter": "\r\n",
        "initial_state": {
            "model": "AP08",
            "muted": False,
            "call_state": "idle",
            "room_layout": "1 | 2 | 3",
            "usb_1": False,
            "usb_2": False,
            "volume": 50,
            "gain": 0,
            "channel_muted": False,
            "signal": -22,
            "pin": True,
            "lobe": False,
            "led_enabled": True,
            "pickup_fence": False,
            "amplifier_fence": False,
            "locating": False,
            "preset": "",
            "system": "",
            "reject": False,
            "reject_events": False,
            "mute_color": "red",
            "unmute_color": "green",
        },
        "controls": [
            {"key": "model", "label": "Simulated model", "type": "indicator"},
            {"key": "muted", "label": "Device muted", "type": "toggle"},
            {
                "key": "call_state",
                "label": "Call state",
                "type": "select",
                "options": ["idle", "incoming", "talk"],
            },
            {
                "key": "room_layout",
                "label": "AP08 rooms",
                "type": "select",
                "options": ["1 | 2 | 3", "1+2 | 3", "1 | 2+3", "1+3 | 2", "1+2+3"],
            },
            {"key": "usb_1", "label": "USB 1 connected", "type": "toggle"},
            {"key": "usb_2", "label": "USB 2 connected", "type": "toggle"},
            {
                "key": "volume",
                "label": "First channel volume",
                "type": "slider",
                "min": 0,
                "max": 100,
                "step": 1,
            },
            {
                "key": "gain",
                "label": "First channel gain",
                "type": "slider",
                "min": -60,
                "max": 20,
                "step": 1,
            },
            {"key": "channel_muted", "label": "First channel muted", "type": "toggle"},
            {"key": "signal", "label": "Signal peak", "type": "slider", "min": -90, "max": 0, "step": 1},
            {"key": "pin", "label": "AP08 GPIO 1 high", "type": "toggle"},
            {"key": "lobe", "label": "CM50 first pickup active", "type": "toggle"},
            {"key": "led_enabled", "label": "Event LED", "type": "toggle"},
            {"key": "pickup_fence", "label": "CM50 pickup fence", "type": "toggle"},
            {"key": "amplifier_fence", "label": "CM50 amplifier fence", "type": "toggle"},
            {"key": "locating", "label": "Location light", "type": "toggle"},
            {"key": "preset", "label": "Recalled preset", "type": "indicator"},
            {"key": "system", "label": "System request", "type": "indicator"},
            {"key": "reject", "label": "Echo changes without applying them", "type": "toggle"},
            {"key": "reject_events", "label": "Refuse subscriptions", "type": "toggle"},
        ],
        "delays": {"command_response": 0.005},
    }

    def __init__(self, device_id, config=None):
        super().__init__(device_id, config)
        profile = self.config.get("profile", "Auto")
        self.model = "AP08" if profile == "Auto" else profile
        self.set_state("model", self.model)
        self.channels = _channels(self.model)
        self._roster = [
            {"name": n, "channel_id": 30000 + i, "usage": f"NODE-{i}-GAIN"}
            for i, n in enumerate(self.channels)
        ]
        self._values = {n: {"volume": 50, "gain": 0, "channel_muted": False} for n in self.channels}
        self.noise = _blocks(self.model, self.channels)
        self.bypass = {f"AI NR (Mix Out {i})": "on" for i in (1, 2)}
        self._subscriptions = {}
        self._last = {}
        self._clock = {}
        self._pump = None

    def set_state(self, key, value):
        super().set_state(key, value)
        # A quick change and reversal can otherwise fall between two
        # samples. Make the next sample publish the final reading.
        event = {
            "muted": "mute",
            "volume": "channel-volume",
            "gain": "channel-volume",
            "channel_muted": "channel-mute",
            "room_layout": "division-room",
            "call_state": "call",
            "usb_1": "usb",
            "usb_2": "usb",
        }.get(key)
        if event and hasattr(self, "_last"):
            for ref in list(self._last):
                if ref[1][1] == event:
                    self._last.pop(ref)

    async def start(self, port):
        await super().start(port)
        self._pump = asyncio.create_task(self._run_events())

    async def stop(self):
        if self._pump:
            self._pump.cancel()
            await asyncio.gather(self._pump, return_exceptions=True)
            self._pump = None
        self._subscriptions.clear()
        self._last.clear()
        self._clock.clear()
        await super().stop()

    async def authenticate_client(self, reader, writer, client_id):
        password = self.config.get("password")
        if password:
            writer.write(b"Password:\r\n")
            await writer.drain()
            raw = await reader.readline()
            if password == "invalid" or raw.rstrip(b"\r\n") != password.encode():
                writer.write(b"Invalid Password!\r\nPassword:\r\n")
                await writer.drain()
                return False
        _CLIENT.set(client_id)
        self._subscriptions[client_id] = {}
        writer.write(b"welcome yealink centralcontrol\r\n")
        await writer.drain()
        return True

    def _info(self):
        return {
            "model": self.model,
            "serialnumber": "SKYSIM01",
            "vendor": "Yealink",
            "macaddress": "02:00:00:00:00:01",
            "firmware": "1.0",
            "hardware": "1",
            "cc-version": "1.0",
        }

    def _network(self):
        result = {
            "network-list": [
                {
                    "type": 0,
                    "port-type": 4,
                    "mode": 0,
                    "ip": "192.0.2.1",
                    "mask": "255.255.255.0",
                    "gateway": "",
                    "primary-dns": "",
                    "second-dns": "",
                }
            ]
        }
        if self.model not in ("CM20", "CS10"):
            result["dante-name"] = self.model + "-sim"
        return result

    def _gpio(self, request):
        _require(self.model == "AP08")
        groups = []
        for group in request["hal_list"]:
            mode = group["mode"]
            _require(mode in ("input", "output") and group["type"] == "gpio")
            status = [
                {"index": i, "status": "high" if i == 1 and self.get_state("pin") else "low"}
                for i in group["index"]
                if 0 <= i <= 7
            ]
            groups.append({"type": "gpio", "mode": mode, "status": status})
        return {"hal_list": groups}

    def _channel_read(self, name, key):
        return self.get_state(key) if name == self.channels[0] else self._values[name][key]

    def _channel_rows(self, kind, names):
        key = {"channel mute": "channel_muted", "channel volume": "volume", "channel gain": "gain"}[kind]
        rows = []
        for name in names:
            value = self._channel_read(name, key)
            rows.append({"name": name, "value": _switch(value) if key == "channel_muted" else value})
        return rows

    def _noise_rows(self, params):
        _require(self.noise)
        keys = [(r["name"], r["mode"]) for r in params] if params else self.noise
        return [{"name": k, "mode": m, "level": self.noise[k, m]} for k, m in keys]

    def _array(self, kind, p):
        field = _FIELDS[kind]
        if kind == "noise-reduction":
            return {field: self._noise_rows(p.get(field))}
        if kind == "noise-reduction-bypass":
            _require(self.model == "AP08")
            keys = [r["name"] for r in p[field]] if field in p else self.bypass
            return {field: [{"name": k, "mode": "ai", "bypass": self.bypass[k]} for k in keys]}
        _require(self.channels)
        if kind == "channel volume" and not p:
            kind = "channel gain"
        return {field: self._channel_rows(kind, p.get(field, self.channels))}

    def _get(self, verb, p):
        reads = {
            "system get sys-info": self._info,
            "network get info": self._network,
            "system get hardware": lambda: self._gpio(p),
            "system get encryption-status": lambda: {"status": "inactive"},
            "system get support-notify-event": lambda: {
                "notify-event": [{"module": m, "event": e} for m, e in _events(self.model)]
            },
            "audio get mute": lambda: {"status": _switch(self.get_state("muted"))},
            "call get state": lambda: {
                "call-status": self.get_state("call_state"),
                "app-info": {"id": "", "name": "", "version": ""},
            },
            "system get led-preset enable": lambda: {"enable": _switch(self.get_state("led_enabled"))},
            "system get led-preset config": lambda: {
                "event": p["event"],
                "color": self.get_state(p["event"] + "_color"),
            },
            "audio get preset": lambda: {"preset_info": _PRESETS},
            "audio get channel info": lambda: {"channel_name": self._roster},
            "audio get lobe-enable": lambda: {"max_channel_count": 8, "channel_enable": [True] * 8},
            "audio get lobe-activation": lambda: {"active_status": [self.get_state("lobe")] + [False] * 7},
            "audio get mic-area-config": lambda: {
                "acoustic_fence": {k: _switch(self.get_state(k + "_fence")) for k in p["acoustic_fence"]}
            },
            "division-room get config": lambda: _groups(self.get_state("room_layout")),
        }
        if verb in reads:
            return reads[verb]()
        return self._array(verb.removeprefix("audio get "), p)

    def _level_change(self, kind, row):
        name = row["name"]
        key = {"channel mute": "channel_muted", "channel volume": "volume", "channel gain": "gain"}[kind]
        if kind == "channel mute":
            value = _enabled(row["value"])
        else:
            mode = row.get("mode", "assign")
            _require(mode in ("adjust", "assign"))
            value = _volume(row["value"], self._channel_read(name, key), mode, kind == "channel volume")
        self._values[name][key] = value
        if name == self.channels[0]:
            self.set_state(key, value)

    def _set_array(self, kind, p):
        for row in p[_FIELDS[kind]]:
            if kind == "noise-reduction":
                key = (row["name"], row["mode"])
                _require(key in self.noise and row["level"] in ("close", "low", "middle", "high"))
                self.noise[key] = row["level"]
            elif kind == "noise-reduction-bypass":
                _require(row["mode"] == "ai" and row["name"] in self.bypass)
                self.bypass[row["name"]] = _switch(_enabled(row["bypass"]))
            else:
                self._level_change(kind, row)

    def _change_rooms(self, p):
        groups = [r["room_id"] for r in p["room_info"]]
        _require(sorted(n for g in groups for n in g) == [1, 2, 3])
        self.set_state("room_layout", " | ".join("+".join(map(str, g)) for g in groups))

    def _change_fence(self, p):
        for area, value in p["acoustic_fence"].items():
            _require(area in ("pickup", "amplifier"))
            self.set_state(area + "_fence", _enabled(value))

    def _subscriptions_for(self, verb, p):
        client = _CLIENT.get()
        subscriptions = self._subscriptions.setdefault(client, {})
        for entry in p["notify-event"]:
            pair = (entry["module"], entry["event"])
            _require(pair in _events(self.model))
            self._last.pop((client, pair), None)
            self._clock.pop((client, pair), None)
            if verb == "system set unsubscribe":
                subscriptions.pop(pair, None)
            else:
                params = entry.get("param", {})
                _require(
                    all(
                        set(params.get(k, [])) <= self._values.keys()
                        for k in ("channel_mute", "channel_signal", "arr_gain_info")
                    )
                )
                subscriptions[pair] = params

    def _set_mute(self, value):
        self.set_state("muted", _enabled(value))
        client = _CLIENT.get()
        pair = ("audio", "mute")
        params = self._subscriptions.get(client, {}).get(pair, {})
        if params.get("report_same_src") == 0:
            self._last[client, pair] = {"status": int(self.get_state("muted"))}

    def _set(self, verb, p):
        changes = {
            "audio set mute": lambda: self._set_mute(p["status"]),
            "audio set preset": lambda: self.set_state("preset", p["preset_name"]),
            "system set status": lambda: self.set_state("system", p["status"]),
            "system set locating-status": lambda: self.set_state("locating", _enabled(p["status"])),
            "system set led-preset enable": lambda: self.set_state("led_enabled", _enabled(p["enable"])),
            "system set led-preset config": lambda: self.set_state(p["event"] + "_color", p["color"]),
            "audio set mic-area-config": lambda: self._change_fence(p),
            "division-room set config": lambda: self._change_rooms(p),
        }
        if verb in changes:
            changes[verb]()
        else:
            self._set_array(verb.removeprefix("audio set "), p)

    def _supported(self, verb):
        limits = {
            "led-preset enable": _LIGHTS,
            "led-preset config": _MICS,
            "mic-area-config": {"CM50"},
            "lobe-enable": {"CM50"},
            "lobe-activation": {"CM50"},
            "preset": _MIXERS,
        }
        suffix = verb.split(" ", 2)[-1]
        if verb.startswith("division-room"):
            return self.model == "AP08"
        return suffix not in limits or self.model in limits[suffix]

    def handle_command(self, data):
        try:
            head, brace, tail = data.decode().strip().partition("{")
            verb = head.strip()
            params = json.loads(brace + tail) if brace else {}
            _require(isinstance(params, dict) and self._supported(verb))
            if verb in ("system set subscribe", "system set unsubscribe"):
                if self.get_state("reject_events") and verb == "system set subscribe":
                    return b"subscribe-fail\r\n"
                self._subscriptions_for(verb, params)
            elif " get " in verb:
                return _wire(verb, self._get(verb, params))
            elif not self.get_state("reject"):
                self._set(verb, params)
            return _wire(verb, params)
        except (KeyError, TypeError, ValueError, IndexError):
            return data.rstrip(b"\r\n") + b"\r\n"

    def _signal(self, params):
        peak = self.get_state("signal")
        return {
            "channel_signal": [
                {
                    "usage": name,
                    "pre_level": 2285,
                    "post_level": 2285,
                    "pre_peak": peak,
                    "post_peak": peak,
                    "pre_rms": peak - 1,
                    "post_rms": peak - 1,
                }
                for name in params.get("channel_signal", [])
                if name in self._values
            ]
        }

    def _channel_event(self, event, params):
        if event == "channel-mute":
            rows = self._channel_rows("channel mute", params.get("channel_mute", self.channels))
            return {"channel_mute": [_reading(r) for r in rows]}
        names = params.get("arr_gain_info", self.channels)
        rows = []
        for kind in ("volume", "gain"):
            rows.extend({**r, "type": kind} for r in self._channel_rows("channel " + kind, names))
        return {"arr_gain_info": rows}

    def _event(self, event, params):
        if event == "mute":
            return {"status": int(self.get_state("muted"))}
        if event == "call":
            return {"status": self.get_state("call_state")}
        if event == "usb":
            return {
                "usb": [{"id": key, "status": _switch(self.get_state(key))} for key in ("usb_1", "usb_2")]
            }
        if event == "division-room":
            return _groups(self.get_state("room_layout"))
        if event == "channel-signal":
            return self._signal(params)
        return self._channel_event(event, params)

    async def _publish(self, client, pair, params):
        module, event = pair
        key = (client, pair)
        now = time.monotonic()
        if now < self._clock.get(key, 0):
            return
        payload = self._event(event, params)
        if event == "channel-signal":
            self._clock[key] = now + params.get("freq", 200) / 1000
        elif payload == self._last.get(key):
            return
        self._last[key] = payload
        message = {"module": module, "event": event, "timestamp": int(time.time() * 1000), "data": payload}
        await self.push_to(client, _wire("system notify event", message))

    async def _run_events(self):
        while True:
            await asyncio.sleep(0.05)
            for client, subscriptions in list(self._subscriptions.items()):
                if client not in self._clients:
                    self._subscriptions.pop(client, None)
                    self._last = {k: v for k, v in self._last.items() if k[0] != client}
                    self._clock = {k: v for k, v in self._clock.items() if k[0] != client}
                    continue
                for pair, params in list(subscriptions.items()):
                    await self._publish(client, pair, params)

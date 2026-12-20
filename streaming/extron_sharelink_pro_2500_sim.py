"""ShareLink Pro 2500 SIS session simulator after SSH authentication."""

import asyncio
import re
from contextvars import ContextVar

from openavc.simulator.tcp_simulator import TCPSimulator

ESC = "\x1b"
PEOPLE = {
    "1358418984": ("alex", "Alex", "windows,miracast"),
    "1406210687": ("sam", "Sam", "macOS,airplay"),
    "1592446298": ("guest", "Guest", "android,extron"),
}
SWITCHES = {
    ESC + "{}PIPS": ("hdmi_window", "Pips"),
    "{}!": ("hdmi_passthrough", "In"),
    "1*{}F": ("freeze", "Frz1*"),
    "1*{}Z": ("audio_mute", "Amt1*"),
    ESC + "{}AUSW": ("auto_hdmi", "Ausw"),
    ESC + "H{}MODE": ("hdmi_enabled", "ModeH"),
    ESC + "A1*{}SHAR": ("airplay", "SharA1*"),
    ESC + "X{}SHAR": ("webshare", "SharX"),
    "{}X": ("panel_lock", "Exe"),
}


class ShareLinkSimulator(TCPSimulator):
    SIMULATOR_INFO = {
        "driver_id": "extron_sharelink_pro_2500",
        "name": "Extron ShareLink Pro 2500",
        "category": "streaming",
        "transport": "tcp",
        "default_port": 22023,
        "delimiter": "\r",
        "push_state": True,
        "initial_state": {
            "alex": "Sharing",
            "sam": "Sharing",
            "guest": "Disconnected",
            "hdmi_signal": True,
            "secondary": True,
            "hdmi_window": False,
            "hdmi_passthrough": False,
            "freeze": False,
            "audio_mute": False,
            "volume": -30,
            "auto_hdmi": True,
            "hdmi_enabled": True,
            "airplay": True,
            "webshare": True,
            "panel_lock": False,
            "display": 1,
            "mirror_group": 1,
            "extend_group": 6,
            "access": 3,
            "mute0": 0,
            "mute1": 0,
            "full": "0",
        },
        "controls": [
            {
                "type": "select",
                "key": "alex",
                "label": "Alex (Miracast)",
                "options": [
                    "Disconnected",
                    "Pending",
                    "Connected",
                    "Requesting",
                    "Sharing",
                ],
            },
            {
                "type": "select",
                "key": "sam",
                "label": "Sam (AirPlay)",
                "options": [
                    "Disconnected",
                    "Pending",
                    "Connected",
                    "Requesting",
                    "Sharing",
                ],
            },
            {
                "type": "select",
                "key": "guest",
                "label": "Guest (ShareLink app)",
                "options": [
                    "Disconnected",
                    "Pending",
                    "Connected",
                    "Requesting",
                    "Sharing",
                ],
            },
            {"type": "toggle", "key": "hdmi_signal", "label": "Wired HDMI signal"},
            {"type": "toggle", "key": "secondary", "label": "Second display connected"},
            {"type": "toggle", "key": "hdmi_passthrough", "label": "HDMI pass-through"},
            {"type": "toggle", "key": "hdmi_window", "label": "HDMI window"},
            {"type": "toggle", "key": "freeze", "label": "Output freeze"},
            {"type": "toggle", "key": "audio_mute", "label": "Audio mute"},
            {
                "type": "slider",
                "key": "volume",
                "label": "Analog volume (dB)",
                "min": -100,
                "max": 0,
                "step": 1,
            },
        ],
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._session = ContextVar("sharelink_session", default=None)
        self._verbose = set()
        self._timer = None
        self._placement = list(PEOPLE)

    async def on_client_connected(self, client_id):
        self._session.set(client_id)
        if self._timer is None:
            self._timer = asyncio.create_task(self._notifications())
        return b"Extron Electronics, ShareLink Pro 2500\r\n"

    async def stop(self):
        if self._timer:
            self._timer.cancel()
            await asyncio.gather(self._timer, return_exceptions=True)
            self._timer = None
        self._verbose.clear()
        await super().stop()

    def _status(self, uid):
        return self.get_state(PEOPLE[uid][0]) if uid in PEOPLE else "Disconnected"

    def _connected(self):
        return [uid for uid in self._placement if self._status(uid) != "Disconnected"]

    def _full(self):
        uid = self.get_state("full")
        if self._status(uid) == "Sharing":
            return uid + "*1"
        self.set_state("full", "0")
        return "0"

    def _signal(self):
        return int(self.get_state("hdmi_signal") and self.get_state("hdmi_enabled"))

    def _reports(self):
        reports = {
            tuple(self._status(uid) for uid in PEOPLE): "UserChg",
            "count": f"SharK{len(self._connected())}",
            "full": "SharF" + self._full(),
            "input": f"In00 {self._signal()}",
            "volume": self._volume(""),
            "secondary": f"Hdcp1*{int(self.get_state('secondary'))}",
        }
        for key, tag in SWITCHES.values():
            reports[key] = tag + str(int(self.get_state(key)))
        for i in (0, 1):
            reports[i] = f"Vmt{i}*{self.get_state('mute' + str(i))}"
        return reports

    async def _notifications(self):
        previous = self._reports()
        while True:
            await asyncio.sleep(0.08)
            reports = self._reports()
            changed = [v for k, v in reports.items() if previous.get(k) != v]
            previous = reports
            self._verbose.intersection_update(self._clients)
            if changed:
                payload = self._lines(changed)
                for client in tuple(self._verbose):
                    await self.push_to(client, payload)

    @staticmethod
    def _lines(lines):
        return ("\r\n".join(lines) + "\r\n").encode("utf-8")

    def _row(self, uid, slots):
        _, name, client = PEOPLE[uid]
        state = self._status(uid)
        sharing = state == "Sharing"
        stream = str(int(uid) + 100) if sharing else ""
        content = client + (",screen" if sharing else ",none")
        size = [""] * 4
        if sharing:
            width = 10000 // len(slots)
            size = [str(slots.index(uid) * width), "0", str(width), "10000"]
        port = str(1057377 + list(PEOPLE).index(uid)) if sharing else ""
        return "*".join(
            [
                uid,
                name,
                stream,
                content,
                str(int(state != "Pending")),
                *size,
                "120",
                port,
                "",
            ]
        )

    def _roster(self):
        users = self._connected()
        slots = [uid for uid in users if self._status(uid) == "Sharing"]
        return "SharL" + "\r\n".join(self._row(uid, slots) for uid in users) + "\r\n"

    def _access(self, value):
        if value:
            self.set_state("access", int(value))
        access = self.get_state("access")
        return f"SharM{access}*{2 if access == 2 else 1}"

    def _moderate(self, op, uid, answer):
        if self.get_state("access") != 2:
            return "E14"
        expected = {"C": "Pending", "R": "Requesting"}[op]
        if self._status(uid) != expected:
            return "E13"
        states = {"C": ("Disconnected", "Connected"), "R": ("Connected", "Sharing")}
        self.set_state(PEOPLE[uid][0], states[op][int(answer)])
        return f"Shar{op}{uid}*{answer}"

    def _end(self, op, uid):
        if uid != "0" and uid not in self._connected():
            return "E13"
        for target in self._connected() if uid == "0" else [uid]:
            key = PEOPLE[target][0]
            if op == "D":
                self.set_state(key, "Disconnected")
            elif self._status(target) == "Sharing":
                self.set_state(key, "Connected")
        self._full()
        return "Shar" + op + uid

    def _show(self, uid):
        if uid != "0" and self._status(uid) != "Sharing":
            return "E13"
        self.set_state("full", uid)
        return "SharF" + self._full()

    def _swap(self, a, b):
        if a == b or any(self._status(uid) != "Sharing" for uid in (a, b)):
            return "E13"
        x, y = self._placement.index(a), self._placement.index(b)
        self._placement[x], self._placement[y] = b, a
        return f"SharW{a}*{b}"

    def _sharing(self, body):
        if m := re.fullmatch(r"M([123]?)", body):
            return self._access(m[1])
        if m := re.fullmatch(r"([CR])(\d{10})\*([01])", body):
            return self._moderate(*m.groups())
        if m := re.fullmatch(r"([SD])(0|\d{10})", body):
            return self._end(*m.groups())
        if m := re.fullmatch(r"W(\d{10})\*(\d{10})", body):
            return self._swap(*m.groups())
        if m := re.fullmatch(r"F(?:(\d{10})\*1|0)", body):
            return self._show(m[1] or "0")
        if body == "L0":
            return self._roster()
        return {"K": f"SharK{len(self._connected())}", "F": "SharF" + self._full()}.get(
            body, "E10"
        )

    def _volume(self, value):
        current = self.get_state("volume")
        if value in ("+", "-"):
            current += 1 if value == "+" else -1
        elif value:
            current = int(value)
        self.set_state("volume", max(-100, min(current, 0)))
        return f"Vol-{abs(self.get_state('volume')):03d}"

    def _layout(self, body):
        if m := re.fullmatch(r"D([12]?)", body):
            if m[1]:
                self.set_state("display", int(m[1]))
            return "OmodD" + str(self.get_state("display"))
        extended = self.get_state("display") == 2
        if extended != body.startswith("E"):
            return "E14"
        key = "extend_group" if extended else "mirror_group"
        group = body.removeprefix("E")
        if group and group not in {str(i) for i in range(1, 12)}:
            return "E13"
        if group:
            self.set_state(key, int(group))
        return "Omod" + ("E" if extended else "") + f"{self.get_state(key)}*1"

    def _video(self, cmd):
        if m := re.fullmatch(r"([01])(?:\*([012]))?B", cmd):
            key = "mute" + m[1]
            if m[2]:
                self.set_state(key, int(m[2]))
            return "Vmt" + m[1] + "*" + str(self.get_state(key))
        signal = self._signal()
        rate = "1920x1080@60.00Hz" if signal else "0x0@0Hz"
        replies = {
            "0LS": f"In00 {signal}",
            "1LS": "In01 " + rate,
            "I1HDCP": f"HdcpI1*{signal * 2}",
        }
        for index in (0, 1):
            attached = index == 0 or self.get_state("secondary")
            replies[f"O{index}HDCP"] = f"HdcpO{index}*{int(attached)}"
            replies[f"S{index}SSAV"] = (
                f"SsavS{index}*{int(not (signal or self._connected()))}"
            )
            replies[f"{index}RATE"] = f"Rate{index}*{45 if index else 66}"
        return replies.get(cmd.removeprefix(ESC), "E10")

    def _switch(self, cmd):
        for template, (key, tag) in SWITCHES.items():
            if cmd == template.replace("*{}", "").replace("{}", ""):
                return tag + str(int(self.get_state(key)))
            if cmd in (template.format("0"), template.format("1")):
                value = cmd == template.format("1")
                self.set_state(key, value)
                return tag + str(int(value))
        return None

    def _session_reply(self, cmd):
        fixed = {
            ESC + "0ECHO": "Echo0",
            "1I": "Inf01*ShareLink Pro 2500",
            "N": "Pno60-1970-01",
            "*Q": "1.00.0010",
            ESC + "CN": "Ipn ShareLink-Pro-12-34-56",
            ESC + "20STAT": "20Stat37",
            "1*\\": f"Vtyp1*{self._signal() * 2}",
        }
        if cmd in fixed:
            return fixed[cmd]
        if cmd == ESC + "3CV":
            self._verbose.add(self._session.get())
            return "Vrb3"
        return self._switch(cmd)

    def _reply(self, cmd):
        if switch := self._session_reply(cmd):
            return switch
        if m := re.fullmatch(r"([+-]|-?\d{1,3})?V", cmd):
            return self._volume(m[1])
        if cmd.startswith(ESC) and cmd.endswith("SHAR"):
            return self._sharing(cmd[1:-4])
        if cmd.startswith(ESC) and cmd.endswith("OMOD"):
            return self._layout(cmd[1:-4])
        return self._video(cmd)

    def handle_command(self, data):
        return self._lines([self._reply(data.decode("ascii").strip("\r\n").upper())])

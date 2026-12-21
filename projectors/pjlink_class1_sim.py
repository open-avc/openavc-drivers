"""PJLink projector simulator with selectable class, sign-in and UDP feedback."""

import asyncio
import hashlib
import re
import secrets
from contextvars import ContextVar

from openavc.simulator.tcp_simulator import TCPSimulator


class PjlinkClass1Simulator(TCPSimulator):
    SIMULATOR_INFO = {
        "driver_id": "pjlink_class1",
        "name": "PJLink Class 1 and Class 2 Projector Simulator",
        "push_state": True,
        "category": "projector",
        "transport": "tcp",
        "default_port": 4352,
        "delimiter": "\r",
        "initial_state": {
            "power": "off",
            # PJLink input codes: 1x=RGB, 2x=Video, 3x=Digital, 5x=Network
            "input": "31",  # 31 = HDMI 1
            "mute_video": False,
            "mute_audio": False,
            "lamp_hours": 450,
            "filter_hours": 320,
            "freeze": False,
            "signal": "1920x1080",
            "speaker": 20,
            "microphone": 10,
            "accessories": True,
            "link_ready": False,
            "error_status": "000000",
            "projector_name": "PJLink Simulator",
            "manufacturer": "OpenAVC",
            "product_name": "Virtual Projector",
        },
        "controls": [
            {"type": "power", "key": "power"},
            {
                "type": "select",
                "key": "input",
                "options": ["11", "12", "31", "32", "51", "3A", "61"],
                "labels": {
                    "11": "VGA 1",
                    "12": "VGA 2",
                    "31": "HDMI 1",
                    "32": "HDMI 2",
                    "51": "Network",
                    "3A": "HDBaseT (Class 2)",
                    "61": "Internal (Class 2)",
                },
                "label": "Input",
            },
            {"type": "toggle", "key": "mute_video", "label": "Video Mute"},
            {"type": "toggle", "key": "mute_audio", "label": "Audio Mute"},
            {
                "type": "select",
                "key": "signal",
                "label": "Class 2 input signal",
                "options": ["1920x1080", "3840x2160", "1280x720", "-", "*"],
                "labels": {"-": "No signal", "*": "Unknown signal"},
            },
            {"type": "toggle", "key": "freeze", "label": "Freeze image (Class 2)"},
            {
                "type": "toggle",
                "key": "accessories",
                "label": "Filter, freeze and audio controls (refresh information after changing)",
            },
            {
                "type": "toggle",
                "key": "link_ready",
                "label": "Announce PJLink ready (Class 2)",
            },
            {
                "type": "slider",
                "key": "filter_hours",
                "label": "Filter hours",
                "min": 0,
                "max": 20000,
                "step": 1,
            },
            {"type": "indicator", "key": "speaker", "label": "Simulated speaker steps"},
            {
                "type": "indicator",
                "key": "microphone",
                "label": "Simulated microphone steps",
            },
            {"type": "indicator", "key": "lamp_hours", "label": "Lamp Hours"},
            {"type": "indicator", "key": "error_status", "label": "Error Status"},
        ],
        "delays": {
            "command_response": 0.03,
        },
        "error_modes": {
            "lamp_warning": {
                "description": "Lamp approaching end of life",
                "set_state": {"lamp_hours": 19500},
            },
            "overtemp": {
                "description": "Projector overheating",
                "set_state": {"error_status": "002000"},
            },
            "lamp_failure": {
                "description": "Lamp has failed",
                "set_state": {"error_status": "020000"},
            },
            "filter_clogged": {
                "description": "Air filter needs cleaning",
                "set_state": {"error_status": "000020"},
            },
            "password_changed": {
                "description": (
                    "The PJLink password was changed on the projector "
                    "(every command is answered PJLINK ERRA)"
                ),
                "behavior": "custom",
            },
        },
    }

    _POWER_MAP = {"off": "0", "on": "1", "cooling": "2", "warming": "3"}
    _INPUTS = {
        "11": "VGA 1",
        "12": "VGA 2",
        "31": "HDMI 1",
        "32": "HDMI 2",
        "51": "Network",
    }
    _EXTENDED = {"3A": "HDBaseT", "61": "Internal player"}
    _CONTROLS = {"FREZ": "freeze", "SVOL": "speaker", "MVOL": "microphone"}

    def __init__(self, device_id, config=None):
        super().__init__(device_id, config)
        self._session = ContextVar("pjlink_login", default=None)
        self._transition_task = None
        self._warmup_time = 3.0
        self._cooldown_time = 2.0
        self._class2 = str(self.config.get("simulated_class", "2")) == "2"
        self._notifications = self._class2 and self.config.get("notifications", False)
        self._inputs = (
            {**self._INPUTS, **self._EXTENDED} if self._class2 else self._INPUTS
        )

        if not self._class2:
            self._class1_controls()

    def _class1_controls(self):
        keys = {
            "power",
            "input",
            "mute_video",
            "mute_audio",
            "lamp_hours",
            "error_status",
        }
        controls = []
        for control in self.SIMULATOR_INFO["controls"]:
            if control["key"] == "input":
                control = dict(control, options=list(self._inputs), labels=self._inputs)
            if control["key"] in keys:
                controls.append(control)
        self.SIMULATOR_INFO = dict(self.SIMULATOR_INFO, controls=controls)

    async def stop(self):
        if self._transition_task:
            self._transition_task.cancel()
            await asyncio.gather(self._transition_task, return_exceptions=True)
            self._transition_task = None
        await super().stop()

    async def on_client_connected(self, client_id):
        if self.config.get("password"):
            challenge = secrets.token_hex(4)
            self._session.set(challenge)
            return f"PJLINK 1 {challenge}\r".encode()
        self._session.set("")
        return b"PJLINK 0\r"

    def _authenticated(self, cmd):
        challenge = self._session.get()
        password = self.config.get("password", "")
        if not password:
            return cmd
        if not challenge:
            return ""
        if len(challenge) == 8:
            prefix = hashlib.md5((challenge + password).encode("ascii")).hexdigest()
        else:
            if not re.match("[0-9a-fA-F]{32}", cmd):
                return ""
            nonce = bytes.fromhex(cmd[:32])
            mixed = bytes(a ^ b for a, b in zip(nonce, bytes.fromhex(challenge)))
            prefix = (
                cmd[:32]
                + hashlib.sha256((mixed.hex() + password).encode("ascii")).hexdigest()
            )
        if secrets.compare_digest(prefix, cmd[: len(prefix)]):
            return cmd[len(prefix) :]
        return ""

    def handle_command(self, data):
        cmd = data.decode("ascii", "ignore").strip()
        if "password_changed" in self.active_errors:
            return b"PJLINK ERRA\r"
        if cmd == "PJLINK 2" and self.config.get("password"):
            challenge = secrets.token_hex(16)
            self._session.set(challenge)
            return f"PJLINK 2 {challenge}\r".encode()
        cmd = self._authenticated(cmd)
        if not cmd:
            return b"PJLINK ERRA\r"
        frame = re.fullmatch(r"(%[12][A-Za-z0-9]{4}) (.+)", cmd)
        if not frame:
            return None
        tag, param = frame[1].upper(), frame[2]
        result = self._reply(tag, param)
        return f"{tag}={result}\r".encode("utf-8")

    def _reply(self, tag, param):
        level, code = tag[1], tag[2:]
        if level == "2" and not self._class2:
            return "ERR1"
        if code in ("INST", "INPT", "INNM"):
            return self._input(level, code, param)
        if level == "2":
            return self._extra(code, param)
        action = {"POWR": self._power, "AVMT": self._mute}.get(code)
        if action:
            return action(param)
        return self._info(code) if param == "?" else "ERR2"

    def _info(self, code):
        lamp_on = int(self.get_state("power") == "on")
        return {
            "NAME": self.get_state("projector_name"),
            "INF1": self.get_state("manufacturer"),
            "INF2": self.get_state("product_name"),
            "CLSS": "2" if self._class2 else "1",
            "INFO": "OpenAVC simulator",
            "ERST": self.get_state("error_status"),
            "LAMP": f"{self.get_state('lamp_hours')} {lamp_on}",
        }.get(code, "ERR1")

    def _input(self, level, code, param):
        inputs = self._INPUTS if level == "1" else self._inputs
        if code == "INST":
            return " ".join(inputs) if param == "?" else "ERR2"
        if code == "INNM":
            if level == "1":
                return "ERR1"
            return inputs.get(param[1:], "ERR2") if param.startswith("?") else "ERR2"
        if self.get_state("power") != "on":
            return "ERR3"
        if param == "?":
            return self.get_state("input")
        if param not in inputs:
            return "ERR2"
        self.set_state("input", param)
        return "OK"

    def _extra(self, code, param):
        if code in self._CONTROLS:
            return self._control(code, param)
        if param != "?":
            return "ERR2"
        if code == "IRES":
            return (
                self.get_state("signal") if self.get_state("power") == "on" else "ERR3"
            )
        if code == "FILT":
            return (
                str(self.get_state("filter_hours"))
                if self.get_state("accessories")
                else "ERR1"
            )
        return {
            "SNUM": "SIM-0002",
            "SVER": "2.10",
            "RRES": "1920x1080",
            "RLMP": "SIM-L1 SIM-L2",
            "RFIL": "SIM-F1" if self.get_state("accessories") else "",
        }.get(code, "ERR1")

    def _control(self, code, param):
        if not self.get_state("accessories"):
            return "ERR1"
        if self.get_state("power") != "on":
            return "ERR3"
        if code == "FREZ" and param == "?":
            return str(int(self.get_state("freeze")))
        if param not in ("0", "1"):
            return "ERR2"
        key = self._CONTROLS[code]
        if code == "FREZ":
            self.set_state(key, param == "1")
        else:
            level = self.get_state(key) + (1 if param == "1" else -1)
            self.set_state(key, max(0, min(level, 100)))
        return "OK"

    def _power(self, param):
        power = self.get_state("power")
        if param == "?":
            return self._POWER_MAP[power]
        if param not in ("0", "1"):
            return "ERR2"
        if param == "1" and power in ("off", "cooling"):
            self.set_state("power", "warming")
            self._schedule_transition("on", self._warmup_time)
        elif param == "0" and power in ("on", "warming"):
            self.set_state("power", "cooling")
            self.set_state("freeze", False)
            self._schedule_transition("off", self._cooldown_time)
        return "OK"

    def _mute(self, param):
        if self.get_state("power") != "on":
            return "ERR3"
        if param == "?":
            flags = int(self.get_state("mute_video")) + 2 * int(
                self.get_state("mute_audio")
            )
            return ("30", "11", "21", "31")[flags]
        if param not in ("10", "11", "20", "21", "30", "31"):
            return "ERR2"
        if param[0] in ("1", "3"):
            self.set_state("mute_video", param[1] == "1")
        if param[0] in ("2", "3"):
            self.set_state("mute_audio", param[1] == "1")
        return "OK"

    def set_state(self, key, value):
        if key == "input" and value not in self._inputs:
            return
        old = self.get_state(key)
        super().set_state(key, value)
        if self._notifications and old != value:
            self._notify(key, value)

    def _notify(self, key, value):
        send = getattr(self, "send_to_listener", None)
        if not send:
            return
        if key == "power":
            command = "POWR=" + str(int(value in ("on", "warming")))
        elif key == "error_status":
            command = f"ERST={value}"
        elif key == "input":
            command = f"INPT={value}"
        elif key == "link_ready" and value:
            command = "LKUP=02:00:00:00:00:02"
        else:
            return
        send(f"%2{command}\r".encode("ascii"), 4352)

    def _schedule_transition(self, target, delay):
        if self._transition_task and not self._transition_task.done():
            self._transition_task.cancel()
        self._transition_task = asyncio.create_task(self._do_transition(target, delay))

    async def _do_transition(self, target, delay):
        await asyncio.sleep(delay)
        self.set_state("power", target)

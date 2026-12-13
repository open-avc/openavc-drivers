"""
Marshall Zoom Box Camera (Marshall CGI) — Simulator.

Simulates a Marshall CV355-27X-IP's HTTP CGI as Marshall's CGI Command V3
workbook describes it and as three CV355-27X-IP (firmware VCCA201) answered
it on 2026-12-13:

* ``/command/inquiry.cgi?inqjs=<group>`` answers ``var Name="value"`` lines
  for system, camera, imaging, ptzf, tally, presetposition, network, srt, rtmp
  and user (the values the bench units reported, seeded below). A group the
  camera lacks answers 400.
* ``/command/<cgi>.cgi?<Name>=<value>`` answers 200 with an empty body, 400
  for a value or parameter refused (a pan/tilt move, Home, Zoom Tracking, IR
  receive), 502 for a camera.cgi parameter the camera does not have, and 403
  for an unknown CGI.

What the bench units did and the workbook does not say is modelled on
purpose, so the driver's handling of it can be seen: zoom, focus moves,
presets and Motionless Preset refused with 500 in standby; Focus Near, Far,
Stop and One Push refused with 500 in auto focus; brightness and gamma refused
with 500 and hue and saturation acknowledged and not applied in the default
image mode; gain, shutter, iris and the red/blue gains acknowledged and not
applied outside their modes, and a shutter or iris write landing in the
read-only priority field in that priority mode; a zoom past the Digital Zoom
Limit stopping at the limit; Smart AF answered after ``smart_af_delay``
seconds (default 16) and a stream turned on or off after ``stream_delay``
(default 4.5); a recalled preset that was never stored zooming fully wide.

Sign-in: HTTP Digest, realm "Secure", MD5, qop auth, user ``admin`` (or the
configured ``username``). With a ``password`` configured only that password is
accepted; with none, any password but ``invalid`` is.

Zoom follows what a CV355-27X-IP measured, computed from when a move started
so the position advances between reads with no background task: about 880
counts/s at speed 0 to 6,600 at 7, and a Zoom To Position answered as it
arrives (1.7 s wide to mid zoom, 2.9 s mid to full optical). Power changes
``standby_delay`` seconds after Standby (default 16) and ``wake_delay``
seconds after Power On (default 19); both can be set lower to test quickly. A
reboot answers 503 for ``reboot_downtime`` seconds (default 5).

Error modes: ``communication_timeout`` (answers nothing) and
``password_changed`` (every request is refused 401).

Driver: marshall_zoom_box
Transport: http
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from openavc.simulator.http_simulator import HTTPSimulator

REALM = "Secure"

# Inquiry group -> the parameters it reports, in the bench units' order.
GROUPS: dict[str, list[str]] = {
    "system": [
        "Power", "ModelName", "SoftVersion", "FWVersion", "Serial", "Uptime", "Time",
        "NtpService", "NtpServer", "NtpSynchronized", "TimeZoneIndex", "DstMode", "Protocol",
        "BaudRate", "ViscaAddress", "PelcoDAddress", "RebootType", "DailyRebootTime",
        "TimingRebootTime",
    ],
    "camera": [
        "FocusMode", "AFSensitivity", "AFFrame", "ZoomTracking", "PresetAF", "SmartAF",
        "PresetMode", "DZoomLimit", "Mirror", "PictureEffect", "AudioIn", "MicLineSelect",
        "AudioInVolume", "AudioDelay", "AudioDelayTime", "AudInCodec", "Resolution",
        "OutputSource", "HdmiColor", "ColorSpace", "OverlayTopLeftMode", "OverlayTopLeftText",
        "OverlayTopRightMode", "OverlayTopRightText",
        "ImageCodec1", "ImageSize1", "FrameRate1", "BitRate1", "CBR1", "IFrameRatio1",
        "ImageCodec2", "ImageSize2", "FrameRate2", "BitRate2", "CBR2", "IFrameRatio2",
        "ImageCodec3", "ImageSize3", "FrameRate3", "BitRate3", "CBR3", "IFrameRatio3",
        "Multicast", "DanteEnable",
    ],
    "imaging": [
        "ExposureMode", "ExposureCompensation", "ExposureExposureTimePri", "ExposureIrisPri",
        "ExposureGain", "ExposureExposureTime", "ExposureIris", "ExposureMaxGain", "SmartAE",
        "VisibilityEnhancerLevel", "WhiteBalanceMode", "WhiteBalanceCrGain",
        "WhiteBalanceCbGain", "DetailLevel", "NoiseReduction2DLevel", "NoiseReduction3DLevel",
        "ImageMode", "DigitalBrightLevel", "ColorHue", "ColorSaturation", "GammaLevel", "ICR",
        "BlackLevel", "IrisShutterSequence",
    ],
    "ptzf": ["AbsolutePTZF"],
    "tally": ["TallyCMMDMode", "TallyControl", "TallyLevel"],
    "presetposition": ["CallMode"],
    "network": [
        "CameraName", "Location", "Dhcp", "Ip", "Subnetmask", "Gateway", "PrimaryDns",
        "CurrentIp", "CurrentSubnetmask", "CurrentGateway", "CurrentPrimaryDns",
        "MacAddress", "HttpPort", "HttpsPort", "RTSPPort1", "RTSPPort2", "RTSPPort3",
    ],
    "srt": [
        "SRTEnable", "SRTSource", "SRTConnectMode", "SRTUrl", "SRTPort", "SRTStreamID",
        "SRTLatency", "SRTEncryption", "SRTPassphraseUsed",
    ],
    "rtmp": [
        "RtmpEnable", "RtmpServerUrl1", "RtmpStreamKey1Used", "AuthenRtmp",
        "AuthenRtmpUserName", "AuthenRtmpPasswordUsed", "RtmpStatus",
    ],
    "user": ["AuthenRTSP", "AdminInfo"],
}

_ONOFF = ("on", "off")
_INT = re.compile(r"^-?\d+$")
OK = (200, "")
NG = (400, "")
BUSY = (500, "")


def _range(lo: int, hi: int):
    return lambda v: bool(_INT.match(v)) and lo <= int(v) <= hi


def _one_of(*words: str):
    return lambda v: v in words


# (cgi, parameter) -> what the camera accepts. Read-only parameters are absent.
WRITABLE: dict[tuple[str, str], Any] = {
    ("camera", "FocusMode"): _one_of("auto", "manual"),
    ("camera", "AFSensitivity"): _one_of("low", "middle", "high"),
    ("camera", "AFFrame"): _one_of("center", "full", "auto"),
    ("camera", "PresetAF"): _one_of(*_ONOFF),
    ("camera", "SmartAF"): _one_of(*_ONOFF),
    ("camera", "DZoomLimit"): _one_of(*(f"x{n}" for n in range(1, 13))),
    ("camera", "Mirror"): _one_of("off", "mirror", "flip", "mirror+flip"),
    ("camera", "PictureEffect"): _one_of("off", "neg", "bw"),
    ("camera", "AudioIn"): _one_of(*_ONOFF),
    ("camera", "MicLineSelect"): _one_of("mic", "line"),
    ("camera", "AudioInVolume"): _range(0, 10),
    ("camera", "ImageCodec1"): _one_of("h265", "off"),
    ("camera", "ImageCodec2"): _one_of("h264", "off"),
    ("camera", "ImageCodec3"): _one_of("h264", "off"),
    ("camera", "BitRate1"): _range(2000, 20000),
    ("camera", "BitRate2"): _range(2000, 20000),
    ("camera", "BitRate3"): _range(512, 5000),
    ("camera", "Multicast"): _one_of(*_ONOFF),
    ("imaging", "ExposureMode"): _one_of("auto", "shutter", "iris", "manual"),
    ("imaging", "ExposureCompensation"): _range(0, 10),
    ("imaging", "ExposureExposureTime"): _range(0, 21),
    ("imaging", "ExposureIris"): _range(0, 15),
    ("imaging", "ExposureGain"): _range(1, 16),
    ("imaging", "ExposureMaxGain"): _range(4, 16),
    ("imaging", "VisibilityEnhancerLevel"): _range(0, 3),
    ("imaging", "WhiteBalanceMode"): _one_of("auto", "atw", "indoor", "outdoor", "onepushwb", "sodiumlamp", "manual"),
    ("imaging", "WhiteBalanceCrGain"): _range(0, 128),
    ("imaging", "WhiteBalanceCbGain"): _range(0, 128),
    ("imaging", "WhiteBalanceOnePushTrg"): _one_of("on"),
    ("imaging", "DetailLevel"): _range(0, 14),
    ("imaging", "NoiseReduction2DLevel"): _range(0, 3),
    ("imaging", "NoiseReduction3DLevel"): _range(0, 3),
    ("imaging", "ImageMode"): _one_of("default", "custom"),
    ("imaging", "DigitalBrightLevel"): _range(0, 15),
    ("imaging", "ColorHue"): _range(0, 15),
    ("imaging", "ColorSaturation"): _range(0, 15),
    ("imaging", "GammaLevel"): _range(0, 3),
    ("tally", "TallyControl"): _one_of(*_ONOFF),
    ("tally", "TallyLevel"): _one_of("off", "low", "high"),
    ("tally", "TallyCMMDMode"): _one_of("link", "normal"),
    ("presetposition", "CallMode"): _one_of("freeze", "normal"),
    # Letters, digits and hyphens (a space, dot or underscore is refused).
    ("network", "CameraName"): lambda v: bool(re.fullmatch(r"[A-Za-z0-9-]{1,16}", v)),
    ("srt", "SRTEnable"): _one_of(*_ONOFF),
    ("srt", "SRTConnectMode"): _one_of("caller", "listener"),
    ("srt", "SRTUrl"): lambda v: True,
    ("srt", "SRTPort"): _range(1024, 65534),
    ("srt", "SRTLatency"): _range(20, 8000),
    ("rtmp", "RtmpEnable"): _one_of(*_ONOFF),
    ("rtmp", "RtmpServerUrl1"): lambda v: True,
}

# Zoom counts per second at each measured speed step (CV355-27X-IP, 1.1 s
# moves from wide); speeds between are interpolated geometrically.
_ZOOM_RATES = {0: 876, 2: 1826, 4: 3905, 7: 6575}
_FOCUS_RATE = {0: 20, 7: 160}
_FOCUS_RANGE = (0, 0x0FFF)
_OPTICAL_MAX = 0x4000
_DIGITAL_MAX = 0x7AC0
# Seconds per zoom count when a Zoom To Position travels (measured): the wide
# half of optical 1.74 s, the tele half 2.9 s; digital is not measured.
_ZOOM_S_WIDE = 1.74 / 8192
_ZOOM_S_TELE = 2.9 / 8192
_ZOOM_S_DIGITAL = 1.0 / (_DIGITAL_MAX - _OPTICAL_MAX)
# A preset recall is answered about this long after it starts, plus the zoom.
_PRESET_OVERHEAD_S = 1.1
# Picture settings refused (500) or ignored in the default image mode.
_CUSTOM_REFUSED = {"DigitalBrightLevel", "GammaLevel"}
_CUSTOM_IGNORED = {"ColorHue", "ColorSaturation"}


def _rate(table: dict[int, float], speed: int) -> float:
    steps = sorted(table)
    speed = max(steps[0], min(steps[-1], speed))
    for lo, hi in zip(steps, steps[1:]):
        if lo <= speed <= hi:
            return table[lo] * (table[hi] / table[lo]) ** ((speed - lo) / (hi - lo))
    return float(table[steps[-1]])


def _seconds(cfg: dict, key: str, default: float) -> float:
    return float(cfg.get(key, default) or 0)


def _zoom_seconds(a: int, b: int) -> float:
    lo, hi = sorted((a, b))
    wide = max(0, min(hi, 8192) - lo)
    tele = max(0, min(hi, _OPTICAL_MAX) - max(lo, 8192))
    digital = max(0, hi - max(lo, _OPTICAL_MAX))
    return wide * _ZOOM_S_WIDE + tele * _ZOOM_S_TELE + digital * _ZOOM_S_DIGITAL


class MarshallZoomBoxSimulator(HTTPSimulator):

    SIMULATOR_INFO = {
        "driver_id": "marshall_zoom_box",
        "name": "Marshall Zoom Box Camera Simulator",
        "category": "camera",
        "transport": "http",
        "default_port": 80,
        "initial_state": {
            # system
            "Power": "on", "ModelName": "CV355-27X-IP", "SoftVersion": "VCCA201 ",
            "FWVersion": "VKF100_VKG101_VUP201_VUR202_VUT103_VUS106", "Serial": "VEMB02227",
            "Uptime": "51 min", "Time": "1410100051525", "NtpService": "off",
            "NtpServer": "pool.ntp.org", "NtpSynchronized": "0", "TimeZoneIndex": "20",
            "DstMode": "off", "Protocol": "visca", "BaudRate": "9600", "ViscaAddress": "0",
            "PelcoDAddress": "1", "RebootType": "disable", "DailyRebootTime": "00:00",
            "TimingRebootTime": "1 HR",
            # camera
            "FocusMode": "auto", "AFSensitivity": "middle", "AFFrame": "auto",
            "ZoomTracking": "off", "PresetAF": "on", "SmartAF": "off", "PresetMode": "std",
            "DZoomLimit": "x1", "Mirror": "off", "PictureEffect": "off", "AudioIn": "off",
            "MicLineSelect": "line", "AudioInVolume": "6", "AudioDelay": "off",
            "AudioDelayTime": "1", "AudInCodec": "aac_48k", "Resolution": "1080p_5994",
            "OutputSource": "hdmi+stream", "HdmiColor": "yuv422", "ColorSpace": "standard",
            "OverlayTopLeftMode": "off", "OverlayTopLeftText": "", "OverlayTopRightMode": "off",
            "OverlayTopRightText": "",
            "ImageCodec1": "h265", "ImageSize1": "1920,1080", "FrameRate1": "59.94",
            "BitRate1": "7000", "CBR1": "on", "IFrameRatio1": "30",
            "ImageCodec2": "h264", "ImageSize2": "1920,1080", "FrameRate2": "59.94",
            "BitRate2": "7000", "CBR2": "on", "IFrameRatio2": "30",
            "ImageCodec3": "h264", "ImageSize3": "640,360", "FrameRate3": "29.97",
            "BitRate3": "1000", "CBR3": "on", "IFrameRatio3": "15",
            "Multicast": "off", "DanteEnable": "off",
            # imaging
            "ExposureMode": "auto", "ExposureCompensation": "5", "ExposureExposureTimePri": "6",
            "ExposureIrisPri": "11", "ExposureGain": "1", "ExposureExposureTime": "6",
            "ExposureIris": "11", "ExposureMaxGain": "10", "SmartAE": "off",
            "VisibilityEnhancerLevel": "0", "WhiteBalanceMode": "auto", "WhiteBalanceCrGain": "64",
            "WhiteBalanceCbGain": "64", "DetailLevel": "7", "NoiseReduction2DLevel": "1",
            "NoiseReduction3DLevel": "2", "ImageMode": "default", "DigitalBrightLevel": "7",
            "ColorHue": "7", "ColorSaturation": "7", "GammaLevel": "3", "ICR": "off",
            "BlackLevel": "auto", "IrisShutterSequence": "forward",
            # ptzf (composed into AbsolutePTZF)
            "Zoom": 0, "Focus": 0x031D,
            # tally
            "TallyCMMDMode": "link", "TallyControl": "off", "TallyLevel": "off",
            # presetposition
            "CallMode": "normal",
            # network
            "CameraName": "CV355-27X-IP", "Location": "Default", "Dhcp": "on",
            "Ip": "192.168.4.50", "Subnetmask": "255.255.252.0", "Gateway": "192.168.4.1",
            "PrimaryDns": "192.168.4.1", "CurrentIp": "192.168.4.50",
            "CurrentSubnetmask": "255.255.252.0", "CurrentGateway": "192.168.4.1",
            "CurrentPrimaryDns": "192.168.4.1", "MacAddress": "00:23:a8:ff:7f:f4",
            "HttpPort": "80", "HttpsPort": "81", "RTSPPort1": "8554", "RTSPPort2": "8557",
            "RTSPPort3": "8556",
            # srt
            "SRTEnable": "off", "SRTSource": "stream2", "SRTConnectMode": "caller", "SRTUrl": "",
            "SRTPort": "0", "SRTStreamID": "", "SRTLatency": "120", "SRTEncryption": "none",
            "SRTPassphraseUsed": "0",
            # rtmp
            "RtmpEnable": "off", "RtmpServerUrl1": "", "RtmpStreamKey1Used": "0",
            "AuthenRtmp": "off", "AuthenRtmpUserName": "", "AuthenRtmpPasswordUsed": "0",
            "RtmpStatus": "RTMP disable",
            # user
            "AuthenRTSP": "off", "AdminInfo": "admin",
            # simulator bookkeeping
            "last_preset": "",
        },
        "delays": {"command_response": 0.02},
        "controls": [
            {"type": "select", "key": "Power", "label": "Power", "options": ["on", "standby"]},
            {"type": "select", "key": "TallyControl", "label": "Tally lamp", "options": ["on", "off"]},
            {"type": "select", "key": "FocusMode", "label": "Focus mode", "options": ["auto", "manual"]},
            {"type": "select", "key": "ExposureMode", "label": "Exposure mode",
             "options": ["auto", "shutter", "iris", "manual"]},
            {"type": "select", "key": "WhiteBalanceMode", "label": "White balance",
             "options": ["auto", "atw", "indoor", "outdoor", "onepushwb", "sodiumlamp", "manual"]},
            {"type": "select", "key": "ImageMode", "label": "Image mode", "options": ["default", "custom"]},
            {"type": "select", "key": "ImageCodec2", "label": "Stream 2", "options": ["h264", "off"]},
            {"type": "select", "key": "ImageCodec3", "label": "Stream 3", "options": ["h264", "off"]},
            {"type": "select", "key": "AuthenRTSP", "label": "RTSP authentication", "options": ["off", "on"]},
            {"type": "select", "key": "RtmpStreamKey1Used", "label": "RTMP stream key set",
             "options": ["0", "1"]},
            {"type": "indicator", "key": "Zoom", "label": "Zoom"},
            {"type": "indicator", "key": "Focus", "label": "Focus"},
            {"type": "indicator", "key": "last_preset", "label": "Last preset recalled"},
        ],
        "error_modes": {
            "communication_timeout": {
                "description": "Camera stops answering",
                "behavior": "no_response",
            },
            "password_changed": {
                "description": "The camera's password was changed: every request is refused (HTTP 401)",
                "behavior": "custom",
            },
        },
    }

    def __init__(self, device_id: str, config: dict | None = None):
        super().__init__(device_id, config)
        cfg = self.config or {}
        self._username = str(cfg.get("username", "") or "admin")
        self._password = str(cfg.get("password", "") or "")
        self._standby_delay = _seconds(cfg, "standby_delay", 16.0)
        self._wake_delay = _seconds(cfg, "wake_delay", 19.0)
        self._reboot_downtime = _seconds(cfg, "reboot_downtime", 5.0)
        self._smart_af_delay = _seconds(cfg, "smart_af_delay", 16.0)
        self._stream_delay = _seconds(cfg, "stream_delay", 4.5)
        self._nonces: set[str] = set()
        self._presets: dict[int, tuple[int, int]] = {}
        # axis -> (counts per second, start time, start position)
        self._moves: dict[str, tuple[float, float, int]] = {}
        self._power_change: tuple[str, float] | None = None
        self._down_until = 0.0
        # Seconds the current request's answer waits (the camera answers a
        # zoom to position or a preset recall as it arrives, and some writes
        # slowly).
        self._answer_delay = 0.0
        self.requests: list[str] = []

    # ── Positions and power, advanced lazily ──

    def _bounds(self, axis: str) -> tuple[int, int]:
        if axis == "focus":
            return _FOCUS_RANGE
        return 0, self._zoom_max()

    def _axis(self, axis: str) -> int:
        move = self._moves.get(axis)
        if move is None:
            return int(self.state.get(axis.capitalize(), 0))
        rate, t0, p0 = move
        lo, hi = self._bounds(axis)
        return int(max(lo, min(hi, p0 + rate * (time.monotonic() - t0))))

    def _stop(self, axis: str) -> None:
        if axis in self._moves:
            self.set_state(axis.capitalize(), self._axis(axis))
            del self._moves[axis]

    def _start(self, axis: str, direction: int, speed: int) -> None:
        self._stop(axis)
        table = _ZOOM_RATES if axis == "zoom" else _FOCUS_RATE
        self._moves[axis] = (direction * _rate(table, speed), time.monotonic(), self._axis(axis))

    def _zoom_max(self) -> int:
        limit = str(self.state.get("DZoomLimit", "x1"))
        return _OPTICAL_MAX if limit == "x1" else _DIGITAL_MAX

    def _settle_power(self) -> None:
        if self._power_change and time.monotonic() >= self._power_change[1]:
            self.set_state("Power", self._power_change[0])
            self._power_change = None

    def _standby(self) -> bool:
        return self.state.get("Power") == "standby"

    def _value(self, name: str) -> str:
        if name == "AbsolutePTZF":
            zoom, focus = self._axis("zoom"), self._axis("focus")
            # Keep the Simulator UI's indicators moving with the camera.
            for key, value in (("Zoom", zoom), ("Focus", focus)):
                if self.state.get(key) != value:
                    self.set_state(key, value)
            return f"0000,0000,{zoom:04x},{focus:04x}"
        value = self.state.get(name, "")
        if isinstance(value, bool):  # a Simulator UI toggle stores a real boolean
            return "on" if value else "off"
        return str(value)

    # ── Authentication ──

    def _challenge(self) -> tuple[int, str, dict[str, str]]:
        nonce = secrets.token_hex(8)
        self._nonces.add(nonce)
        return 401, "401 Authorization Required", {
            "WWW-Authenticate": f'Digest algorithm="MD5", qop="auth", realm="{REALM}", nonce="{nonce}"',
        }

    def _digest(self, password: str, method: str, fields: dict[str, str]) -> str:
        ha1 = hashlib.md5(f"{self._username}:{REALM}:{password}".encode()).hexdigest()
        ha2 = hashlib.md5(f"{method}:{fields.get('uri', '')}".encode()).hexdigest()
        tail = f"{fields.get('nc', '')}:{fields.get('cnonce', '')}:{fields.get('qop', '')}:" if fields.get("qop") else ""
        return hashlib.md5(f"{ha1}:{fields['nonce']}:{tail}{ha2}".encode()).hexdigest()

    def _authorized(self, method: str, headers: dict[str, str]) -> bool:
        auth = next((v for k, v in headers.items() if k.lower() == "authorization"), "")
        if not auth.startswith("Digest "):
            return False
        fields = {k.lower(): v.strip('"') for k, v in re.findall(r'(\w+)=("[^"]*"|[^,\s]+)', auth[7:])}
        if fields.get("username") != self._username or fields.get("nonce") not in self._nonces:
            return False
        answer = fields.get("response", "")
        if self._password:
            return answer == self._digest(self._password, method, fields)
        return answer != self._digest("invalid", method, fields)

    # ── Dispatch ──

    async def respond_http(self, request, method, path, headers, body):
        """Answer as the camera does: a zoom to position and a preset recall
        as they arrive, Smart AF and a stream change slowly."""
        self._answer_delay = 0.0
        response = await super().respond_http(request, method, path, headers, body)
        if self._answer_delay > 0:
            await asyncio.sleep(self._answer_delay)
        return response

    def handle_request(self, method: str, path: str, headers: dict[str, str], body: str):
        if time.monotonic() < self._down_until:
            return 503, "Service Unavailable"
        if "password_changed" in self.active_errors or not self._authorized(method, headers):
            return self._challenge()
        self.requests.append(f"{method} {path}")
        self._settle_power()
        parts = urlsplit(path)
        m = re.fullmatch(r"/command/([a-z0-9]+)\.cgi", parts.path)
        if method != "GET" or m is None:
            return 404, "404 Not Found"
        query = {k: v[-1] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
        return self._route(m.group(1), query)

    def _route(self, cgi: str, query: dict[str, str]):
        if cgi == "inquiry":
            return self._inquiry(query.get("inqjs", ""))
        if cgi not in GROUPS and cgi != "main":
            return 403, "403 Forbidden"
        if len(query) != 1:
            return NG
        (param, value), = query.items()
        return self._write(cgi, param, value)

    def _inquiry(self, group: str):
        if group not in GROUPS:
            return NG
        return 200, "".join(f'var {name}="{self._value(name)}"\r\n' for name in GROUPS[group])

    def _write(self, cgi: str, param: str, value: str):
        special = {"main": self._main, "ptzf": self._ptzf, "presetposition": self._preset}.get(cgi)
        if special is not None:
            return special(param, value)
        accepts = WRITABLE.get((cgi, param))
        if accepts is None:
            # The web server answers 502 for a camera.cgi parameter this
            # camera lacks (PanFlip, PTZAssist...); other CGIs answer 400.
            return (502, "An error occurred while reading CGI reply (no response received)") if cgi == "camera" else NG
        if not accepts(value):
            return NG
        return self._apply(param, value)

    def _apply(self, param: str, value: str):
        handled = self._mode_rules(param, value)
        if handled is not None:
            return handled
        if param == "CameraName":
            value = value[:16]
        elif param == "SmartAF":
            self._answer_delay = self._smart_af_delay
        elif param.startswith("ImageCodec") or param.startswith("BitRate"):
            self._answer_delay = self._stream_delay
        self._tally_rules(param, value)
        refused = self._streaming_rules(param, value)
        if refused is not None:
            return refused
        self.set_state(param, value)
        return OK

    def _mode_rules(self, param: str, value: str):
        """Writes the camera answers and does not apply, or refuses, outside a
        mode (measured). None when the write goes ahead."""
        for rule in (self._image_mode_rule, self._exposure_rule, self._white_balance_rule):
            answer = rule(param, value)
            if answer is not None:
                return answer
        return None

    def _image_mode_rule(self, param: str, value: str):
        if self.state.get("ImageMode") == "custom":
            return None
        if param in _CUSTOM_REFUSED:
            return BUSY
        return OK if param in _CUSTOM_IGNORED else None

    def _exposure_rule(self, param: str, value: str):
        exposure = self.state.get("ExposureMode")
        priority = {"ExposureExposureTime": "shutter", "ExposureIris": "iris"}.get(param)
        if priority is None:
            return OK if param == "ExposureGain" and exposure != "manual" else None
        if exposure == priority:
            self.set_state(f"{param}Pri", value)
        elif exposure == "manual":
            self.set_state(param, value)
        return OK

    def _white_balance_rule(self, param: str, value: str):
        if param == "WhiteBalanceOnePushTrg":
            return OK
        manual_only = param in ("WhiteBalanceCrGain", "WhiteBalanceCbGain")
        return OK if manual_only and self.state.get("WhiteBalanceMode") != "manual" else None

    def _tally_rules(self, param: str, value: str) -> None:
        """In link mode the lamp and its brightness switch together."""
        if self.state.get("TallyCMMDMode") != "link":
            return
        lamp_on = param == "TallyControl" and value == "on"
        level_up = param == "TallyLevel" and value in ("low", "high")
        if lamp_on:
            self.set_state("TallyLevel", "high")
        if level_up:
            self.set_state("TallyControl", "on")

    def _streaming_rules(self, param: str, value: str):
        if param == "SRTEnable":
            return self._srt_rule(value)
        if param == "RtmpEnable":
            return self._rtmp_rule(value)
        return None

    def _srt_rule(self, value: str):
        no_destination = self.state.get("SRTConnectMode") == "caller" and not self.state.get("SRTUrl")
        return NG if value == "on" and no_destination else None

    def _rtmp_rule(self, value: str):
        if value == "off":
            self.set_state("RtmpStatus", "RTMP disable")
            return None
        ready = bool(self.state.get("RtmpServerUrl1")) and str(self.state.get("RtmpStreamKey1Used")) == "1"
        if not ready:
            return NG
        self.set_state("RtmpStatus", "Connection success")
        return None

    def _main(self, param: str, value: str):
        handler = {
            ("System", "on"): self._power, ("System", "standby"): self._power,
            ("System", "reboot"): self._reboot,
            ("FactoryDefault", "soft"): self._factory_reset, ("FactoryDefault", "hard"): self._factory_reset,
        }.get((param, value))
        return NG if handler is None else handler(value)

    def _power(self, value: str):
        delay = self._wake_delay if value == "on" else self._standby_delay
        self._power_change = (value, time.monotonic() + delay)
        if delay <= 0:
            self._settle_power()
        return OK

    def _reboot(self, value: str):
        self._down_until = time.monotonic() + self._reboot_downtime
        return OK

    def _factory_reset(self, value: str):
        keep = {k: self.state.get(k) for k in GROUPS["network"]} if value == "soft" else {}
        for key, initial in self.SIMULATOR_INFO["initial_state"].items():
            self.set_state(key, keep.get(key, initial))
        self._presets.clear()
        return OK

    # ── Zoom and focus ──

    def _ptzf(self, param: str, value: str):
        if self._standby():
            return BUSY  # every zoom and focus write in standby, a stop included
        if param == "AbsoluteZoom":
            return self._zoom_to(value)
        if param != "Move" or "," not in value:
            return NG
        word, _, arg = value.partition(",")
        if not self._focus_word_allowed(word, arg):
            return BUSY
        handler = {"stop": self._move_stop, "onepushaf": lambda _arg: OK}.get(word)
        return handler(arg) if handler else self._move(word, arg)

    def _focus_word_allowed(self, word: str, arg: str) -> bool:
        """Focus moves, their stop and one push answer 500 in auto focus."""
        focus_word = word in ("onepushaf", "near", "far") or (word, arg) == ("stop", "focus")
        return not focus_word or self.state.get("FocusMode") == "manual"

    def _zoom_to(self, value: str):
        try:
            position = int(value, 16)
        except ValueError:
            return NG
        if not 0 <= position <= _DIGITAL_MAX:
            return NG
        position = min(position, self._zoom_max())  # stops at the digital zoom limit
        self._stop("zoom")
        self._answer_delay = 0.05 + _zoom_seconds(self._axis("zoom"), position)
        self.set_state("Zoom", position)
        return OK

    def _move_stop(self, arg: str):
        axis = {"zoom": "zoom", "focus": "focus"}.get(arg)
        if axis is None:
            return NG  # stop,motor: there is no pan/tilt
        self._stop(axis)
        return OK

    def _move(self, word: str, arg: str):
        moves = {"tele": ("zoom", 1), "wide": ("zoom", -1), "far": ("focus", 1), "near": ("focus", -1)}
        if word not in moves or not _INT.match(arg) or not 0 <= int(arg) <= 7:
            return NG  # a pan/tilt direction, or a speed out of range
        axis, direction = moves[word]
        self._start(axis, direction, int(arg))
        return OK

    # ── Presets ──

    def _preset(self, param: str, value: str):
        handler = {
            "CallMode": self._call_mode, "PresetSet": self._preset_save,
            "PresetCall": self._recall, "PresetClear": self._preset_clear,
        }.get(param)
        if handler is None:
            return NG  # HomePos included: a box camera has no home position
        if param != "CallMode" and not _range(0, 255)(value):
            return NG
        return BUSY if self._standby() else handler(value)

    def _call_mode(self, value: str):
        return self._apply("CallMode", value) if WRITABLE[("presetposition", "CallMode")](value) else NG

    def _preset_save(self, value: str):
        self._presets[int(value)] = (self._axis("zoom"), self._axis("focus"))
        return OK

    def _preset_clear(self, value: str):
        self._presets.pop(int(value), None)
        return OK

    def _recall(self, value: str):
        n = int(value)
        # A preset never stored (or deleted) recalls fully wide (bench).
        zoom, focus = self._presets.get(n, (0, int(self.SIMULATOR_INFO["initial_state"]["Focus"])))
        self._stop("zoom")
        self._stop("focus")
        self._answer_delay = _PRESET_OVERHEAD_S + _zoom_seconds(self._axis("zoom"), zoom)
        self.set_state("Zoom", zoom)
        self.set_state("Focus", focus)
        self.set_state("last_preset", str(n))
        return OK

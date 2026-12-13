"""
OpenAVC Marshall Zoom Box Camera Driver (Marshall CGI).

Controls Marshall's IP zoom box cameras (no pan or tilt) through the HTTP CGI
the camera serves on port 80 (or HTTPS on 81): zoom and focus with the live
positions read back, presets, power and standby, tally, exposure, white
balance and picture settings, focus behaviour, which of the camera's three
streams are on, SRT and RTMP streaming, and the camera's identity. The
camera's H.264 RTSP stream is offered to a panel as a preview.

Protocol
--------
Marshall's "CGI Command V3" workbook, the same document as the
``marshall_ptz`` driver's: its CGI table has a column for the box cameras'
on-screen menu, and marks the pan/tilt commands as unsupported on the
CV355-30X and CV420-30X. Two request shapes, both GET with HTTP Digest
sign-in (realm "Secure", factory account ``admin`` / ``9999``):

* ``/command/inquiry.cgi?inqjs=<group>`` answers one ``var Name="value"`` line
  per parameter in that group (system, camera, imaging, ptzf, tally,
  presetposition, network, srt, rtmp, user).
* ``/command/<group>.cgi?<Name>=<value>`` sets one parameter. The workbook
  gives 200 for success, 400 for an invalid parameter or value and 500 for a
  server error.

Push vs poll
------------
Poll only: the workbook documents no event, subscription or callback
mechanism. Power, zoom and focus positions and tally are read every
``poll_interval`` (default 5 s); the picture, focus, stream, network and
streaming groups every 30 s, and straight after any change this driver makes
to them. After Power On or Standby the power state is read every 2 s until
the camera reports the new state, and after Zoom To Position the zoom
position is read every half second until it stops moving.

Why Python
----------
One inquiry answers a whole group: ``inqjs=camera`` is about 45 values in one
body, and a YAML HTTP driver reads one value per reply. The camera also
acknowledges values it does not apply (hue in the default image mode, gain
outside manual exposure), so every change is read back and a change the
camera did not take is reported as refused, and some writes take 5 to 17
seconds to be answered, so they are given their own timeout.

Why not marshall_ptz
--------------------
Same CGI, different camera. A box camera refuses every pan/tilt command and
Home, lacks the pan/tilt limits, flips, preset speed, PTZ assist and IR
settings the PTZ driver offers, needs its image mode set to custom for
brightness, gamma, hue and saturation, has a third stream, and answers
writes and standby differently (below). One driver would show a box camera's
integrator a dozen pan/tilt controls that can never work. Each driver reads
the camera group when it connects and refuses the other kind of camera with
a sentence naming the right driver: nothing a Marshall camera answers before
sign-in tells the two apart, so a network scan offers both.

Hardware notes (three CV355-27X-IP, firmware VCCA201, 2026-12-13)
----------------------------------------------------------------
* A write is answered 200 with an empty body (the PTZ answers
  ``{"STATUS":"OK"}``). A pan/tilt move, its stop and ``HomePos`` answer 400,
  as do ``ZoomTracking`` (the workbook marks it unsupported) and
  ``IRReceive``. A camera.cgi parameter the camera does not have (``PanFlip``,
  ``PTZAssist``, ``PresetSpeed``, ``InitPosition``) answers 502 from the web
  server.
* ``AbsolutePTZF`` has four fields, pan and tilt always zero, zoom and focus
  in hex, as the workbook shows.
* ``AbsoluteZoom`` is answered within half a second of arriving (a full
  optical zoom takes 4.5 s) and can still be settling when answered (read
  0x00b3 straight after a zoom to 0). Past the Digital Zoom Limit it stops at
  the limit and answers 200 (5000 with the limit at x1 ends at 4000).
* Zoom speed 0 to 7 covers about 900 to 6,600 counts a second from wide.
* Focus Near, Far, Stop and One Push answer 500 in auto focus.
* In standby the camera keeps answering every inquiry and reports
  ``Power="standby"``; zoom, focus moves, presets and Motionless Preset answer
  500, while other settings are answered 200. The RTSP stream closes within
  2 s of Standby and opens again as the camera reports on. Standby took 16 s,
  waking 19 s; vMix picked the stream back up by itself.
* In the default image mode brightness and gamma answer 500 and hue and
  saturation are acknowledged and ignored; all four apply in custom. Gain,
  shutter, iris and the red/blue gains are acknowledged and ignored outside
  their exposure and white balance modes, as on the PTZ.
* Smart AF is answered after about 16 s, Audio In 8 to 17 s, a stream
  turned on or off about 5 s, stream 2's bitrate up to 21 s, an SRT or RTMP
  setting about 3 s. Audio Input and Audio Volume are refused (400) while
  audio is off and were refused (500) straight after it came on, so they are
  reported and not offered as settings.
* A value carrying ``:`` or ``/`` (an RTMP server address) is refused with
  them percent-encoded and taken with them as typed.
* Stream 1 is H.265 on RTSP 8554, stream 2 H.264 on 8557, stream 3 H.264 on
  8556 (the camera's ``RTSPPort1``-``3``), each at ``/h264`` or the H.265
  equivalent; only the H.264 streams are offered as the preview.

Source:
    Marshall CGI Command V3 (Marshall Electronics):
    https://marshall-usa.com/cameras/software/Marshall_CGI_Command-V3.zip
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any, NamedTuple
from urllib.parse import quote

import httpx

from openavc.drivers.base import BaseDriver, ConnectionFaultError
from openavc.utils.logger import get_logger

try:
    from openavc.drivers.base import CommandRefusedError
except ImportError:  # OpenAVC before 0.37.1
    CommandRefusedError = RuntimeError

log = get_logger(__name__)

# Read every poll / every SLOW_INTERVAL_S.
FAST_GROUPS = ("system", "ptzf", "tally")
SLOW_GROUPS = ("camera", "imaging", "presetposition", "network", "srt", "rtmp", "user")
SLOW_INTERVAL_S = 30.0

# After Power On / Standby, read the power state this often for this long.
# Measured on a CV355-27X-IP: 16 s into standby, 19 s back to on.
POWER_WATCH_STEP_S = 2.0
POWER_WATCH_S = 40.0

# After Zoom To Position, read the zoom this often until two reads agree.
ZOOM_WATCH_STEP_S = 0.5
ZOOM_WATCH_S = 8.0

# A setting the camera applies a moment after answering is read back after
# this pause.
READ_BACK_DELAY_S = 0.4
READ_BACK_RETRY_S = 1.5

# Writes the camera answers slowly (measured): Smart AF about 16 s, audio
# turned on 8 s and off 16 s, a stream turned on or off about 4.5 s, a zoom to
# position up to 4.6 s.
SLOW_WRITE_TIMEOUT_S = 30.0

# The camera's own RTSP ports, used when the network group does not give them.
_RTSP_PORTS = {"1": "8554", "2": "8557", "3": "8556"}

STANDBY_SENTENCE = "The camera is in standby. Turn it on first."

_CAMERA_NAME = re.compile(r"[A-Za-z0-9-]{1,16}")

_VAR_LINE = re.compile(r'^\s*var\s+([A-Za-z0-9_]+)\s*=\s*"(.*)"\s*;?\s*$')

# (inquiry group, camera parameter) -> (state key, how the value is read).
#   str: as reported   strip: trimmed   int: a decimal integer
#   onoff: "on" -> True   freeze: CallMode "freeze" -> True
#   stream: anything but "off" -> True (a stream's codec word)
_READS: dict[tuple[str, str], tuple[str, str]] = {
    ("system", "Power"): ("power", "str"),
    ("system", "ModelName"): ("model", "str"),
    ("system", "SoftVersion"): ("firmware_release", "strip"),
    ("system", "FWVersion"): ("firmware_version", "str"),
    ("system", "Serial"): ("serial_number", "str"),
    ("system", "Uptime"): ("uptime", "str"),
    ("tally", "TallyControl"): ("tally", "onoff"),
    ("tally", "TallyLevel"): ("tally_level", "str"),
    ("tally", "TallyCMMDMode"): ("tally_mode", "str"),
    ("camera", "FocusMode"): ("focus_mode", "str"),
    ("camera", "AFSensitivity"): ("af_sensitivity", "str"),
    ("camera", "AFFrame"): ("af_frame", "str"),
    ("camera", "PresetAF"): ("preset_af", "onoff"),
    ("camera", "SmartAF"): ("smart_af", "onoff"),
    ("camera", "DZoomLimit"): ("d_zoom_limit", "str"),
    ("camera", "Mirror"): ("mirror", "str"),
    ("camera", "PictureEffect"): ("picture_effect", "str"),
    ("camera", "AudioIn"): ("audio_in", "onoff"),
    ("camera", "MicLineSelect"): ("audio_input", "str"),
    ("camera", "AudioInVolume"): ("audio_volume", "int"),
    ("camera", "Resolution"): ("video_format", "str"),
    ("camera", "OutputSource"): ("output_source", "str"),
    ("camera", "ImageCodec1"): ("stream1_enabled", "stream"),
    ("camera", "ImageSize1"): ("stream1_resolution", "str"),
    ("camera", "FrameRate1"): ("stream1_frame_rate", "str"),
    ("camera", "BitRate1"): ("stream1_bitrate", "int"),
    ("camera", "ImageCodec2"): ("stream2_enabled", "stream"),
    ("camera", "ImageSize2"): ("stream2_resolution", "str"),
    ("camera", "FrameRate2"): ("stream2_frame_rate", "str"),
    ("camera", "BitRate2"): ("stream2_bitrate", "int"),
    ("camera", "ImageCodec3"): ("stream3_enabled", "stream"),
    ("camera", "ImageSize3"): ("stream3_resolution", "str"),
    ("camera", "FrameRate3"): ("stream3_frame_rate", "str"),
    ("camera", "BitRate3"): ("stream3_bitrate", "int"),
    ("imaging", "ExposureMode"): ("exposure_mode", "str"),
    ("imaging", "ExposureCompensation"): ("exposure_compensation", "int"),
    ("imaging", "ExposureExposureTime"): ("shutter", "int"),
    ("imaging", "ExposureIris"): ("iris", "int"),
    ("imaging", "ExposureGain"): ("gain", "int"),
    ("imaging", "ExposureMaxGain"): ("max_gain", "int"),
    ("imaging", "VisibilityEnhancerLevel"): ("wdr", "int"),
    ("imaging", "WhiteBalanceMode"): ("wb_mode", "str"),
    ("imaging", "WhiteBalanceCrGain"): ("wb_red_gain", "int"),
    ("imaging", "WhiteBalanceCbGain"): ("wb_blue_gain", "int"),
    ("imaging", "DetailLevel"): ("sharpness", "int"),
    ("imaging", "NoiseReduction2DLevel"): ("nr_2d", "int"),
    ("imaging", "NoiseReduction3DLevel"): ("nr_3d", "int"),
    ("imaging", "ImageMode"): ("image_mode", "str"),
    ("imaging", "DigitalBrightLevel"): ("brightness", "int"),
    ("imaging", "ColorHue"): ("hue", "int"),
    ("imaging", "ColorSaturation"): ("saturation", "int"),
    ("imaging", "GammaLevel"): ("gamma", "int"),
    ("presetposition", "CallMode"): ("motionless_preset", "freeze"),
    ("network", "CameraName"): ("camera_name", "str"),
    ("network", "MacAddress"): ("mac_address", "str"),
    ("srt", "SRTEnable"): ("srt_enabled", "onoff"),
    ("srt", "SRTConnectMode"): ("srt_mode", "str"),
    ("srt", "SRTUrl"): ("srt_url", "str"),
    ("srt", "SRTPort"): ("srt_port", "int"),
    ("srt", "SRTLatency"): ("srt_latency", "int"),
    ("srt", "SRTEncryption"): ("srt_encryption", "str"),
    ("rtmp", "RtmpEnable"): ("rtmp_enabled", "onoff"),
    ("rtmp", "RtmpServerUrl1"): ("rtmp_url", "str"),
    ("rtmp", "RtmpStatus"): ("rtmp_status", "str"),
    ("user", "AuthenRTSP"): ("rtsp_auth", "onoff"),
}



class _Field(NamedTuple):
    """One camera parameter: the CGI it is set through, its name, and how a
    value is written (str, int, onoff, freeze, or a stream's codec word,
    h264 / h265: True -> that word, False -> "off")."""

    cgi: str
    param: str
    kind: str = "str"


_MOVE = _Field("ptzf", "Move")
_SYSTEM = _Field("main", "System")

# Device setting -> the parameter it writes.
_SETTINGS: dict[str, _Field] = {
    "exposure_mode": _Field("imaging", "ExposureMode", "str"),
    "exposure_compensation": _Field("imaging", "ExposureCompensation", "int"),
    "shutter": _Field("imaging", "ExposureExposureTime", "int"),
    "iris": _Field("imaging", "ExposureIris", "int"),
    "gain": _Field("imaging", "ExposureGain", "int"),
    "max_gain": _Field("imaging", "ExposureMaxGain", "int"),
    "wdr": _Field("imaging", "VisibilityEnhancerLevel", "int"),
    "wb_mode": _Field("imaging", "WhiteBalanceMode", "str"),
    "wb_red_gain": _Field("imaging", "WhiteBalanceCrGain", "int"),
    "wb_blue_gain": _Field("imaging", "WhiteBalanceCbGain", "int"),
    "sharpness": _Field("imaging", "DetailLevel", "int"),
    "nr_2d": _Field("imaging", "NoiseReduction2DLevel", "int"),
    "nr_3d": _Field("imaging", "NoiseReduction3DLevel", "int"),
    "image_mode": _Field("imaging", "ImageMode", "str"),
    "brightness": _Field("imaging", "DigitalBrightLevel", "int"),
    "hue": _Field("imaging", "ColorHue", "int"),
    "saturation": _Field("imaging", "ColorSaturation", "int"),
    "gamma": _Field("imaging", "GammaLevel", "int"),
    "focus_mode": _Field("camera", "FocusMode", "str"),
    "af_sensitivity": _Field("camera", "AFSensitivity", "str"),
    "af_frame": _Field("camera", "AFFrame", "str"),
    "preset_af": _Field("camera", "PresetAF", "onoff"),
    "smart_af": _Field("camera", "SmartAF", "onoff"),
    "d_zoom_limit": _Field("camera", "DZoomLimit", "str"),
    "mirror": _Field("camera", "Mirror", "str"),
    "picture_effect": _Field("camera", "PictureEffect", "str"),
    "audio_in": _Field("camera", "AudioIn", "onoff"),
    "stream1_enabled": _Field("camera", "ImageCodec1", "h265"),
    "stream2_enabled": _Field("camera", "ImageCodec2", "h264"),
    "stream3_enabled": _Field("camera", "ImageCodec3", "h264"),
    "stream2_bitrate": _Field("camera", "BitRate2", "int"),
    "motionless_preset": _Field("presetposition", "CallMode", "freeze"),
    "tally_level": _Field("tally", "TallyLevel", "str"),
    "tally_mode": _Field("tally", "TallyCMMDMode", "str"),
    "camera_name": _Field("network", "CameraName", "str"),
    "srt_mode": _Field("srt", "SRTConnectMode", "str"),
    "srt_url": _Field("srt", "SRTUrl", "str"),
    "srt_port": _Field("srt", "SRTPort", "int"),
    "srt_latency": _Field("srt", "SRTLatency", "int"),
    "rtmp_url": _Field("rtmp", "RtmpServerUrl1", "str"),
}

# Settings answered slowly: given SLOW_WRITE_TIMEOUT_S.
_SLOW_SETTINGS = {"smart_af", "audio_in", "stream1_enabled", "stream2_enabled", "stream3_enabled", "stream2_bitrate"}

# Settings the camera refuses or ignores outside a mode (measured on a
# CV355-27X-IP): setting -> (state key holding the mode, the modes it applies
# in, the sentence a refusal gives). Checked against a fresh read of that group.
_REQUIRES: dict[str, tuple[str, tuple[Any, ...], str]] = {
    "shutter": ("exposure_mode", ("shutter", "manual"), "Shutter applies only in shutter-priority or manual exposure."),
    "iris": ("exposure_mode", ("iris", "manual"), "Iris applies only in iris-priority or manual exposure."),
    "gain": ("exposure_mode", ("manual",), "Gain applies only in manual exposure."),
    "wb_red_gain": ("wb_mode", ("manual",), "Red gain applies only in manual white balance."),
    "wb_blue_gain": ("wb_mode", ("manual",), "Blue gain applies only in manual white balance."),
    "brightness": ("image_mode", ("custom",), "Brightness applies only with Image Mode set to custom."),
    "gamma": ("image_mode", ("custom",), "Gamma applies only with Image Mode set to custom."),
    "hue": ("image_mode", ("custom",), "Hue applies only with Image Mode set to custom."),
    "saturation": ("image_mode", ("custom",), "Saturation applies only with Image Mode set to custom."),
    "motionless_preset": ("power", ("on",), STANDBY_SENTENCE),
}

# In shutter- or iris-priority exposure the camera keeps the value a write to
# ExposureExposureTime / ExposureIris lands in under a second, read-only name.
# Exposure mode -> (parameter written, parameter that reports it).
_PRIORITY_FIELDS = {
    "shutter": ("ExposureExposureTime", "ExposureExposureTimePri"),
    "iris": ("ExposureIris", "ExposureIrisPri"),
}

# Commands the camera refuses with HTTP 500 in standby (measured).
_AWAKE_ONLY = {
    "zoom_in", "zoom_out", "zoom_direct", "focus_near", "focus_far", "focus_one_push",
    "preset_recall", "preset_save", "preset_clear",
}
# Commands that have nothing to stop in standby or auto focus, where the
# camera answers 500: a button's release sends one after its press, so these
# are let go quietly rather than refused.
_STOPS = {"zoom_stop", "focus_stop"}
# Commands the camera answers 500 to in auto focus.
_MANUAL_FOCUS_ONLY = {"focus_near": "Focus Near", "focus_far": "Focus Far", "focus_one_push": "One Push Auto Focus"}

# Settings only a pan/tilt camera reports (see reports_pan_tilt).
_PAN_TILT_PARAMS = ("PanTiltLimit", "PanFlip", "PresetSpeed")


class CameraRefused(Exception):
    """The camera answered, and said no (400, 403, 500, 502...)."""

    def __init__(self, message: str, *, http_status: int = 0) -> None:
        super().__init__(message)
        self.http_status = http_status


def reports_pan_tilt(system: dict[str, str], camera: dict[str, str]) -> bool:
    """A Marshall camera with pan and tilt: it reports IR receive (Marshall's
    CGI table leaves it out on the zoom box cameras alone, CV420e included) or
    one of the pan/tilt settings (left out on the CV420e as well)."""
    return "IRReceive" in system or any(name in camera for name in _PAN_TILT_PARAMS)


def parse_inquiry(text: str) -> dict[str, str]:
    """``var Name="value"`` lines -> {Name: value}. Other lines are ignored."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        m = _VAR_LINE.match(line)
        if m:
            values[m.group(1)] = m.group(2)
    return values


def parse_ptzf(text: str) -> dict[str, int]:
    """``AbsolutePTZF`` (``0000,0000,<zoom>,<focus>``) -> zoom and focus
    positions. The first two fields are pan and tilt, always zero here."""
    fields = [f.strip() for f in text.split(",")]
    out: dict[str, int] = {}
    for key, field in zip(("zoom_position", "focus_position"), fields[2:4]):
        try:
            out[key] = int(field, 16)
        except ValueError:
            continue
    return out


def _table_reads(group: str, values: dict[str, str]) -> dict[str, Any]:
    """The state values one inquiry group gives through ``_READS``."""
    updates: dict[str, Any] = {}
    for name, raw in values.items():
        target = _READS.get((group, name))
        value = None if target is None else _read_value(raw, target[1])
        if value is not None:
            updates[target[0]] = value
    return updates


def _read_value(raw: str, kind: str) -> Any:
    if kind == "onoff":
        return raw.strip().lower() == "on"
    if kind == "freeze":
        return raw.strip().lower() == "freeze"
    if kind == "stream":
        return raw.strip().lower() not in ("", "off")
    if kind == "strip":
        return raw.strip()
    if kind == "int":
        try:
            return int(raw.strip())
        except ValueError:
            return None
    return raw


def _write_value(value: Any, kind: str) -> str:
    if kind == "onoff":
        return "on" if _as_bool(value) else "off"
    if kind == "freeze":
        return "freeze" if _as_bool(value) else "normal"
    if kind in ("h264", "h265"):
        return kind if _as_bool(value) else "off"
    if kind == "int":
        return str(int(value))
    return str(value)


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "on", "yes")


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class MarshallZoomBoxDriver(BaseDriver):
    """Marshall IP zoom box cameras over the Marshall CGI (HTTP Digest)."""

    DRIVER_INFO = {
        "id": "marshall_zoom_box",
        "name": "Marshall Zoom Box Camera",
        "manufacturer": "Marshall",
        "category": "camera",
        "version": "1.0.1",
        # confirm on preset_clear / factory_reset needs 0.36.0.
        "min_platform_version": "0.36.0",
        "author": "OpenAVC",
        "description": (
            "Controls Marshall IP zoom box cameras (no pan or tilt) over the "
            "camera's HTTP CGI: zoom and focus with live position read-back, "
            "presets, power and standby, tally, exposure, white balance and "
            "picture settings, the camera's three streams, SRT and RTMP, and "
            "its RTSP stream as a panel preview."
        ),
        "source_url": "https://marshall-usa.com/cameras/software/Marshall_CGI_Command-V3.zip",
        "tags": ["camera", "box-camera", "zoom", "marshall", "cgi", "rtsp", "srt", "tally"],
        "verified": True,
        "simulated": True,
        "protocols": ["marshall_cgi"],
        "ports": [80],
        "transport": "http",
        "discovery": {
            # The same answer as marshall_ptz's probe: every Marshall IP camera
            # answers the HTTPS port with the Digest challenge (realm
            # "Secure") under a certificate naming Lumens, the maker of the
            # camera platform, and nothing it answers before sign-in names
            # its model (the web pages, the RTSP server and the ONVIF device
            # service are the same on a box and a PTZ, or ask for a sign-in).
            # So a scan offers both drivers for a Marshall camera, and each
            # driver refuses the other kind once connected, naming the right
            # one. Seen on three CV355-27X-IP, firmware VCCA201.
            "tcp_probe": {
                "port": 81,
                "tls": True,
                "send_ascii": "GET / HTTP/1.1\r\nHost: camera\r\nConnection: close\r\n\r\n",
                "expect": "realm=\"Secure\"",
                "cert_subject": "Lumens",
                "timeout_ms": 3000,
            },
            # Marshall Electronics' MA-L block (IEEE registry).
            "oui": ["00:23:a8"],
            "manufacturer_alias": ["marshall", "marshall electronics"],
        },
        "compatible_models": [
            {
                "manufacturer": "Marshall",
                "models": ["CV355-27X-IP"],
                "confidence": "full",
                "notes": (
                    "Verified on a CV355-27X-IP (firmware VCCA201): every command and "
                    "setting read back from the camera; standby, wake and reboot timed."
                ),
            },
            {
                "manufacturer": "Marshall",
                "models": ["CV355-27X-ND3", "CV420-27X"],
                "confidence": "untested",
                "notes": (
                    "Marshall lists the same HTTP CGI for these cameras, and the "
                    "CV355-27X-IP's web page software names the CV355-27X-ND3 beside "
                    "it. Not yet tested on this hardware."
                ),
            },
            {
                "manufacturer": "Marshall",
                "models": [
                    "CV355-30X-IP", "CV355-30X-NDI", "CV420-30X", "CV420-30X-IP", "CV420-30X-NDI",
                ],
                "confidence": "untested",
                "notes": (
                    "Discontinued zoom box cameras named in Marshall's CGI command "
                    "document. Not yet tested on this hardware."
                ),
            },
        ],
        "help": {
            "overview": (
                "Controls a Marshall IP zoom box camera over its web API: zoom and "
                "focus, presets, power and standby, and tally. Exposure, white "
                "balance, picture, focus, stream and streaming settings appear on "
                "the device page and are read back from the camera, as are the live "
                "zoom and focus positions. The camera's H.264 stream is offered to "
                "the Video Panel as a preview. For Marshall's pan/tilt cameras use "
                "the Marshall PTZ Camera driver."
            ),
            "setup": (
                "1. Connect the camera to the network and find its address. With "
                "DHCP on, a Discovery scan finds it (a Marshall camera is offered "
                "both Marshall drivers: pick Marshall Zoom Box Camera); with DHCP "
                "off, Marshall's manual gives 192.168.100.100 as the factory address.\n"
                "2. Enter the camera's IP address here, with the web user name and "
                "password (the camera's factory account is admin, password 9999; "
                "change it on the camera's web page under System > User).\n"
                "3. Leave the port at 80. To use HTTPS instead, turn on Use HTTPS "
                "and set the port to 81.\n"
                "4. To show the camera on a panel, leave RTSP authentication off on "
                "the camera's Stream page and keep stream 2 or 3 on."
            ),
        },
        "default_config": {
            "host": "",
            "port": 80,
            "ssl": False,
            "verify_ssl": False,
            "username": "admin",
            "password": "",
            "zoom_speed": 4,
            "focus_speed": 3,
            "poll_interval": 5,
        },
        "config_schema": {
            "host": {"type": "string", "required": True, "label": "IP Address"},
            "port": {"type": "integer", "default": 80, "min": 1, "max": 65535, "label": "Port"},
            "ssl": {
                "type": "boolean",
                "default": False,
                "label": "Use HTTPS",
                "description": "The camera serves HTTPS on port 81 with a self-signed certificate.",
            },
            "verify_ssl": {
                "type": "boolean",
                "default": False,
                "label": "Verify SSL Certificate",
                "description": "Leave off unless the camera has a certificate this computer trusts.",
            },
            "username": {
                "type": "string",
                "default": "admin",
                "required": True,
                "label": "Username",
            },
            "password": {
                "type": "string",
                "default": "",
                "required": True,
                "label": "Password",
                "secret": True,
                "description": "The camera's web password.",
            },
            "zoom_speed": {
                "type": "integer",
                "default": 4,
                "min": 0,
                "max": 7,
                "label": "Zoom Speed",
                "description": "Speed for zoom moves that do not give their own (0 slowest, 7 fastest).",
            },
            "focus_speed": {
                "type": "integer",
                "default": 3,
                "min": 0,
                "max": 7,
                "label": "Focus Speed",
                "description": "Speed for manual focus moves that do not give their own (0 slowest, 7 fastest).",
            },
            "poll_interval": {
                "type": "integer",
                "default": 5,
                "min": 0,
                "label": "Poll Interval (sec)",
                "description": (
                    "How often power, zoom and focus positions and tally are read. "
                    "Picture, focus, stream and streaming settings are read every 30 "
                    "seconds. 0 stops polling."
                ),
            },
        },
        "state_variables": {
            "power": {
                "type": "enum",
                "values": ["on", "standby"],
                "label": "Power",
                "help": "on, or standby. The camera takes about 20 seconds to wake and about 16 to enter standby.",
                "control": True,
                "cloud_priority": "high",
            },
            "model": {"type": "string", "label": "Model"},
            "firmware_release": {"type": "string", "label": "Firmware Release"},
            "firmware_version": {"type": "string", "label": "Firmware Modules"},
            "serial_number": {"type": "string", "label": "Serial Number"},
            "uptime": {"type": "string", "label": "Uptime", "cloud_priority": "low"},
            "mac_address": {"type": "string", "label": "MAC Address"},
            "camera_name": {"type": "string", "label": "Camera Name"},
            "zoom_position": {
                "type": "integer",
                "label": "Zoom Position",
                "help": "0 is fully wide, 16384 is full optical zoom; higher values are digital zoom.",
                "min": 0,
                "max": 31424,
                "control": True,
                "cloud_priority": "low",
            },
            "focus_position": {"type": "integer", "label": "Focus Position", "cloud_priority": "low"},
            "tally": {"type": "boolean", "label": "Tally Lamp", "control": True, "cloud_priority": "high"},
            "tally_level": {"type": "enum", "values": ["off", "low", "high"], "label": "Tally Brightness"},
            "tally_mode": {
                "type": "enum",
                "values": ["link", "normal"],
                "label": "Tally Mode",
                "help": "link: the lamp and its brightness switch together. normal: set separately.",
            },
            "focus_mode": {"type": "enum", "values": ["auto", "manual"], "label": "Focus Mode", "control": True},
            "af_sensitivity": {"type": "enum", "values": ["low", "middle", "high"], "label": "AF Sensitivity"},
            "af_frame": {"type": "enum", "values": ["center", "full", "auto"], "label": "AF Frame"},
            "preset_af": {"type": "boolean", "label": "Auto Focus After Preset"},
            "smart_af": {"type": "boolean", "label": "Smart AF"},
            "d_zoom_limit": {
                "type": "enum",
                "values": ["x1", "x2", "x3", "x4", "x5", "x6", "x7", "x8", "x9", "x10", "x11", "x12"],
                "label": "Digital Zoom Limit",
            },
            "motionless_preset": {"type": "boolean", "label": "Motionless Preset"},
            "mirror": {"type": "enum", "values": ["off", "mirror", "flip", "mirror+flip"], "label": "Mirror / Flip"},
            "picture_effect": {"type": "enum", "values": ["off", "neg", "bw"], "label": "Picture Effect"},
            "image_mode": {"type": "enum", "values": ["default", "custom"], "label": "Image Mode"},
            "exposure_mode": {
                "type": "enum",
                "values": ["auto", "shutter", "iris", "manual"],
                "label": "Exposure Mode",
                "control": True,
            },
            "exposure_compensation": {"type": "integer", "label": "Exposure Compensation", "min": 0, "max": 10, "step": 1},
            "shutter": {"type": "integer", "label": "Shutter", "min": 0, "max": 21, "step": 1},
            "iris": {"type": "integer", "label": "Iris", "min": 0, "max": 15, "step": 1},
            "gain": {"type": "integer", "label": "Gain", "min": 1, "max": 16, "step": 1},
            "max_gain": {"type": "integer", "label": "Gain Limit", "min": 4, "max": 16, "step": 1},
            "wdr": {"type": "integer", "label": "WDR", "min": 0, "max": 3, "step": 1},
            "wb_mode": {
                "type": "enum",
                "values": ["auto", "atw", "indoor", "outdoor", "onepushwb", "sodiumlamp", "manual"],
                "label": "White Balance Mode",
                "control": True,
            },
            "wb_red_gain": {"type": "integer", "label": "WB Red Gain", "min": 0, "max": 128, "step": 1},
            "wb_blue_gain": {"type": "integer", "label": "WB Blue Gain", "min": 0, "max": 128, "step": 1},
            "sharpness": {"type": "integer", "label": "Sharpness", "min": 0, "max": 14, "step": 1},
            "nr_2d": {"type": "integer", "label": "2D Noise Reduction", "min": 0, "max": 3, "step": 1},
            "nr_3d": {"type": "integer", "label": "3D Noise Reduction", "min": 0, "max": 3, "step": 1},
            "brightness": {"type": "integer", "label": "Brightness", "min": 0, "max": 15, "step": 1},
            "hue": {"type": "integer", "label": "Hue", "min": 0, "max": 15, "step": 1},
            "saturation": {"type": "integer", "label": "Saturation", "min": 0, "max": 15, "step": 1},
            "gamma": {"type": "integer", "label": "Gamma", "min": 0, "max": 3, "step": 1},
            "audio_in": {"type": "boolean", "label": "Audio In"},
            "audio_input": {"type": "enum", "values": ["mic", "line"], "label": "Audio Input"},
            "audio_volume": {"type": "integer", "label": "Audio Volume", "min": 0, "max": 10, "step": 1},
            "video_format": {"type": "string", "label": "Video Format"},
            "output_source": {"type": "string", "label": "Output"},
            "stream1_enabled": {"type": "boolean", "label": "Stream 1 (H.265) On"},
            "stream1_resolution": {"type": "string", "label": "Stream 1 Resolution"},
            "stream1_frame_rate": {"type": "string", "label": "Stream 1 Frame Rate"},
            "stream1_bitrate": {"type": "integer", "label": "Stream 1 Bitrate", "unit": "kbps"},
            "stream2_enabled": {"type": "boolean", "label": "Stream 2 (H.264) On"},
            "stream2_resolution": {"type": "string", "label": "Stream 2 Resolution"},
            "stream2_frame_rate": {"type": "string", "label": "Stream 2 Frame Rate"},
            "stream2_bitrate": {"type": "integer", "label": "Stream 2 Bitrate", "unit": "kbps"},
            "stream3_enabled": {"type": "boolean", "label": "Stream 3 (H.264) On"},
            "stream3_resolution": {"type": "string", "label": "Stream 3 Resolution"},
            "stream3_frame_rate": {"type": "string", "label": "Stream 3 Frame Rate"},
            "stream3_bitrate": {"type": "integer", "label": "Stream 3 Bitrate", "unit": "kbps"},
            "rtsp_auth": {"type": "boolean", "label": "RTSP Authentication"},
            "srt_enabled": {"type": "boolean", "label": "SRT Streaming", "control": True},
            "srt_mode": {"type": "enum", "values": ["caller", "listener"], "label": "SRT Mode"},
            "srt_url": {"type": "string", "label": "SRT Destination"},
            "srt_port": {"type": "integer", "label": "SRT Port", "min": 1024, "max": 65534},
            "srt_latency": {"type": "integer", "label": "SRT Latency", "min": 20, "max": 8000, "unit": "ms"},
            "srt_encryption": {"type": "string", "label": "SRT Encryption"},
            "rtmp_enabled": {"type": "boolean", "label": "RTMP Streaming", "control": True},
            "rtmp_url": {"type": "string", "label": "RTMP Server"},
            "rtmp_status": {"type": "string", "label": "RTMP Status"},
            "preview_url": {"type": "string", "label": "Preview URL"},
            "preview_format": {"type": "string", "label": "Preview Format"},
            "preview_status": {"type": "string", "label": "Preview Status"},
            "preview_status_detail": {"type": "string", "label": "Preview Status Detail"},
        },
        "commands": {
            "power_on": {
                "label": "Power On",
                "help": "Wakes the camera from standby. It takes about 20 seconds.",
                "params": {},
                "sets": {"power": "on"},
            },
            "power_off": {
                "label": "Standby",
                "help": "Puts the camera into standby: its video stops, and its web page stays reachable.",
                "params": {},
                "sets": {"power": "standby"},
            },
            "reboot": {
                "label": "Reboot",
                "help": "Restarts the camera. It answers again about 45 seconds after the command.",
                "params": {},
                "restarts_device_for": 60,
            },
            "zoom_in": {
                "label": "Zoom In",
                "help": "Zooms in (tele) until Zoom Stop.",
                "params": {"speed": {"type": "integer", "min": 0, "max": 7, "label": "Speed"}},
            },
            "zoom_out": {
                "label": "Zoom Out",
                "help": "Zooms out (wide) until Zoom Stop.",
                "params": {"speed": {"type": "integer", "min": 0, "max": 7, "label": "Speed"}},
            },
            "zoom_stop": {"label": "Zoom Stop", "help": "Stops zooming.", "params": {}},
            "zoom_direct": {
                "label": "Zoom To Position",
                "help": (
                    "Zooms to a position: 0 is fully wide, 16384 is full optical zoom, and up to 31424 is "
                    "digital zoom. The camera stops at its Digital Zoom Limit (x1 turns digital zoom off)."
                ),
                "params": {
                    "position": {
                        "type": "integer",
                        "required": True,
                        "min": 0,
                        "max": 31424,
                        "label": "Zoom Position",
                    },
                },
            },
            "focus_auto": {
                "label": "Auto Focus",
                "help": "Turns auto focus on.",
                "params": {},
                "sets": {"focus_mode": "auto"},
            },
            "focus_manual": {
                "label": "Manual Focus",
                "help": "Turns auto focus off so focus holds where it is.",
                "params": {},
                "sets": {"focus_mode": "manual"},
            },
            "focus_near": {
                "label": "Focus Near",
                "help": "Moves focus nearer until Focus Stop (manual focus only).",
                "params": {"speed": {"type": "integer", "min": 0, "max": 7, "label": "Speed"}},
            },
            "focus_far": {
                "label": "Focus Far",
                "help": "Moves focus farther until Focus Stop (manual focus only).",
                "params": {"speed": {"type": "integer", "min": 0, "max": 7, "label": "Speed"}},
            },
            "focus_stop": {"label": "Focus Stop", "help": "Stops a manual focus move.", "params": {}},
            "focus_one_push": {
                "label": "One Push Auto Focus",
                "help": "Focuses once on the current picture, then holds (manual focus only).",
                "params": {},
            },
            "preset_recall": {
                "label": "Recall Preset",
                "help": "Moves the zoom and focus to a stored preset.",
                "params": {
                    "preset": {"type": "integer", "required": True, "min": 0, "max": 255, "label": "Preset"},
                },
            },
            "preset_save": {
                "label": "Save Preset",
                "help": "Stores the current zoom and focus as a preset, replacing what was stored there.",
                "params": {
                    "preset": {"type": "integer", "required": True, "min": 0, "max": 255, "label": "Preset"},
                },
            },
            "preset_clear": {
                "label": "Delete Preset",
                "help": "Deletes a stored preset.",
                "confirm": "Deletes the zoom and focus stored in this preset.",
                "params": {
                    "preset": {"type": "integer", "required": True, "min": 0, "max": 255, "label": "Preset"},
                },
            },
            "tally_on": {
                "label": "Tally On",
                "help": "Lights the camera's tally lamp.",
                "params": {},
                "sets": {"tally": True},
            },
            "tally_off": {
                "label": "Tally Off",
                "help": "Turns the camera's tally lamp off.",
                "params": {},
                "sets": {"tally": False},
            },
            "wb_one_push_trigger": {
                "label": "One Push White Balance",
                "help": "Sets white balance once from what the camera sees now (One Push WB mode only).",
                "params": {},
            },
            "srt_start": {
                "label": "Start SRT",
                "help": "Starts the camera's SRT stream with its current SRT settings.",
                "params": {},
                "sets": {"srt_enabled": True},
            },
            "srt_stop": {
                "label": "Stop SRT",
                "help": "Stops the camera's SRT stream.",
                "params": {},
                "sets": {"srt_enabled": False},
            },
            "rtmp_start": {
                "label": "Start RTMP",
                "help": "Starts publishing to the camera's RTMP server.",
                "params": {},
                "sets": {"rtmp_enabled": True},
            },
            "rtmp_stop": {
                "label": "Stop RTMP",
                "help": "Stops publishing to the RTMP server.",
                "params": {},
                "sets": {"rtmp_enabled": False},
            },
            "factory_reset": {
                "label": "Factory Reset",
                "help": (
                    "Returns the camera's settings to factory values. Keep Network keeps its IP address and"
                    " network settings; Everything resets those too."
                ),
                "confirm": (
                    "Returns every camera setting to its factory value. Everything also resets the IP "
                    "address, so the camera may leave this network."
                ),
                "params": {
                    "mode": {
                        "type": "enum",
                        "required": True,
                        "values": ["soft", "hard"],
                        "label": "What To Reset",
                        "help": "soft: everything except network settings. hard: everything.",
                    },
                },
            },
        },
        "device_settings": {
            "exposure_mode": {
                "type": "enum",
                "label": "Exposure Mode",
                "state_key": "exposure_mode",
                "default": "auto",
                "setup": False,
                "values": ["auto", "shutter", "iris", "manual"],
                "help": (
                    "auto: full auto. shutter / iris: that one fixed. manual: shutter, iris and gain fixed."
                ),
            },
            "exposure_compensation": {
                "type": "integer",
                "label": "Exposure Compensation",
                "state_key": "exposure_compensation",
                "default": 5,
                "setup": False,
                "min": 0,
                "max": 10,
                "help": "Exposure bias: 5 is none, 10 is +5 dB, 0 is -5 dB.",
            },
            "shutter": {
                "type": "integer",
                "label": "Shutter",
                "state_key": "shutter",
                "default": 6,
                "setup": False,
                "min": 0,
                "max": 21,
                "help": (
                    "Shutter speed, in shutter-priority and manual exposure only: 0 is 1/10000, 15 is 1/60 "
                    "(1/50), 21 is 1/1."
                ),
            },
            "iris": {
                "type": "integer",
                "label": "Iris",
                "state_key": "iris",
                "default": 11,
                "setup": False,
                "min": 0,
                "max": 15,
                "help": "Iris, in iris-priority and manual exposure only: 15 is closed, 0 is fully open.",
            },
            "gain": {
                "type": "integer",
                "label": "Gain",
                "state_key": "gain",
                "default": 1,
                "setup": False,
                "min": 1,
                "max": 16,
                "help": "Gain, in manual exposure only: 1 is 0 dB, each step adds 3 dB.",
            },
            "max_gain": {
                "type": "integer",
                "label": "Gain Limit",
                "state_key": "max_gain",
                "default": 10,
                "setup": False,
                "min": 4,
                "max": 16,
                "help": "Highest gain auto exposure may use.",
            },
            "wdr": {
                "type": "integer",
                "label": "WDR",
                "state_key": "wdr",
                "default": 0,
                "setup": False,
                "min": 0,
                "max": 3,
                "help": "Wide dynamic range level, 0 (off) to 3.",
            },
            "wb_mode": {
                "type": "enum",
                "label": "White Balance Mode",
                "state_key": "wb_mode",
                "default": "auto",
                "setup": False,
                "values": ["auto", "atw", "indoor", "outdoor", "onepushwb", "sodiumlamp", "manual"],
                "help": "manual uses the red and blue gains below; onepushwb uses One Push White Balance.",
            },
            "wb_red_gain": {
                "type": "integer",
                "label": "WB Red Gain",
                "state_key": "wb_red_gain",
                "default": 64,
                "setup": False,
                "min": 0,
                "max": 128,
                "help": "Red gain, in manual white balance only.",
            },
            "wb_blue_gain": {
                "type": "integer",
                "label": "WB Blue Gain",
                "state_key": "wb_blue_gain",
                "default": 64,
                "setup": False,
                "min": 0,
                "max": 128,
                "help": "Blue gain, in manual white balance only.",
            },
            "sharpness": {
                "type": "integer",
                "label": "Sharpness",
                "state_key": "sharpness",
                "default": 7,
                "setup": False,
                "min": 0,
                "max": 14,
            },
            "nr_2d": {
                "type": "integer",
                "label": "2D Noise Reduction",
                "state_key": "nr_2d",
                "default": 1,
                "setup": False,
                "min": 0,
                "max": 3,
            },
            "nr_3d": {
                "type": "integer",
                "label": "3D Noise Reduction",
                "state_key": "nr_3d",
                "default": 2,
                "setup": False,
                "min": 0,
                "max": 3,
            },
            "image_mode": {
                "type": "enum",
                "label": "Image Mode",
                "state_key": "image_mode",
                "default": "default",
                "setup": False,
                "values": ["default", "custom"],
                "help": "custom lets brightness, gamma, hue and saturation below be set.",
            },
            "brightness": {
                "type": "integer",
                "label": "Brightness",
                "state_key": "brightness",
                "default": 7,
                "setup": False,
                "min": 0,
                "max": 15,
                "help": "With Image Mode set to custom only.",
            },
            "hue": {
                "type": "integer",
                "label": "Hue",
                "state_key": "hue",
                "default": 7,
                "setup": False,
                "min": 0,
                "max": 15,
                "help": "With Image Mode set to custom only.",
            },
            "saturation": {
                "type": "integer",
                "label": "Saturation",
                "state_key": "saturation",
                "default": 7,
                "setup": False,
                "min": 0,
                "max": 15,
                "help": "With Image Mode set to custom only.",
            },
            "gamma": {
                "type": "integer",
                "label": "Gamma",
                "state_key": "gamma",
                "default": 3,
                "setup": False,
                "min": 0,
                "max": 3,
                "help": "With Image Mode set to custom only.",
            },
            "focus_mode": {
                "type": "enum",
                "label": "Focus Mode",
                "state_key": "focus_mode",
                "default": "auto",
                "setup": False,
                "values": ["auto", "manual"],
            },
            "af_sensitivity": {
                "type": "enum",
                "label": "AF Sensitivity",
                "state_key": "af_sensitivity",
                "default": "middle",
                "setup": False,
                "values": ["low", "middle", "high"],
                "help": "How readily auto focus refocuses; high refocuses most easily.",
            },
            "af_frame": {
                "type": "enum",
                "label": "AF Frame",
                "state_key": "af_frame",
                "default": "auto",
                "setup": False,
                "values": ["center", "full", "auto"],
                "help": "The part of the picture auto focus uses.",
            },
            "preset_af": {
                "type": "boolean",
                "label": "Auto Focus After Preset",
                "state_key": "preset_af",
                "default": True,
                "setup": False,
                "help": "Focus once after recalling a preset.",
            },
            "smart_af": {
                "type": "boolean",
                "label": "Smart AF",
                "state_key": "smart_af",
                "default": False,
                "setup": False,
                "help": "Auto focus favours faces. The camera takes about 16 seconds to answer a change.",
            },
            "d_zoom_limit": {
                "type": "enum",
                "label": "Digital Zoom Limit",
                "state_key": "d_zoom_limit",
                "default": "x1",
                "setup": False,
                "values": ["x1", "x2", "x3", "x4", "x5", "x6", "x7", "x8", "x9", "x10", "x11", "x12"],
                "help": "x1 turns digital zoom off.",
            },
            "motionless_preset": {
                "type": "boolean",
                "label": "Motionless Preset",
                "state_key": "motionless_preset",
                "default": False,
                "setup": False,
                "help": "Freeze the picture while the camera moves to a preset.",
            },
            "mirror": {
                "type": "enum",
                "label": "Mirror / Flip",
                "state_key": "mirror",
                "default": "off",
                "setup": False,
                "values": ["off", "mirror", "flip", "mirror+flip"],
                "help": "Use flip for a camera mounted upside down.",
            },
            "picture_effect": {
                "type": "enum",
                "label": "Picture Effect",
                "state_key": "picture_effect",
                "default": "off",
                "setup": False,
                "values": ["off", "neg", "bw"],
            },
            "audio_in": {
                "type": "boolean",
                "label": "Audio In",
                "state_key": "audio_in",
                "default": False,
                "setup": False,
                "help": (
                    "Embed the audio input in the camera's outputs. The camera takes 8 to 16 seconds to "
                    "answer a change."
                ),
            },
            "stream1_enabled": {
                "type": "boolean",
                "label": "Stream 1 (H.265) On",
                "state_key": "stream1_enabled",
                "default": True,
                "setup": False,
                "help": (
                    "Each stream on adds its bitrate to the network. Takes a few seconds; the stream "
                    "restarts."
                ),
            },
            "stream2_enabled": {
                "type": "boolean",
                "label": "Stream 2 (H.264) On",
                "state_key": "stream2_enabled",
                "default": True,
                "setup": False,
                "help": "The stream a panel preview uses. Takes a few seconds; the stream restarts.",
            },
            "stream3_enabled": {
                "type": "boolean",
                "label": "Stream 3 (H.264) On",
                "state_key": "stream3_enabled",
                "default": True,
                "setup": False,
                "help": "A small 640x360 stream; a panel preview uses it when stream 2 is off.",
            },
            "stream2_bitrate": {
                "type": "integer",
                "label": "Stream 2 Bitrate (kbps)",
                "state_key": "stream2_bitrate",
                "default": 7000,
                "setup": False,
                "min": 2000,
                "max": 20000,
                "help": "2000 to 20000. The stream restarts.",
            },
            "tally_level": {
                "type": "enum",
                "label": "Tally Brightness",
                "state_key": "tally_level",
                "default": "high",
                "setup": False,
                "values": ["off", "low", "high"],
            },
            "tally_mode": {
                "type": "enum",
                "label": "Tally Mode",
                "state_key": "tally_mode",
                "default": "link",
                "setup": False,
                "values": ["link", "normal"],
                "help": "link: the lamp and its brightness switch together. normal: set separately.",
            },
            "camera_name": {
                "type": "string",
                "label": "Camera Name",
                "state_key": "camera_name",
                "default": "",
                "setup": False,
                "help": "1 to 16 letters, digits and hyphens.",
            },
            "srt_mode": {
                "type": "enum",
                "label": "SRT Mode",
                "state_key": "srt_mode",
                "default": "caller",
                "setup": False,
                "values": ["caller", "listener"],
                "help": (
                    "caller: the camera sends to SRT Destination. listener: a decoder connects to the "
                    "camera."
                ),
            },
            "srt_url": {
                "type": "string",
                "label": "SRT Destination",
                "state_key": "srt_url",
                "default": "",
                "setup": False,
                "help": "IP address or host name to send to (caller mode).",
            },
            "srt_port": {
                "type": "integer",
                "label": "SRT Port",
                "state_key": "srt_port",
                "default": 1025,
                "setup": False,
                "min": 1024,
                "max": 65534,
            },
            "srt_latency": {
                "type": "integer",
                "label": "SRT Latency (ms)",
                "state_key": "srt_latency",
                "default": 120,
                "setup": False,
                "min": 20,
                "max": 8000,
            },
            "rtmp_url": {
                "type": "string",
                "label": "RTMP Server",
                "state_key": "rtmp_url",
                "default": "",
                "setup": False,
                "help": (
                    "The server's RTMP URL, e.g. rtmp://a.rtmp.youtube.com/live2. Enter the stream key on "
                    "the camera's web page."
                ),
            },
        },
        "quick_actions": ["power_on", "power_off", "tally_on", "tally_off"],
    }

    HEALTH_FAULT_MESSAGE = "The camera stopped answering its web API."

    # Command -> the method that sends it.
    _COMMANDS = {
        "power_on": "_cmd_power",
        "power_off": "_cmd_power",
        "reboot": "_cmd_reboot",
        "factory_reset": "_cmd_factory_reset",
        "zoom_in": "_cmd_zoom_move",
        "zoom_out": "_cmd_zoom_move",
        "zoom_stop": "_cmd_zoom_stop",
        "zoom_direct": "_cmd_zoom_direct",
        "focus_auto": "_cmd_focus_mode",
        "focus_manual": "_cmd_focus_mode",
        "focus_near": "_cmd_focus_move",
        "focus_far": "_cmd_focus_move",
        "focus_stop": "_cmd_focus_stop",
        "focus_one_push": "_cmd_focus_one_push",
        "preset_recall": "_cmd_preset",
        "preset_save": "_cmd_preset",
        "preset_clear": "_cmd_preset",
        "tally_on": "_cmd_tally",
        "tally_off": "_cmd_tally",
        "wb_one_push_trigger": "_cmd_wb_one_push",
        "srt_start": "_cmd_srt",
        "srt_stop": "_cmd_srt",
        "rtmp_start": "_cmd_rtmp",
        "rtmp_stop": "_cmd_rtmp",
    }

    _client: httpx.AsyncClient | None = None

    def __init__(self, device_id: str, config: dict[str, Any], state: Any, events: Any) -> None:
        super().__init__(device_id, config, state, events)
        self._client = None
        self._auth: httpx.DigestAuth | None = None
        self._lock = asyncio.Lock()
        self._slow_due = 0.0
        self._unsupported: set[str] = set()
        self._values: dict[str, dict[str, str]] = {}
        self._power_task: asyncio.Task | None = None
        self._zoom_task: asyncio.Task | None = None

    # ── Config accessors ──

    @property
    def _host(self) -> str:
        return str(self.config.get("host", "") or "").strip()

    @property
    def _port(self) -> int:
        return _as_int(self.config.get("port"), 80) or 80

    def _base_url(self) -> str:
        scheme = "https" if _as_bool(self.config.get("ssl", False)) else "http"
        return f"{scheme}://{self._host}:{self._port}"

    def _speed(self, params: dict[str, Any], config_key: str, default: int) -> int:
        speed = params.get("speed")
        if speed is None or speed == "":
            speed = self.config.get(config_key, default)
        return max(0, min(7, _as_int(speed, default)))

    def _auth_fault(self) -> ConnectionFaultError:
        if not str(self.config.get("password", "") or ""):
            return ConnectionFaultError("The camera needs its web password and none is entered.", code="auth_failed")
        return ConnectionFaultError("The camera refused the user name and password.", code="auth_failed")

    def _sign_in(self) -> httpx.DigestAuth:
        username = str(self.config.get("username", "") or "")
        password = str(self.config.get("password", "") or "")
        if not username or not password:
            # Never send a sign-in that cannot succeed: the camera has no
            # account without a password.
            raise self._auth_fault()
        return httpx.DigestAuth(username, password)

    def _in_standby(self) -> bool:
        return self.get_state("power") == "standby"

    # ── Connection lifecycle ──

    async def _create_transport(self, transport_type: str) -> None:
        if not self._host:
            raise ConnectionFaultError("No IP address is entered.", code="invalid_config")
        auth = self._sign_in()
        if not await self._verify_reachable(self._host, self._port):
            raise ConnectionError(f"{self._host}:{self._port} is not responding")
        self._auth = auth
        self._client = httpx.AsyncClient(
            base_url=self._base_url(),
            verify=_as_bool(self.config.get("verify_ssl", False)),
            timeout=httpx.Timeout(10.0, connect=5.0),
            follow_redirects=False,
        )

    async def _post_connect(self) -> None:
        self._unsupported = set()
        self._values = {}
        self._slow_due = 0.0
        try:
            await self._read_group("system")
        except CameraRefused as exc:
            raise ConnectionFaultError(
                f"The device at {self._host} answered, but not with the Marshall camera API ({exc}).",
                code="invalid_config",
            ) from exc
        camera = await self._read_group("camera") or {}
        if reports_pan_tilt(self._values.get("system", {}), camera):
            raise ConnectionFaultError(
                f"This is a Marshall pan/tilt camera ({self.get_state('model') or 'model not reported'}). "
                "Choose the Marshall PTZ Camera driver for it.",
                code="invalid_config",
            )
        log.info(
            f"[{self.device_id}] Connected to Marshall {self.get_state('model') or 'camera'} "
            f"{self.get_state('serial_number') or ''} at {self._host}:{self._port} "
            f"(firmware {self.get_state('firmware_release') or 'unknown'})"
        )

    async def _initial_sync(self) -> None:
        await self.poll()

    def _link_alive(self) -> bool:
        return self._client is not None

    async def _close_session(self) -> None:
        self._cancel_watches()
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    async def _liveness_probe(self) -> None:
        try:
            await self._get("/command/inquiry.cgi?inqjs=system")
        except CameraRefused:
            return  # it answered: the link is up

    # ── HTTP plumbing ──

    async def _get(self, path: str, timeout: float | None = None) -> str:
        """One GET under the lock. Returns the body of a 200. A 401 raises the
        typed auth_failed; any other refusal raises CameraRefused; a dead
        link raises ConnectionError."""
        resp = await self._request(path, timeout)
        if resp.status_code == 401:
            raise self._auth_fault()
        if resp.status_code != 200:
            raise CameraRefused(f"HTTP {resp.status_code}", http_status=resp.status_code)
        return resp.text

    async def _request(self, path: str, timeout: float | None) -> httpx.Response:
        client = self._client
        if client is None:
            raise ConnectionError("Not connected")
        kwargs: dict[str, Any] = {"auth": self._auth}
        if timeout is not None:
            kwargs["timeout"] = httpx.Timeout(timeout, connect=5.0)
        async with self._lock:
            try:
                return await client.get(path, **kwargs)
            except httpx.TransportError as exc:
                raise ConnectionError(f"{self._host} is not responding: {exc}") from exc

    async def _set(self, field: _Field, value: str, what: str, timeout: float | None = None) -> None:
        """``/command/<cgi>.cgi?<param>=<value>``. Raises CommandRefusedError
        when the camera answers anything but 200."""
        cgi, param = field.cgi, field.param
        # ':' and '/' go as typed: a CV355-27X-IP refuses an RTMP server
        # address with them percent-encoded (400) and takes it as typed.
        path = f"/command/{cgi}.cgi?{param}={quote(value, safe=',:/')}"
        try:
            await self._get(path, timeout)
        except CameraRefused as exc:
            if exc.http_status == 500 and self._in_standby():
                raise CommandRefusedError(STANDBY_SENTENCE) from exc
            raise CommandRefusedError(f"The camera refused {what} ({exc}).") from exc

    async def _read_group(self, group: str) -> dict[str, str] | None:
        """Read one inquiry group into state. None when this camera has no
        such group (it is not asked again on this connection)."""
        if group in self._unsupported:
            return None
        try:
            body = await self._get(f"/command/inquiry.cgi?inqjs={group}")
        except CameraRefused as exc:
            if group == "system":
                raise
            if exc.http_status in (400, 403, 404):
                self._unsupported.add(group)
                return None
            raise ConnectionError(f"The camera answered the {group} read with {exc}") from exc
        values = parse_inquiry(body)
        self._values[group] = values
        self._apply(group, values)
        return values

    def _apply(self, group: str, values: dict[str, str]) -> None:
        updates = _table_reads(group, values)
        if group == "ptzf" and "AbsolutePTZF" in values:
            updates.update(parse_ptzf(values["AbsolutePTZF"]))
        if group == "imaging":
            updates.update(self._priority_value(values))
        if updates:
            self.set_states(updates)
        if group in ("camera", "network", "user"):
            self._update_preview()

    @staticmethod
    def _priority_value(values: dict[str, str]) -> dict[str, Any]:
        """Shutter or iris as in effect: in that priority mode the camera
        reports it under the priority name."""
        fields = _PRIORITY_FIELDS.get(values.get("ExposureMode", ""))
        if not fields or fields[1] not in values:
            return {}
        value = _read_value(values[fields[1]], "int")
        if value is None:
            return {}
        return {"shutter" if fields[0] == "ExposureExposureTime" else "iris": value}

    def _preview_stream(self) -> str:
        """The H.264 stream a panel preview uses: 2, else 3, else none."""
        camera = self._values.get("camera", {})
        for stream in ("2", "3"):
            if camera.get(f"ImageCodec{stream}", "off") not in ("", "off"):
                return stream
        return ""

    def _update_preview(self) -> None:
        """The camera's RTSP stream for the Video Panel."""
        camera = self._values.get("camera", {})
        network = self._values.get("network", {})
        if not camera or not network:
            return
        if _as_bool(self._values.get("user", {}).get("AuthenRTSP", "off")):
            self._preview_unavailable(
                "RTSP authentication is on at the camera. Turn it off on the "
                "camera's Stream page to show the camera on a panel."
            )
            return
        stream = self._preview_stream()
        if not stream:
            self._preview_unavailable("Streams 2 and 3 are off. Turn one on to show the camera on a panel.")
            return
        port = network.get(f"RTSPPort{stream}") or _RTSP_PORTS[stream]
        self.set_states({
            "preview_url": f"rtsp://{self._host}:{port}/h264",
            "preview_format": "rtsp",
            "preview_status": "",
            "preview_status_detail": "",
        })

    def _preview_unavailable(self, detail: str) -> None:
        self.set_states({
            "preview_url": "",
            "preview_format": "",
            "preview_status": "unavailable",
            "preview_status_detail": detail,
        })

    # ── Polling ──

    async def poll(self) -> None:
        if self._client is None:
            return
        groups = list(FAST_GROUPS)
        now = time.monotonic()
        if now >= self._slow_due:
            groups.extend(SLOW_GROUPS)
            self._slow_due = now + SLOW_INTERVAL_S
        for group in groups:
            try:
                await self._read_group(group)
            except CameraRefused as exc:
                # Only the status read raises this (an optional group the camera
                # refuses is skipped). A typed ConnectionError counts as a missed
                # poll; anything else is logged as unexpected and never counted.
                raise ConnectionError(f"The camera answered its status read with {exc}.") from exc

    def _watch_power(self, target: str) -> None:
        """Read the power state every few seconds until the camera reports
        ``target`` (it changes 16-19 s after the command)."""
        self._cancel_task("_power_task")

        async def _run() -> None:
            deadline = time.monotonic() + POWER_WATCH_S
            while time.monotonic() < deadline:
                await asyncio.sleep(POWER_WATCH_STEP_S)
                if not await self._read_quietly("system") or self.get_state("power") == target:
                    return

        self._power_task = asyncio.create_task(_run())

    def _watch_zoom(self) -> None:
        """Read the zoom position until two reads agree: the camera answers a
        Zoom To Position as it arrives, sometimes still settling."""
        self._cancel_task("_zoom_task")

        async def _run() -> None:
            deadline = time.monotonic() + ZOOM_WATCH_S
            last = self.get_state("zoom_position")
            while time.monotonic() < deadline:
                await asyncio.sleep(ZOOM_WATCH_STEP_S)
                if not await self._read_quietly("ptzf"):
                    return
                now = self.get_state("zoom_position")
                if now == last:
                    return
                last = now

        self._zoom_task = asyncio.create_task(_run())

    async def _read_quietly(self, group: str) -> bool:
        """A read-back read: False when it failed (the poll reports a dead link)."""
        try:
            await self._read_group(group)
        except Exception as exc:
            log.debug(f"[{self.device_id}] Read-back of {group} stopped: {exc}")
            return False
        return True

    def _cancel_task(self, attr: str) -> None:
        task = getattr(self, attr)
        setattr(self, attr, None)
        if task is not None and not task.done():
            task.cancel()

    def _cancel_watches(self) -> None:
        self._cancel_task("_power_task")
        self._cancel_task("_zoom_task")

    # ── Commands ──

    async def send_command(self, command: str, params: dict[str, Any] | None = None) -> Any:
        method = self._command_method(command)
        await getattr(self, method)(command, params or {})
        return None

    def _command_method(self, command: str) -> str:
        """The method that sends ``command``, once it may be sent now."""
        if self._client is None:
            raise ConnectionError(f"[{self.device_id}] Not connected")
        method = self._COMMANDS.get(command)
        if method is None:
            raise ValueError(f"Unknown command: {command}")
        if command in _AWAKE_ONLY and self._in_standby():
            raise CommandRefusedError(STANDBY_SENTENCE)
        return method

    async def _cmd_power(self, command: str, params: dict[str, Any]) -> None:
        target = "on" if command == "power_on" else "standby"
        await self._set(_SYSTEM, target, "Power On" if target == "on" else "Standby")
        self._watch_power(target)

    async def _cmd_reboot(self, command: str, params: dict[str, Any]) -> None:
        await self._set(_SYSTEM, "reboot", "Reboot")

    async def _cmd_factory_reset(self, command: str, params: dict[str, Any]) -> None:
        mode = str(params.get("mode", "") or "")
        if mode not in ("soft", "hard"):
            raise ValueError("Choose soft (keep network settings) or hard (everything).")
        await self._set(_Field("main", "FactoryDefault"), mode, "the factory reset")

    async def _cmd_zoom_move(self, command: str, params: dict[str, Any]) -> None:
        word, what = ("tele", "Zoom In") if command == "zoom_in" else ("wide", "Zoom Out")
        await self._set(_MOVE, f"{word},{self._speed(params, 'zoom_speed', 4)}", what)

    async def _cmd_zoom_stop(self, command: str, params: dict[str, Any]) -> None:
        if self._in_standby():
            return  # nothing is moving, and the camera answers 500
        await self._set(_MOVE, "stop,zoom", "Zoom Stop")
        await self._read_group("ptzf")

    async def _cmd_zoom_direct(self, command: str, params: dict[str, Any]) -> None:
        position = max(0, min(0x7AC0, _as_int(params.get("position"), 0)))
        # Answered as the zoom arrives: up to 4.6 s wide to full optical.
        await self._set(_Field("ptzf", "AbsoluteZoom"), f"{position:04X}", f"zoom position {position}",
                        timeout=SLOW_WRITE_TIMEOUT_S)
        await self._read_group("ptzf")
        self._watch_zoom()

    async def _cmd_focus_mode(self, command: str, params: dict[str, Any]) -> None:
        await self._write_setting("focus_mode", "auto" if command == "focus_auto" else "manual")

    async def _require_manual_focus(self, what: str) -> None:
        await self._read_group("camera")
        if self.get_state("focus_mode") != "manual":
            raise CommandRefusedError(f"{what} works in manual focus. Choose Manual Focus first.")

    async def _cmd_focus_move(self, command: str, params: dict[str, Any]) -> None:
        await self._require_manual_focus(_MANUAL_FOCUS_ONLY[command])
        word = "near" if command == "focus_near" else "far"
        await self._set(_MOVE, f"{word},{self._speed(params, 'focus_speed', 3)}", _MANUAL_FOCUS_ONLY[command])

    async def _cmd_focus_stop(self, command: str, params: dict[str, Any]) -> None:
        if self._in_standby() or self.get_state("focus_mode") != "manual":
            return  # nothing is moving, and the camera answers 500
        await self._set(_MOVE, "stop,focus", "Focus Stop")
        await self._read_group("ptzf")

    async def _cmd_focus_one_push(self, command: str, params: dict[str, Any]) -> None:
        await self._require_manual_focus(_MANUAL_FOCUS_ONLY[command])
        await self._set(_MOVE, "onepushaf,0", _MANUAL_FOCUS_ONLY[command], timeout=SLOW_WRITE_TIMEOUT_S)
        await self._read_group("ptzf")

    async def _cmd_preset(self, command: str, params: dict[str, Any]) -> None:
        preset = _as_int(params.get("preset"), -1)
        if not 0 <= preset <= 255:
            raise ValueError("Preset must be 0 to 255.")
        param, what = {
            "preset_recall": ("PresetCall", "recalling preset"),
            "preset_save": ("PresetSet", "saving preset"),
            "preset_clear": ("PresetClear", "deleting preset"),
        }[command]
        await self._set(_Field("presetposition", param), str(preset), f"{what} {preset}", timeout=SLOW_WRITE_TIMEOUT_S)
        if command == "preset_recall":
            # Answered as the zoom arrives (about 2 s from wide to mid zoom).
            await self._read_group("ptzf")
            self._watch_zoom()

    async def _cmd_tally(self, command: str, params: dict[str, Any]) -> None:
        await self._write_setting_raw(_Field("tally", "TallyControl", "onoff"), command == "tally_on", "the tally lamp")

    async def _cmd_wb_one_push(self, command: str, params: dict[str, Any]) -> None:
        await self._set(_Field("imaging", "WhiteBalanceOnePushTrg"), "on", "One Push White Balance")

    async def _cmd_srt(self, command: str, params: dict[str, Any]) -> None:
        starting = command == "srt_start"
        try:
            await self._write_setting_raw(_Field("srt", "SRTEnable", "onoff"), starting, "SRT streaming")
        except CommandRefusedError as exc:
            await self._read_group("srt")
            raise self._srt_refusal(exc) if starting else exc

    def _srt_refusal(self, exc: Exception) -> Exception:
        srt = self._values.get("srt", {})
        no_destination = srt.get("SRTConnectMode") == "caller" and not srt.get("SRTUrl")
        if no_destination:
            return CommandRefusedError("The camera refused to start SRT: no SRT Destination is set.")
        return exc

    async def _cmd_rtmp(self, command: str, params: dict[str, Any]) -> None:
        starting = command == "rtmp_start"
        try:
            await self._write_setting_raw(_Field("rtmp", "RtmpEnable", "onoff"), starting, "RTMP streaming")
        except CommandRefusedError as exc:
            await self._read_group("rtmp")
            raise self._rtmp_refusal(exc) if starting else exc

    def _rtmp_refusal(self, exc: Exception) -> Exception:
        rtmp = self._values.get("rtmp", {})
        if not rtmp.get("RtmpServerUrl1"):
            return CommandRefusedError("The camera refused to start RTMP: no RTMP server is set.")
        if rtmp.get("RtmpStreamKey1Used") == "0":
            return CommandRefusedError(
                "The camera refused to start RTMP: no stream key is set. Enter it on the camera's web page."
            )
        return exc

    # ── Device settings ──

    async def set_device_setting(self, key: str, value: Any) -> Any:
        if self._client is None:
            raise ConnectionError(f"[{self.device_id}] Not connected")
        if key not in _SETTINGS:
            raise ValueError(f"Unknown device setting: {key}")
        # The workbook says 12 characters; a CV355-27X-IP keeps 16, takes
        # letters, digits and hyphens, and refuses a space, dot or underscore.
        if key == "camera_name" and not _CAMERA_NAME.fullmatch(str(value)):
            raise ValueError("Camera name must be 1 to 16 letters, digits and hyphens.")
        await self._check_mode(key)
        await self._write_setting(key, value)

    async def _check_mode(self, key: str) -> None:
        required = _REQUIRES.get(key)
        if required is None:
            return
        mode_key, modes, sentence = required
        group = "system" if mode_key == "power" else _SETTINGS[mode_key].cgi
        await self._read_group(group)
        if self.get_state(mode_key) not in modes:
            raise CommandRefusedError(sentence)

    async def _write_setting(self, key: str, value: Any) -> None:
        label = self.DRIVER_INFO["device_settings"][key]["label"]
        timeout = SLOW_WRITE_TIMEOUT_S if key in _SLOW_SETTINGS else None
        await self._write_setting_raw(_SETTINGS[key], value, label, timeout)

    async def _write_setting_raw(self, field: _Field, value: Any, what: str, timeout: float | None = None) -> None:
        """Write one parameter, then read its group back. The camera answers
        200 to values it does not apply (hue in the default image mode), so a
        write is only reported done once the camera reports the new value."""
        wire = _write_value(value, field.kind)
        await self._set(field, wire, f"{what} = {wire}", timeout)
        reported = None
        # Read back twice: a CV355-27X-IP took Focus Mode = auto straight after
        # a One Push Auto Focus, still reported manual 0.4 s later, and
        # reported auto a moment after that.
        for pause in (READ_BACK_DELAY_S, READ_BACK_RETRY_S):
            await asyncio.sleep(pause)
            reported = await self._read_param(field.cgi, field.param)
            if reported == wire:
                return
        if reported is None:
            raise CommandRefusedError(f"This camera does not report {what}, so the change cannot be confirmed.")
        raise CommandRefusedError(f"The camera accepted {what} = {wire} but still reports {reported}.")

    async def _read_param(self, cgi: str, param: str) -> str | None:
        """Read a written parameter's group again and return what it reports,
        under the priority name where the exposure mode moves it there."""
        await self._read_group(cgi)
        values = self._values.get(cgi, {})
        fields = _PRIORITY_FIELDS.get(values.get("ExposureMode", "")) if cgi == "imaging" else None
        return values.get(fields[1] if fields and fields[0] == param else param)

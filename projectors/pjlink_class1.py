"""PJLink Class 1 and Class 2 projector control.

Python handles the session challenge, associates each unnumbered terminal
name with its query and reconciles UDP changes with TCP status replies.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
from typing import Any

from openavc.drivers.base import BaseDriver, ConnectionFaultError
from openavc.utils.logger import get_logger

try:
    from openavc.drivers.base import CommandRefusedError
except ImportError:  # a server before 0.37.1
    CommandRefusedError = RuntimeError

log = get_logger(__name__)

# What the device card says when the projector refuses the password. PJLink's
# refusal is "PJLINK ERRA" (spec 1.04, 5.1 (1-4)).
_REFUSED_MESSAGE = "The projector refused the PJLink password (PJLINK ERRA)."
_NO_PASSWORD_MESSAGE = "The projector requires a PJLink password and none is entered."


_INFO = {
    "NAME": "projector_name",
    "INF1": "manufacturer",
    "INF2": "product_name",
    "INFO": "other_info",
    "SNUM": "serial_number",
    "SVER": "firmware",
    "RLMP": "replacement_lamp",
    "RFIL": "replacement_filter",
}
_CLASS2_STATIC = ("SNUM", "SVER", "RLMP", "RFIL", "RRES")
_CLASS2_KEYS = (
    "serial_number",
    "firmware",
    "replacement_lamp",
    "replacement_filter",
    "recommended_resolution",
    "filter_hours",
    "freeze",
    "input_resolution",
    "signal_status",
    "freeze_supported",
    "filter_hours_supported",
    "speaker_volume_supported",
    "microphone_volume_supported",
    "notification_mac",
)
_SUPPORT = {
    "FILT": "filter_hours_supported",
    "FREZ": "freeze_supported",
    "SVOL": "speaker_volume_supported",
    "MVOL": "microphone_volume_supported",
}
_MUTES = {
    "mute_video": "11",
    "unmute_video": "10",
    "mute_audio": "21",
    "unmute_audio": "20",
    "mute_all": "31",
    "unmute_all": "30",
}
_STEPS = {
    "volume_up": ("SVOL", "1"),
    "volume_down": ("SVOL", "0"),
    "mic_volume_up": ("MVOL", "1"),
    "mic_volume_down": ("MVOL", "0"),
}
_ERRORS = {
    "ERR1": "This function is not supported.",
    "ERR2": "Check the selected input or value.",
    "ERR3": "The projector is not ready. Wait for power or input switching to finish.",
    "ERR4": "The projector reported a fault. Check its error status.",
}


def _sha256_prefix(challenge: str, nonce: str, password: str) -> str:
    combined = int(challenge, 16) ^ int(nonce, 16)
    return (
        nonce + hashlib.sha256(f"{combined:032x}{password}".encode("ascii")).hexdigest()
    )


def _is_input_code(code: str) -> bool:
    return re.fullmatch("[1-6][1-9A-Z]", code) is not None


class PJLinkDriver(BaseDriver):
    """PJLink projector control with automatic class detection."""

    DRIVER_INFO = {
        "id": "pjlink_class1",
        "name": "PJLink Class 1 and Class 2 Projector",
        "manufacturer": "Generic",
        "category": "projector",
        "version": "2.8.1",
        # The connection lifecycle hooks this driver overrides landed in 0.24.0.
        "min_platform_version": "0.25.0",
        "author": "OpenAVC",
        "description": "Control power, inputs and AV mute. On Class 2 projectors, read input names, resolution and service information, freeze video and adjust volume where supported.",
        "source_url": "https://pjlink.jbmia.or.jp/english/data_cl2/PJLink_5-1.pdf",
        "tags": ["pjlink", "projector", "generic"],
        "verified": True,
        "simulated": True,
        "protocols": ["pjlink"],
        "ports": [4352],
        "transport": "tcp",
        "push": {"type": "udp_listener", "port": 4352},
        # ``cross_vendor: true`` marks this as the cross-vendor anchor, so
        # vendor-specific projector drivers (sharp_nec_projector,
        # epson_escvp, sony_vpl, panasonic_pt, ...) demote this entry to an
        # alternative whenever they match the same projector.
        #
        # The tcp_probe identifies a PJLink projector straight from the
        # catalog, before this driver is installed: every PJLink projector
        # greets a new connection on 4352 with "PJLINK 0" (no password) or
        # "PJLINK 1 <random>" (password set) before anything is sent. The
        # sibling pjlink_class1_discovery.py companion (Class 2 search, then
        # the Class 1 INFO queries) runs only once the driver is installed,
        # and adds the MAC, manufacturer and model. ``port_open: [4352]``
        # is the weakest hint, for a projector whose greeting never arrives.
        "discovery": {
            "tcp_probe": {
                "port": 4352,
                "expect_regex": r"^PJLINK [01]\b",
                "timeout_ms": 3000,
                "cross_vendor": True,
            },
            "python": {
                "file": "./pjlink_class1_discovery.py",
                "cross_vendor": True,
            },
            "port_open": [4352],
        },
        "compatible_models": [
            {
                "manufacturer": "Generic",
                "models": ["Any PJLink Class 1 compatible projector"],
                "confidence": "untested",
                "notes": (
                    "PJLink is a JBMIA cross-vendor standard. Any projector "
                    "advertising PJLink Class 1 (or Class 2) support in its "
                    "datasheet should work with this driver. Brand-specific "
                    "drivers (when available) generally expose more — lamp "
                    "diagnostics, vendor-specific picture modes, faster polling, "
                    "extended status — and should be preferred over PJLink."
                ),
            },
            {
                "manufacturer": "Generic",
                "models": ["Any PJLink Class 2 compatible projector"],
                "confidence": "untested",
                "notes": "Available inputs, freeze, volume and service readings depend on the projector.",
            },
            {
                "manufacturer": "Panasonic",
                "models": [
                    "PT-MZ Series (MZ16K, MZ20K, MZ13K, MZ10K)",
                    "PT-RZ Series (RZ31K, RZ660, RZ570)",
                    "PT-DZ Series (DZ21K2)",
                    "PT-FRZ Series",
                    "PT-EZ Series",
                ],
                "confidence": "untested",
                "notes": (
                    "Panasonic commercial PT- series. Datasheets confirm Class 1 + 2. "
                    "The dedicated `panasonic_pt` driver covers more (NTCONTROL Protocol 2 "
                    "with md5 session auth, lamp/laser diagnostics) — prefer it when "
                    "available for the same model."
                ),
            },
            {
                "manufacturer": "Sharp NEC",
                "models": [
                    "PA Series (PA1705UL, PA1505UL, PA803UL, PA653UL)",
                    "PX Series (PX1004UL)",
                    "PH Series (PH3501QL, PH2601QL)",
                    "ME Series",
                    "M Series",
                    "NP Series",
                    "Sharp XP Series (XP-P701U, XP-P621U, XP-X171Q, XP-V series)",
                ],
                "confidence": "untested",
                "notes": (
                    "Combined Sharp NEC Display Solutions lineup (post-2020 merger). "
                    "Sharp XP series and NEC PA/PX/PH/ME/M/NP series. JBMIA-registered "
                    "for Sharp XP models. NaViSet Administrator is the vendor's own "
                    "richer control software; PJLink is the open cross-vendor fallback. "
                    "The dedicated `sharp_nec_projector` driver covers more (NEC native "
                    "command set, lens/zoom/shift control)."
                ),
            },
            {
                "manufacturer": "Sony",
                "models": [
                    "VPL-PHZ Series (PHZ61, PHZ51)",
                    "VPL-FHZ Series",
                    "VPL-XW Series (XW7000, XW6000, XW5000)",
                    "VPL-FX Series (FX52)",
                    "VPL-CX Series (CX61)",
                ],
                "confidence": "untested",
                "notes": (
                    "Sony VPL data projectors. Configure via Web Advanced Menu → "
                    "PJLINK. Up to 3 controllers can connect simultaneously. "
                    "The dedicated `sony_vpl` driver (ADCP / SDAP) covers more "
                    "(SHA-256 challenge-response auth, native lens controls)."
                ),
            },
            {
                "manufacturer": "Epson",
                "models": ["EB-L530U"],
                "confidence": "partial",
                "notes": (
                    "The EB-L530U returned its PJLink password prompt over TCP "
                    "and its discovery response over UDP. Class 2 controls were "
                    "tested in simulation only. For Epson-specific controls, "
                    "use the Epson ESC/VP driver."
                ),
            },
            {
                "manufacturer": "Epson",
                "models": [
                    "EH-QS100 Series",
                    "EH-QL3000 / EH-QL7000",
                    "EH-QB1000",
                    "EB-PQ Series (PQ2000, PQ2200)",
                    "EB-L Series (L730G)",
                    "CB-PQ Series",
                ],
                "confidence": "untested",
                "notes": (
                    "Registered for PJLink Class 2. Modern Epson commercial laser/lamp models. The "
                    "dedicated `epson_escvp` driver covers more (ESC/VP command set, faster, "
                    "brand-specific picture modes)."
                ),
            },
            {
                "manufacturer": "BenQ",
                "models": [
                    "LU Series (LU960UST, LU951ST, LU935ST)",
                    "LK Series",
                    "LH Series",
                    "MH Series",
                    "MX Series",
                ],
                "confidence": "untested",
                "notes": (
                    "BenQ commercial install projectors with the network function "
                    "enabled. Activated via the Network setting on the projector menu."
                ),
            },
            {
                "manufacturer": "Optoma",
                "models": [
                    "UHZ Series",
                    "ZH Series (ZH551)",
                    "ZK Series",
                    "Professional J-Series (JEV, JSV, JNV, JWV, JTV, JCV, JPV)",
                    "Wave 335RK",
                ],
                "confidence": "untested",
                "notes": (
                    "Registered for PJLink Class 2. Optoma commercial / professional install projectors."
                ),
            },
            {
                "manufacturer": "Christie",
                "models": [
                    "DHD/DWU Series (850, 1075, 1100)",
                    "GS Series (D13WU-HS, D16WU-HS)",
                    "Boxer Series",
                    "M-RGB Series",
                ],
                "confidence": "untested",
                "notes": (
                    "Christie commercial laser and lamp projectors. PJLink alongside "
                    "Christie's native serial / IP API. Some models require enabling "
                    "network IP control before PJLink will respond."
                ),
            },
            {
                "manufacturer": "Barco",
                "models": [
                    "F50 Series",
                    "F70 Series",
                    "F80 Series",
                    "F90 Series",
                    "Loop II Series",
                ],
                "confidence": "untested",
                "notes": (
                    "Barco F-series and Loop projectors. PJLink is a fallback to "
                    "Barco's native Pulse REST API which exposes more capability."
                ),
            },
            {
                "manufacturer": "Hitachi",
                "models": [
                    "CP-X Series",
                    "CP-WX Series",
                    "CP-WU Series",
                    "LP Series",
                ],
                "confidence": "untested",
                "notes": (
                    "Hitachi commercial projectors with the network/LAN module "
                    "fitted. Not all Hitachi models include networking — check "
                    "the datasheet."
                ),
            },
            {
                "manufacturer": "Canon",
                "models": [
                    "XEED 4K6020Z",
                    "XEED LX-MU800Z / LX-MU500Z",
                    "XEED WUX450ST / WX450ST",
                    "XEED SX series",
                ],
                "confidence": "untested",
                "notes": (
                    "Canon XEED commercial install projectors. Canon's product "
                    "literature lists PJLink as a supported network control method."
                ),
            },
            {
                "manufacturer": "Fujifilm",
                "models": [
                    "FP-Z series (FP-Z5000, FP-Z6000, FP-ZUH6000)",
                ],
                "confidence": "untested",
                "notes": (
                    "Registered for PJLink Class 2. Fujifilm folded-light-path ultra-short-throw "
                    "commercial projectors."
                ),
            },
            {
                "manufacturer": "Vivitek",
                "models": [
                    "DK Series",
                    "DU Series",
                    "DH Series",
                ],
                "confidence": "untested",
                "notes": (
                    "Vivitek (Delta Electronics) commercial install projectors with "
                    "the network function. Confirm PJLink in the model's datasheet."
                ),
            },
        ],
        "help": {
            "overview": (
                "The projector reports its PJLink class on connection. Class 2 adds "
                "named inputs, signal and maintenance information. Freeze and speaker "
                "or microphone volume depend on the hardware. Class 1 has been tested "
                "on equipment. Class 2 controls have been tested in simulation."
            ),
            "setup": (
                "Enable PJLink and network control in standby. Enter the projector address, "
                "TCP port (normally 4352) and its PJLink password if required. Select SHA-256 "
                "for projectors set to the newer sign-in method. Read Device Information "
                "again after renaming inputs."
            ),
            "connection": (
                "For live Class 2 alerts, register this controller's IP address as the "
                "notification destination on the projector, allow inbound UDP 4352 and "
                "enable Receive Notifications. Complete discovery first. While the listener "
                "uses this port, discovery still recognizes the TCP greeting but can miss "
                "broadcast replies. Keep polling enabled to recover missed changes."
            ),
        },
        "default_config": {
            "host": "",
            "port": 4352,
            "password": "",
            "poll_interval": 15,
            "authentication": "MD5",
            "notifications": False,
            "simulated_class": "2",
        },
        "config_schema": {
            "host": {"type": "string", "required": True, "label": "IP Address"},
            "port": {"type": "integer", "default": 4352, "label": "Port"},
            "password": {
                "type": "string",
                "default": "",
                "label": "Password",
                "secret": True,
            },
            "authentication": {
                "type": "enum",
                "default": "MD5",
                "label": "PJLink Password Method",
                "values": ["MD5", "SHA-256"],
                "description": "Match the projector's PJLink security setting. SHA-256 requires a compatible projector and password. Older projects keep MD5.",
            },
            "notifications": {
                "type": "boolean",
                "default": False,
                "label": "Receive Notifications",
                "description": "Class 2 with OpenAVC 0.40.0 or newer. Set the projector to send to this controller on UDP 4352. Turn this off during a broadcast search for other projectors.",
            },
            "simulated_class": {
                "type": "enum",
                "default": "2",
                "values": ["1", "2"],
                "label": "PJLink Class for Simulation",
                "learned_from": "pjlink_class",
                "description": "Choose the class to simulate. A connected projector reports its own class.",
            },
            "poll_interval": {
                "type": "integer",
                "default": 15,
                "min": 0,
                "label": "Poll Interval (sec)",
                "description": "Zero keeps manual refresh, connection checks and enabled notifications. Other changes are read on request.",
            },
        },
        "state_variables": {
            "power": {
                "type": "enum",
                "values": ["off", "on", "warming", "cooling"],
                "label": "Power State",
                "control": True,
                "cloud_priority": "high",
            },
            "input": {
                "type": "string",
                "label": "Input",
                "control": True,
            },
            "available_inputs": {
                "type": "string",
                "label": "Available Inputs",
            },
            "input_options": {
                "type": "string",
                "label": "Input Options (picker)",
                "help": (
                    "JSON list of the inputs the projector reported via "
                    "INST, in the Input reading's words. Backs the Set "
                    "Input dropdown."
                ),
            },
            "mute_video": {"type": "boolean", "label": "Video Mute", "control": True},
            "mute_audio": {"type": "boolean", "label": "Audio Mute", "control": True},
            "lamp_hours": {
                "type": "integer",
                "label": "Lamp Hours",
                "unit": "h",
                "min": 0,
            },
            "lamp_count": {
                "type": "integer",
                "label": "Number of Lamps",
                "min": 0,
                "max": 8,
            },
            # Per-lamp hours. PJLink's LAMP reply carries up to 8 lamp/hour
            # pairs, and the parser writes one key per pair, so all eight are
            # declared even though most projectors report one. lamp_hours
            # above stays the first lamp's hours, which is what it has always
            # been. A single-lamp projector leaves lamp2..8 at 0.
            "lamp1_hours": {
                "type": "integer",
                "label": "Lamp 1 Hours",
                "unit": "h",
                "min": 0,
            },
            "lamp2_hours": {
                "type": "integer",
                "label": "Lamp 2 Hours",
                "unit": "h",
                "min": 0,
            },
            "lamp3_hours": {
                "type": "integer",
                "label": "Lamp 3 Hours",
                "unit": "h",
                "min": 0,
            },
            "lamp4_hours": {
                "type": "integer",
                "label": "Lamp 4 Hours",
                "unit": "h",
                "min": 0,
            },
            "lamp5_hours": {
                "type": "integer",
                "label": "Lamp 5 Hours",
                "unit": "h",
                "min": 0,
            },
            "lamp6_hours": {
                "type": "integer",
                "label": "Lamp 6 Hours",
                "unit": "h",
                "min": 0,
            },
            "lamp7_hours": {
                "type": "integer",
                "label": "Lamp 7 Hours",
                "unit": "h",
                "min": 0,
            },
            "lamp8_hours": {
                "type": "integer",
                "label": "Lamp 8 Hours",
                "unit": "h",
                "min": 0,
            },
            "error_status": {
                "type": "string",
                "label": "Error Status",
                "cloud_priority": "high",
            },
            "error_fan": {
                "type": "enum",
                "values": ["ok", "warning", "error"],
                "label": "Fan Status",
            },
            "error_lamp": {
                "type": "enum",
                "values": ["ok", "warning", "error"],
                "label": "Lamp Status",
            },
            "error_temp": {
                "type": "enum",
                "values": ["ok", "warning", "error"],
                "label": "Temperature Status",
            },
            "error_cover": {
                "type": "enum",
                "values": ["ok", "warning", "error"],
                "label": "Cover Status",
            },
            "error_filter": {
                "type": "enum",
                "values": ["ok", "warning", "error"],
                "label": "Filter Status",
            },
            "error_other": {
                "type": "enum",
                "values": ["ok", "warning", "error"],
                "label": "Other Error Status",
            },
            "input_name": {
                "type": "string",
                "label": "Input Terminal Name",
                "help": "The projector's label, or the stable Input name when no label is reported.",
            },
            "input_resolution": {
                "type": "string",
                "label": "Input Resolution",
                "help": "Current width and height in pixels when the projector recognizes the signal.",
            },
            "signal_status": {
                "type": "enum",
                "label": "Input Signal",
                "cloud_priority": "high",
                "values": ["Present", "No signal", "Unknown signal"],
            },
            "recommended_resolution": {
                "type": "string",
                "label": "Recommended Resolution",
            },
            "filter_hours": {
                "type": "integer",
                "min": 0,
                "max": 99999,
                "unit": "h",
                "label": "Filter Hours",
                "cloud_priority": "low",
                "help": "Some projectors return zero when they do not track filter hours.",
            },
            "replacement_lamp": {"type": "string", "label": "Replacement Lamp Models"},
            "replacement_filter": {
                "type": "string",
                "label": "Replacement Filter Models",
            },
            "serial_number": {"type": "string", "label": "Serial Number"},
            "firmware": {"type": "string", "label": "Software Version"},
            "other_info": {"type": "string", "label": "Additional Device Information"},
            "freeze": {"type": "boolean", "label": "Image Frozen", "control": True},
            "freeze_supported": {"type": "boolean", "label": "Freeze Supported"},
            "filter_hours_supported": {
                "type": "boolean",
                "label": "Filter Hours Supported",
            },
            "speaker_volume_supported": {
                "type": "boolean",
                "label": "Speaker Volume Supported",
                "help": "The projector reports support on the first adjustment.",
            },
            "microphone_volume_supported": {
                "type": "boolean",
                "label": "Microphone Volume Supported",
                "help": "The projector reports support on the first adjustment.",
            },
            "notification_mac": {"type": "string", "label": "Last Link-Up MAC Address"},
            "projector_name": {"type": "string", "label": "Projector Name"},
            "manufacturer": {"type": "string", "label": "Manufacturer"},
            "product_name": {"type": "string", "label": "Product Name"},
            "pjlink_class": {"type": "string", "label": "PJLink Class"},
        },
        "commands": {
            "read_info": {
                "label": "Read Device Information",
                "query_for": "pjlink_class",
                "help": "Refresh identity, class, available inputs, terminal names and replacement parts.",
            },
            "freeze": {
                "label": "Freeze Image",
                "sets": {"freeze": True},
                "help": "Class 2. Hold the current picture on a projector that supports freeze.",
            },
            "unfreeze": {
                "label": "Unfreeze Image",
                "sets": {"freeze": False},
                "help": "Class 2. Resume the live picture.",
            },
            "volume_up": {
                "label": "Speaker Volume Up",
                "help": "Class 2. Raise the speaker by one step.",
            },
            "volume_down": {
                "label": "Speaker Volume Down",
                "help": "Class 2. Lower the speaker by one step.",
            },
            "mic_volume_up": {
                "label": "Microphone Volume Up",
                "help": "Class 2. Raise the microphone by one step.",
            },
            "mic_volume_down": {
                "label": "Microphone Volume Down",
                "help": "Class 2. Lower the microphone by one step.",
            },
            "power_on": {
                "sets": {"power": "on"},
                "label": "Power On",
                "params": {},
                "help": "Turn on the projector and follow its reported warm-up state.",
            },
            "power_off": {
                "sets": {"power": "off"},
                "label": "Power Off",
                "params": {},
                "help": "Turn off the projector. Enters cooling state before fully powering down.",
            },
            "set_input": {
                "label": "Set Input",
                "sets": {"input": "{input}"},
                "params": {
                    "input": {
                        "type": "string",
                        "required": True,
                        "options_state": "input_options",
                        "help": (
                            "Choose a terminal or enter a name such as digital1, "
                            "an alias such as hdmi1 or a code such as 31. Labels "
                            "from Class 2 projectors keep the same Input values."
                        ),
                    }
                },
                "help": "Switch the projector's active input source.",
            },
            "mute_video": {
                "sets": {"mute_video": True},
                "label": "Video Mute On",
                "params": {},
                "help": "Blank the projected image (lamp stays on).",
            },
            "unmute_video": {
                "sets": {"mute_video": False},
                "label": "Video Mute Off",
                "params": {},
                "help": "Restore the projected image.",
            },
            "mute_audio": {
                "sets": {"mute_audio": True},
                "label": "Audio Mute On",
                "params": {},
                "help": "Mute the projector's built-in speaker.",
            },
            "unmute_audio": {
                "sets": {"mute_audio": False},
                "label": "Audio Mute Off",
                "params": {},
                "help": "Unmute the projector's built-in speaker.",
            },
            "mute_all": {
                "sets": {"mute_audio": True, "mute_video": True},
                "label": "AV Mute On",
                "params": {},
                "help": "Mute both audio and video.",
            },
            "unmute_all": {
                "sets": {"mute_audio": False, "mute_video": False},
                "label": "AV Mute Off",
                "params": {},
                "help": "Unmute both audio and video.",
            },
            "refresh": {
                "label": "Refresh Status",
                "query_for": "power",
                "params": {},
                "help": "Query all status from the projector immediately.",
            },
        },
        "actions": [
            {"id": "refresh"},
            {"id": "read_info"},
            {"id": "power_on"},
            {"id": "power_off"},
            {"id": "mute_video"},
            {"id": "unmute_video"},
            {"id": "freeze"},
            {"id": "unfreeze"},
        ],
        "quick_actions": [
            "power_on",
            "power_off",
            "mute_video",
            "unmute_video",
        ],
    }

    # PJLink input code -> friendly name mapping
    # Type 1x = RGB, 2x = VIDEO, 3x = DIGITAL, 4x = STORAGE, 5x = NETWORK
    INPUT_MAP = {
        # RGB / VGA
        "rgb1": "11",
        "rgb2": "12",
        "rgb3": "13",
        "vga1": "11",
        "vga2": "12",
        # Video (composite, S-Video)
        "video1": "21",
        "video2": "22",
        "video3": "23",
        "composite": "21",
        "svideo": "22",
        # Digital (HDMI, DVI)
        "digital1": "31",
        "digital2": "32",
        "digital3": "33",
        "hdmi1": "31",
        "hdmi2": "32",
        "hdmi3": "33",
        "dvi": "31",
        # Storage (USB, internal)
        "storage1": "41",
        "storage2": "42",
        "usb": "41",
        # Network
        "network": "51",
        "network1": "51",
        "network2": "52",
    }

    # Reverse mapping: PJLink code -> canonical friendly name
    INPUT_REVERSE = {
        "11": "rgb1",
        "12": "rgb2",
        "13": "rgb3",
        "14": "rgb4",
        "15": "rgb5",
        "16": "rgb6",
        "17": "rgb7",
        "18": "rgb8",
        "19": "rgb9",
        "21": "video1",
        "22": "video2",
        "23": "video3",
        "24": "video4",
        "25": "video5",
        "26": "video6",
        "27": "video7",
        "28": "video8",
        "29": "video9",
        "31": "digital1",
        "32": "digital2",
        "33": "digital3",
        "34": "digital4",
        "35": "digital5",
        "36": "digital6",
        "37": "digital7",
        "38": "digital8",
        "39": "digital9",
        "41": "storage1",
        "42": "storage2",
        "43": "storage3",
        "44": "storage4",
        "45": "storage5",
        "46": "storage6",
        "47": "storage7",
        "48": "storage8",
        "49": "storage9",
        "51": "network1",
        "52": "network2",
        "53": "network3",
        "54": "network4",
        "55": "network5",
        "56": "network6",
        "57": "network7",
        "58": "network8",
        "59": "network9",
    }

    # Every word Set Input takes: each name the Input reading reports, then
    # the aliases (hdmi1, vga1, usb...), which win where they overlap.
    INPUT_BY_NAME = {
        **{name: code for code, name in INPUT_REVERSE.items()},
        **INPUT_MAP,
    }

    # PJLink power state mapping
    POWER_MAP = {"0": "off", "1": "on", "2": "cooling", "3": "warming"}

    # ERST position names and level codes
    ERROR_POSITIONS = ["fan", "lamp", "temp", "cover", "filter", "other"]
    ERROR_LEVELS = {"0": "ok", "1": "warning", "2": "error"}

    HEALTH_INTERVAL_S = 18
    HEALTH_TIMEOUT_S = 7
    HEALTH_MAX_FAILURES = 2
    HEALTH_FAULT_MESSAGE = "The projector stopped answering PJLink commands."

    def __init__(self, device_id: str, config: dict[str, Any], state, events):
        super().__init__(device_id, config, state, events)
        self._wire = asyncio.Lock()
        self._sync = asyncio.Lock()
        self._greeting = asyncio.Event()
        self._challenge = ""
        self._auth_prefix = ""
        self._auth_failed = False
        self._session_up = False
        self._pending = None
        self._transition_task = None
        self._notice_task = None
        self._notices = set()
        self._class2 = False
        self._unsupported = set()
        self._terminals = {}
        self._active = ""
        self._needs_info = True

    async def _pre_connect(self):
        self._greeting.clear()
        self._challenge = ""
        self._auth_prefix = ""
        self._auth_failed = False
        self._session_up = False
        self._reset_class()

    def _reset_class(self):
        self._class2 = False
        self._unsupported.clear()
        self.DRIVER_INFO = type(self).DRIVER_INFO
        self._terminals.clear()
        self._active = ""
        self._needs_info = True
        self.set_states(dict.fromkeys(_CLASS2_KEYS))
        self.set_states(
            {
                "pjlink_class": None,
                "input_name": None,
                "input": None,
                "available_inputs": "",
                "input_options": "[]",
            }
        )

    async def _post_connect(self):
        await self._wait_greeting()
        password = self.config.get("password", "")
        if self.config.get("authentication") == "SHA-256" or len(self._challenge) == 32:
            await self._secure_login(password)
        elif self._challenge:
            if not password:
                raise ConnectionFaultError(_NO_PASSWORD_MESSAGE, code="auth_failed")
            self._auth_prefix = hashlib.md5(
                (self._challenge + password).encode("ascii")
            ).hexdigest()
        # The first answer verifies the login before we start the listener.
        await self._read_class()

    async def _wait_greeting(self):
        try:
            await asyncio.wait_for(self._greeting.wait(), 5)
        except TimeoutError as exc:
            raise ConnectionError(
                "No PJLink greeting. Check the address and TCP port."
            ) from exc
        if self._auth_failed:
            raise ConnectionFaultError(_REFUSED_MESSAGE, code="auth_failed")

    async def _secure_login(self, password):
        if not password:
            raise ConnectionFaultError(_NO_PASSWORD_MESSAGE, code="auth_failed")
        if len(self._challenge) == 8:
            self._greeting.clear()
            await self.transport.send(b"PJLINK 2\r")
            await self._wait_greeting()
        if len(self._challenge) != 32:
            raise ConnectionFaultError(
                "The projector did not offer SHA-256. Check its PJLink security setting.",
                code="invalid_config",
            )
        self._auth_prefix = _sha256_prefix(
            self._challenge, secrets.token_hex(16), password
        )

    async def _initial_sync(self):
        async with self._sync:
            await self._identity()
            await self._status()
            self._session_up = True
            if self.get_state("power") in ("warming", "cooling"):
                self._watch_power()

    async def _close_session(self):
        self._session_up = False
        self._fail_pending(ConnectionError("PJLink disconnected."))
        tasks = [
            t
            for t in (self._transition_task, self._notice_task)
            if t and t is not asyncio.current_task()
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._transition_task = self._notice_task = None
        self._notices.clear()
        self._challenge = self._auth_prefix = ""
        self._auth_failed = False

    def _fail_pending(self, error):
        if self._pending and not self._pending[1].done():
            self._pending[1].set_exception(error)

    def _on_refused(self):
        if self._auth_failed:
            return
        self._auth_failed = True
        self._greeting.set()
        self._fail_pending(ConnectionFaultError(_REFUSED_MESSAGE, code="auth_failed"))
        if self._session_up and self._connected:
            self._force_disconnect("auth_failed", _REFUSED_MESSAGE)

    async def on_data_received(self, data: bytes):
        # The transport frames the stream on CR. UDP is a separate channel
        # and must never satisfy a pending TCP request.
        line = data.decode("utf-8", "replace").strip("\r\n")
        if line == "PJLINK ERRA":
            self._on_refused()
        elif line == "PJLINK 0":
            self._challenge = ""
            self._greeting.set()
        elif match := re.fullmatch(
            r"PJLINK 1 ([0-9a-fA-F]{8})|PJLINK 2 ([0-9a-fA-F]{32})", line
        ):
            self._challenge = match[1] or match[2]
            self._greeting.set()
        elif self._pending:
            self._reply(line)

    def _reply(self, line):
        expected, future = self._pending
        if future.done():
            return
        if self._auth_prefix:
            line = line.removeprefix(self._auth_prefix)
        tag, sep, value = line.partition("=")
        if sep and tag.upper() == expected:
            future.set_result(value.strip())

    def _require_session(self):
        if self._auth_failed:
            raise ConnectionFaultError(_REFUSED_MESSAGE, code="auth_failed")
        if not self.transport or not self.transport.connected:
            raise ConnectionError("The projector is disconnected.")

    async def _request(self, tag, param="?"):
        # INNM replies don't echo the input code. Only one command may be
        # outstanding, including polling, the watchdog and power transitions.
        async with self._wire:
            self._require_session()
            future = asyncio.get_running_loop().create_future()
            self._pending = tag, future
            try:
                await self.transport.send(
                    f"{self._auth_prefix}{tag} {param}\r".encode("ascii")
                )
                return await asyncio.wait_for(future, 3.0)
            except TimeoutError as exc:
                # A late answer must not become the next terminal's name.
                message = (
                    f"No response to PJLink {tag}. Check the projector and network."
                )
                if self._session_up:
                    self._force_disconnect("no_response", message)
                raise ConnectionError(message) from exc
            finally:
                self._pending = None
                future.cancel()

    async def _liveness_probe(self):
        await self._read_power()

    async def _read_class(self):
        answer = await self._request("%1CLSS")
        if answer not in ("1", "2"):
            self._offer_controls()
            return
        if self._class2 and answer == "1":
            await self._stop_push()
            self._reset_class()
        self._class2 = answer == "2"
        self.set_state("pjlink_class", answer)
        self._offer_controls()

    def _offer_controls(self):
        # Narrow only this connected instance. A saved action still gets
        # an explicit refusal if the projector cannot perform it.
        hidden = set()
        if not self._class2 or "%2FREZ" in self._unsupported:
            hidden.update(("freeze", "unfreeze"))
        for name, (tag, _) in _STEPS.items():
            if not self._class2 or "%2" + tag in self._unsupported:
                hidden.add(name)
        base = type(self).DRIVER_INFO
        self.DRIVER_INFO = {
            **base,
            "commands": {k: v for k, v in base["commands"].items() if k not in hidden},
            "actions": [a for a in base["actions"] if a["id"] not in hidden],
        }

    async def _query(self, tag, param="?"):
        if tag in self._unsupported:
            return None
        value = await self._request(tag, param)
        self._capability(tag, value)
        if tag == "%2INNM" and value == "ERR3":
            # Some projectors list terminals in standby before names are ready.
            self._needs_info = True
        if value in _ERRORS:
            if value == "ERR4":
                log.warning(f"[{self.device_id}] PJLink {tag} reported a device fault.")
            return None
        return value

    def _capability(self, tag, value):
        if value == "ERR1":
            self._unsupported.add(tag)
            self._offer_controls()
        key = _SUPPORT.get(tag[2:])
        if value in ("ERR2", "ERR3", "ERR4"):
            return
        if key:
            self.set_state(key, value != "ERR1")

    async def _write(self, tag, param):
        label = tag[2:]
        if tag in self._unsupported:
            raise CommandRefusedError(f"{label}: {_ERRORS['ERR1']}")
        result = await self._request(tag, param)
        self._capability(tag, result)
        if result != "OK":
            reason = _ERRORS.get(result, "Unexpected projector response.")
            raise CommandRefusedError(f"{label}: {reason}")

    async def _identity(self):
        for code in ("NAME", "INF1", "INF2", "INFO"):
            value = await self._query("%1" + code)
            self.set_state(_INFO[code], value)
        await self._inventory()

    async def _inventory(self):
        self._needs_info = not self.get_state("pjlink_class")
        await self._read_terminals()
        if self._class2:
            for code in _CLASS2_STATIC:
                tag = "%2" + code
                value = await self._query(tag)
                if value is None and tag not in self._unsupported:
                    self._needs_info = True
                if code == "RRES":
                    self.set_state("recommended_resolution", self._resolution(value))
                else:
                    self.set_state(_INFO[code], value or None)

    def _input_tag(self, code):
        if self._class2 and "%2" + code not in self._unsupported:
            return "%2" + code
        return "%1" + code

    async def _input_query(self, code):
        tag = self._input_tag(code)
        result = await self._query(tag)
        if tag.startswith("%2") and tag in self._unsupported:
            return await self._query("%1" + code)
        return result

    async def _read_terminals(self):
        value = await self._input_query("INST")
        if value is None:
            self._needs_info = True
            return
        codes = dict.fromkeys(c for c in value.split() if _is_input_code(c))
        labels = {}
        for code in list(codes)[:50]:
            label = None
            if self._class2:
                label = await self._query("%2INNM", "?" + code)
            labels[code] = label or ""
        self._terminals = labels
        self._publish_inputs()

    def _publish_inputs(self):
        options = []
        names = []
        for code, label in self._terminals.items():
            name = self._input_word(code)
            names.append(name)
            if label:
                options.append({"value": name, "label": f"{label} ({name})"})
            elif self._class2:
                options.append({"value": name, "label": name})
            else:
                options.append(name)
        self.set_states(
            {
                "available_inputs": ", ".join(names),
                "input_options": json.dumps(options, ensure_ascii=False),
            }
        )
        if self._active:
            self._input_reading(self._active)

    def _input_word(self, code):
        return self.INPUT_REVERSE.get(code, f"input_{code}")

    def _input_reading(self, code):
        if not code or not _is_input_code(code):
            return
        self._active = code
        name = self._input_word(code)
        self.set_states(
            {"input": name, "input_name": self._terminals.get(code) or name}
        )

    def _input_code(self, name):
        word = str(name).strip()
        if word.lower().startswith("input_"):
            return word[6:].upper()
        if word.lower() in self.INPUT_BY_NAME:
            return self.INPUT_BY_NAME[word.lower()]
        if _is_input_code(word.upper()):
            return word.upper()
        matches = [
            code
            for code, label in self._terminals.items()
            if label
            and word.casefold()
            in (label.casefold(), f"{label} ({self._input_word(code)})".casefold())
        ]
        return matches[0] if len(matches) == 1 else ""

    async def _read_power(self):
        raw = await self._query("%1POWR")
        power = self.POWER_MAP.get(raw)
        if power:
            self.set_state("power", power)
            if power != "on":
                self.set_states(
                    {"freeze": None, "signal_status": None, "input_resolution": None}
                )
        return power

    @staticmethod
    def _resolution(value):
        return value if value and re.fullmatch(r"[0-9]+x[0-9]+", value) else None

    async def _signal(self):
        value = await self._query("%2IRES")
        size = self._resolution(value)
        status = {"-": "No signal", "*": "Unknown signal"}.get(value)
        self.set_states(
            {"input_resolution": size, "signal_status": "Present" if size else status}
        )

    async def _read_freeze(self):
        value = await self._query("%2FREZ")
        self.set_state("freeze", {"0": False, "1": True}.get(value))

    async def _read_mute(self):
        value = await self._query("%1AVMT")
        if value in ("10", "20"):
            self.set_state("mute_video" if value == "10" else "mute_audio", False)
        elif value in ("11", "21", "30", "31"):
            self.set_states(
                {
                    "mute_video": value in ("11", "31"),
                    "mute_audio": value in ("21", "31"),
                }
            )

    def _lamps(self, value):
        fields = (value or "").split()
        if len(fields) not in range(2, 17, 2):
            return
        if any(not re.fullmatch("[0-9]{1,6}", v) for v in fields[::2]):
            return
        hours = list(map(int, fields[::2]))
        readings = {f"lamp{i}_hours": h for i, h in enumerate(hours, 1)}
        self.set_states(dict(readings, lamp_hours=hours[0], lamp_count=len(hours)))

    def _errors(self, value):
        if not value or not re.fullmatch("[012]{6}", value):
            return
        issues = []
        readings = {}
        for name, digit in zip(self.ERROR_POSITIONS, value):
            level = self.ERROR_LEVELS[digit]
            readings["error_" + name] = level
            if level != "ok":
                issues.append(f"{name}:{level}")
        readings["error_status"] = ", ".join(issues) or "ok"
        self.set_states(readings)

    async def _picture(self):
        self._input_reading(await self._input_query("INPT"))
        await self._read_mute()
        if self._class2:
            await self._signal()
            await self._read_freeze()

    async def _status(self):
        power = await self._read_power()
        if power == "on":
            if self._needs_info:
                await self._retry_inventory()
            await self._picture()
        self._lamps(await self._query("%1LAMP"))
        self._errors(await self._query("%1ERST"))
        if self._class2:
            hours = await self._query("%2FILT")
            self.set_state(
                "filter_hours",
                int(hours) if hours and re.fullmatch("[0-9]{1,5}", hours) else None,
            )

    async def _retry_inventory(self):
        if not self.get_state("pjlink_class"):
            await self._read_class()
            if self._class2:
                await self._start_push()
        await self._inventory()

    async def poll(self):
        async with self._sync:
            try:
                await self._status()
            except ConnectionFaultError:
                # A password refusal already ended this session.
                if not self._auth_failed:
                    raise

    def _spawn(self, coro):
        return getattr(self, "spawn_task", asyncio.create_task)(coro)

    def _watch_power(self):
        if not self._transition_task or self._transition_task.done():
            self._transition_task = self._spawn(self._transition())

    async def _transition(self):
        # The UDP power bit includes warming and cooling. Always use the
        # four-state TCP reply before declaring it ready for a source.
        for _ in range(30):
            await asyncio.sleep(2)
            try:
                async with self._sync:
                    power = await self._read_power()
                    if power == "on":
                        if self._needs_info:
                            await self._retry_inventory()
                        await self._picture()
                    if power in ("on", "off"):
                        return
            except OSError:
                return

    async def _start_push(self):
        if not self._class2 or not self.config.get("notifications", False):
            return
        if hasattr(self, "_start_push_udp_listener"):
            await super()._start_push()

    async def _handle_push_datagram(self, data, source):
        if not self._class2 or not self._session_up:
            return
        for frame in data.split(b"\r"):
            text = frame.decode("ascii", "replace").strip()
            if match := re.fullmatch(r"%2([A-Z]{4})=(.+)", text):
                self._notice(match[1], match[2])

    def _notice(self, code, value):
        if code == "ERST":
            self._errors(value)
        elif code == "INPT" and _is_input_code(value):
            self._input_reading(value)
            self._queue_notice("input")
        elif code == "POWR" and value in ("0", "1"):
            self._queue_notice("power")
        elif code == "LKUP" and re.fullmatch(
            r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", value
        ):
            self.set_state("notification_mac", value.upper())
            self._queue_notice("link")

    def _queue_notice(self, kind):
        self._notices.add(kind)
        if not self._notice_task or self._notice_task.done():
            self._notice_task = self._spawn(self._refresh_notices())

    async def _refresh_notices(self):
        while self._notices and self._session_up:
            await asyncio.sleep(0.1)
            try:
                async with self._sync:
                    changes, self._notices = self._notices, set()
                    if "link" in changes:
                        await self._identity()
                    if changes == {"input"}:
                        await self._signal()
                    else:
                        await self._status()
                        self._watch_power()
            except OSError:
                return

    async def _set_power(self, on):
        await self._write("%1POWR", "1" if on else "0")
        power = await self._read_power()
        if power != ("on" if on else "off"):
            self._watch_power()
        elif on:
            if self._needs_info:
                await self._retry_inventory()
            await self._picture()

    async def _set_input(self, name):
        code = self._input_code(name)
        tag = self._input_tag("INPT")
        if not _is_input_code(code):
            raise CommandRefusedError(
                "Select an available input or enter its PJLink code."
            )
        if tag == "%1INPT" and not re.fullmatch("[1-5][1-9]", code):
            raise CommandRefusedError(
                "This input needs PJLink Class 2 input switching."
            )
        await self._write(tag, code)
        actual = await self._input_query("INPT")
        self._input_reading(actual)
        if actual != code:
            # Switchers may acknowledge before the new source locks. Check
            # the picture again once even if periodic polling is disabled.
            self._watch_power()
        if self._class2:
            await self._signal()

    async def _extra_control(self, command):
        if not self._class2:
            raise CommandRefusedError(
                "This control requires a PJLink Class 2 projector."
            )
        if command in _STEPS:
            code, param = _STEPS[command]
            return await self._write("%2" + code, param)
        await self._write("%2FREZ", "1" if command == "freeze" else "0")
        await self._read_freeze()

    async def _read_info(self):
        self._unsupported.clear()
        self.set_states(dict.fromkeys(_SUPPORT.values()))
        was_class2 = self._class2
        await self._read_class()
        if self._class2 and not was_class2:
            await self._start_push()
        await self._identity()
        await self._status()

    async def send_command(self, command: str, params: dict[str, Any] | None = None):
        params = params or {}
        async with self._sync:
            if command in _MUTES:
                await self._write("%1AVMT", _MUTES[command])
                return await self._read_mute()
            if command in _STEPS.keys() | {"freeze", "unfreeze"}:
                return await self._extra_control(command)
            if command == "set_input":
                return await self._set_input(params.get("input", ""))
            if command in ("power_on", "power_off"):
                return await self._set_power(command == "power_on")
            read = {"read_info": self._read_info, "refresh": self._status}.get(command)
            if not read:
                raise CommandRefusedError("Unknown PJLink command.")
            return await read()

"""
OpenAVC PJLink Class 1 Driver.

Controls any PJLink Class 1 compatible projector (Epson, NEC, Panasonic,
Sony, Hitachi, Christie, and many others).

Protocol spec: https://pjlink.jbmia.or.jp/english/
TCP-based text protocol on port 4352.
Command format: %1<CMD> <param>\r
Response format: %1<CMD>=<response>\r

Features:
- Power on/off with warming/cooling state tracking
- Input selection with auto-discovery (INST)
- Video/audio mute control
- Lamp hours monitoring (multi-lamp)
- Error status monitoring (fan, lamp, temp, cover, filter, other)
- PJLink authentication (MD5 challenge-response)
- Device info queries (manufacturer, product, name, class)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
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
_NO_PASSWORD_MESSAGE = (
    "The projector requires a PJLink password and none is entered."
)


def _is_input_code(code: str) -> bool:
    """A PJLink input code: a type digit and an index (1-9, or A-Z on a
    Class 2 projector)."""
    return len(code) == 2 and code[0].isdigit() and code[1].isalnum()


class PJLinkDriver(BaseDriver):
    """PJLink Class 1 projector control driver."""

    DRIVER_INFO = {
        "id": "pjlink_class1",
        "name": "PJLink Class 1 Projector",
        "manufacturer": "Generic",
        "category": "projector",
        "version": "2.7.0",
        # The connection lifecycle hooks this driver overrides landed in 0.24.0.
        "min_platform_version": "0.25.0",
        "author": "OpenAVC",
        "description": "Controls any PJLink Class 1 compatible projector.",
        "source_url": "https://pjlink.jbmia.or.jp/english/",
        "tags": ["pjlink", "projector", "generic"],
        "verified": True,
        "simulated": True,
        "protocols": ["pjlink"],
        "ports": [4352],
        "transport": "tcp",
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
                "models": [
                    "EH-QS100 Series",
                    "EH-QL3000 / EH-QL7000",
                    "EH-QB1000",
                    "EB-PQ Series (PQ2000, PQ2200)",
                    "EB-L Series (L730G)",
                    "CB-PQ Series",
                ],
                "confidence": "full",
                "notes": (
                    "JBMIA-registered as Class 2. Modern Epson commercial laser/lamp "
                    "models. The dedicated `epson_escvp` driver covers more (ESC/VP "
                    "command set, faster, brand-specific picture modes)."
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
                "confidence": "full",
                "notes": (
                    "JBMIA-registered as Class 2. Optoma commercial / professional "
                    "install projectors."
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
                "confidence": "full",
                "notes": (
                    "JBMIA-registered as Class 2. Fujifilm folded-light-path "
                    "ultra-short-throw commercial projectors."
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
                "Universal projector control via the PJLink Class 1 standard. "
                "Works with 100+ models from Epson, NEC, Panasonic, Sony, Christie, "
                "Hitachi, BenQ, Optoma, Canon, Barco, Fujifilm, and Vivitek. Where "
                "a brand has its own dedicated driver in the catalog (Panasonic PT, "
                "Sharp NEC, Sony VPL, Epson ES/VP, Barco Pulse), prefer that driver "
                "— it generally exposes more capability than PJLink's universal "
                "subset."
            ),
            "setup": (
                "1. Enable network control on the projector (varies by manufacturer)\n"
                "2. Assign a static IP address to the projector\n"
                "3. If authentication is enabled, set the PJLink password\n"
                "4. Default port is 4352 (PJLink standard)"
            ),
        },
        "default_config": {
            "host": "",
            "port": 4352,
            "password": "",
            "poll_interval": 15,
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
            "poll_interval": {
                "type": "integer",
                "default": 15,
                "min": 0,
                "label": "Poll Interval (sec)",
            },
        },
        "state_variables": {
            "power": {
                "type": "enum",
                "values": ["off", "on", "warming", "cooling"],
                "label": "Power State",
            },
            "input": {
                "type": "string",
                "label": "Input",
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
            "mute_video": {"type": "boolean", "label": "Video Mute"},
            "mute_audio": {"type": "boolean", "label": "Audio Mute"},
            "lamp_hours": {"type": "integer", "label": "Lamp Hours"},
            "lamp_count": {"type": "integer", "label": "Number of Lamps"},
            # Per-lamp hours. PJLink's LAMP reply carries up to 8 lamp/hour
            # pairs, and the parser writes one key per pair, so all eight are
            # declared even though most projectors report one. lamp_hours
            # above stays the first lamp's hours, which is what it has always
            # been. A single-lamp projector leaves lamp2..8 at 0.
            "lamp1_hours": {"type": "integer", "label": "Lamp 1 Hours"},
            "lamp2_hours": {"type": "integer", "label": "Lamp 2 Hours"},
            "lamp3_hours": {"type": "integer", "label": "Lamp 3 Hours"},
            "lamp4_hours": {"type": "integer", "label": "Lamp 4 Hours"},
            "lamp5_hours": {"type": "integer", "label": "Lamp 5 Hours"},
            "lamp6_hours": {"type": "integer", "label": "Lamp 6 Hours"},
            "lamp7_hours": {"type": "integer", "label": "Lamp 7 Hours"},
            "lamp8_hours": {"type": "integer", "label": "Lamp 8 Hours"},
            "error_status": {
                "type": "string",
                "label": "Error Status",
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
            "projector_name": {"type": "string", "label": "Projector Name"},
            "manufacturer": {"type": "string", "label": "Manufacturer"},
            "product_name": {"type": "string", "label": "Product Name"},
            "pjlink_class": {"type": "string", "label": "PJLink Class"},
        },
        "commands": {
            "power_on": {
                "label": "Power On",
                "params": {},
                "help": "Turn on the projector. Enters warming state for 30-60 seconds.",
            },
            "power_off": {
                "label": "Power Off",
                "params": {},
                "help": "Turn off the projector. Enters cooling state before fully powering down.",
            },
            "set_input": {
                "label": "Set Input",
                "params": {
                    "input": {
                        "type": "string",
                        "required": True,
                        "options_state": "input_options",
                        "help": (
                            "Input source name (e.g. digital1, hdmi1, rgb2) "
                            "or PJLink code (e.g. 31, 11). The dropdown lists "
                            "the inputs the projector reported via INST, by "
                            "the names the Input reading uses; you can still "
                            "type any value."
                        ),
                    }
                },
                "help": "Switch the projector's active input source.",
            },
            "mute_video": {
                "label": "Video Mute On",
                "params": {},
                "help": "Blank the projected image (lamp stays on).",
            },
            "unmute_video": {
                "label": "Video Mute Off",
                "params": {},
                "help": "Restore the projected image.",
            },
            "mute_audio": {
                "label": "Audio Mute On",
                "params": {},
                "help": "Mute the projector's built-in speaker.",
            },
            "unmute_audio": {
                "label": "Audio Mute Off",
                "params": {},
                "help": "Unmute the projector's built-in speaker.",
            },
            "mute_all": {
                "label": "AV Mute On",
                "params": {},
                "help": "Mute both audio and video.",
            },
            "unmute_all": {
                "label": "AV Mute Off",
                "params": {},
                "help": "Unmute both audio and video.",
            },
            "refresh": {
                "label": "Refresh Status",
                "params": {},
                "help": "Query all status from the projector immediately.",
            },
        },
        # High-use one-tap controls. (No device_settings: PJLink Class 1 exposes
        # only operational commands + read-only status — there is no persisted,
        # device-reported writable value to model as a setting.)
        "quick_actions": [
            "power_on", "power_off", "mute_video", "unmute_video",
        ],
    }

    # PJLink input code -> friendly name mapping
    # Type 1x = RGB, 2x = VIDEO, 3x = DIGITAL, 4x = STORAGE, 5x = NETWORK
    INPUT_MAP = {
        # RGB / VGA
        "rgb1": "11", "rgb2": "12", "rgb3": "13",
        "vga1": "11", "vga2": "12",
        # Video (composite, S-Video)
        "video1": "21", "video2": "22", "video3": "23",
        "composite": "21", "svideo": "22",
        # Digital (HDMI, DVI)
        "digital1": "31", "digital2": "32", "digital3": "33",
        "hdmi1": "31", "hdmi2": "32", "hdmi3": "33",
        "dvi": "31",
        # Storage (USB, internal)
        "storage1": "41", "storage2": "42",
        "usb": "41",
        # Network
        "network": "51", "network1": "51", "network2": "52",
    }

    # Reverse mapping: PJLink code -> canonical friendly name
    INPUT_REVERSE = {
        "11": "rgb1", "12": "rgb2", "13": "rgb3",
        "14": "rgb4", "15": "rgb5", "16": "rgb6",
        "17": "rgb7", "18": "rgb8", "19": "rgb9",
        "21": "video1", "22": "video2", "23": "video3",
        "24": "video4", "25": "video5", "26": "video6",
        "27": "video7", "28": "video8", "29": "video9",
        "31": "digital1", "32": "digital2", "33": "digital3",
        "34": "digital4", "35": "digital5", "36": "digital6",
        "37": "digital7", "38": "digital8", "39": "digital9",
        "41": "storage1", "42": "storage2", "43": "storage3",
        "44": "storage4", "45": "storage5", "46": "storage6",
        "47": "storage7", "48": "storage8", "49": "storage9",
        "51": "network1", "52": "network2", "53": "network3",
        "54": "network4", "55": "network5", "56": "network6",
        "57": "network7", "58": "network8", "59": "network9",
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

    def __init__(
        self,
        device_id: str,
        config: dict[str, Any],
        state,
        events,
    ):
        self._auth_prefix = ""
        self._greeting_event = asyncio.Event()
        # Auth verdict: PJLink verifies the MD5 digest on the FIRST command,
        # not at the greeting, so connect() sends a probe and waits for the
        # projector to accept it (a %1 reply) or reject it ("PJLINK ERRA").
        self._auth_required = False
        self._auth_failed = False
        self._auth_verdict = asyncio.Event()
        # True once connect() has finished its initial sync; until then a
        # refusal is raised from the connect stage that met it.
        self._session_up = False
        self._transition_task: asyncio.Task | None = None
        super().__init__(device_id, config, state, events)

    async def _pre_connect(self) -> None:
        # Arm the greeting capture before the transport exists — the
        # projector speaks first (PJLINK 0 / PJLINK 1 <random>) and
        # _handle_greeting_line resolves the event from on_data.
        self._greeting_event.clear()
        self._auth_verdict.clear()
        self._auth_prefix = ""
        self._auth_required = False
        self._auth_failed = False
        self._session_up = False

    async def _post_connect(self) -> None:
        # Wait for PJLink greeting (with timeout)
        try:
            await asyncio.wait_for(self._greeting_event.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            log.warning(
                f"[{self.device_id}] No PJLink greeting received, proceeding without auth"
            )

        # PJLink checks auth on the first command, not at the greeting. When the
        # projector requested auth, send a probe and wait for the verdict so a
        # bad password fails the connect as auth_failed instead of staying
        # "connected" while every command is rejected. (No auth requested ->
        # skip; this path is unchanged.)
        if self._auth_required:
            if not self.config.get("password", ""):
                # A projector greets "PJLINK 1" only when it has a password
                # saved (spec 5.2), so a blank one cannot pass: send nothing.
                raise ConnectionFaultError(_NO_PASSWORD_MESSAGE, code="auth_failed")
            try:
                await self._send_pjlink("%1POWR ?")
                await asyncio.wait_for(self._auth_verdict.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                log.warning(
                    f"[{self.device_id}] No PJLink auth verdict within 5s; "
                    "proceeding"
                )
            except ConnectionError:
                pass
            if self._auth_failed:
                raise ConnectionFaultError(_REFUSED_MESSAGE, code="auth_failed")

    async def _initial_sync(self) -> None:
        # Query device info (name, manufacturer, product, class, available inputs)
        await self._query_device_info()
        if self._auth_failed:
            # Refused while connect() was still running: fail the connect
            # here, so the platform's own teardown runs once.
            raise ConnectionFaultError(_REFUSED_MESSAGE, code="auth_failed")
        self._session_up = True

    async def _close_session(self) -> None:
        # Runs on every teardown path: stop the power-transition monitor and
        # disarm the auth state so a reconnect waits for a fresh greeting.
        if self._transition_task and not self._transition_task.done():
            self._transition_task.cancel()
            try:
                await self._transition_task
            except asyncio.CancelledError:
                pass
        self._transition_task = None
        self._auth_prefix = ""
        self._auth_required = False
        self._auth_failed = False
        self._session_up = False

    # --- Internal helpers ---

    async def _send_pjlink(self, cmd: str) -> None:
        """Send a PJLink command with optional auth prefix."""
        if self._auth_failed:
            # The projector refused this connection's digest and ignores
            # everything after it (spec 5.1 step 5): send nothing more.
            raise ConnectionFaultError(_REFUSED_MESSAGE, code="auth_failed")
        if not self.transport or not self.transport.connected:
            raise ConnectionError(f"[{self.device_id}] Not connected")
        full_cmd = f"{self._auth_prefix}{cmd}\r"
        await self.transport.send(full_cmd.encode("ascii"))

    async def _query_device_info(self) -> None:
        """Query manufacturer, product, name, class, and available inputs."""
        try:
            for cmd in ["%1NAME ?", "%1INF1 ?", "%1INF2 ?", "%1CLSS ?", "%1INST ?"]:
                await self._send_pjlink(cmd)
                await asyncio.sleep(0.2)
        except ConnectionError:
            log.warning(f"[{self.device_id}] Failed to query device info")

    def _start_transition_monitor(self) -> None:
        """Start fast polling during power transitions to track warming/cooling."""
        if self._transition_task and not self._transition_task.done():
            self._transition_task.cancel()

        async def _monitor():
            try:
                # Poll power every 2 seconds for up to 60 seconds
                for _ in range(30):
                    await asyncio.sleep(2.0)
                    power = self.get_state("power")
                    if power in ("on", "off"):
                        log.info(
                            f"[{self.device_id}] Power transition complete: {power}"
                        )
                        return
                    await self._send_pjlink("%1POWR ?")
                log.warning(
                    f"[{self.device_id}] Power transition monitor timed out"
                )
            except (asyncio.CancelledError, ConnectionError):
                pass

        self._transition_task = asyncio.create_task(_monitor())

    # --- Command interface ---

    async def send_command(
        self, command: str, params: dict[str, Any] | None = None
    ) -> Any:
        """Send a named command to the projector."""
        params = params or {}

        match command:
            case "power_on":
                self.set_state("power", "warming")
                await self._send_pjlink("%1POWR 1")
                await asyncio.sleep(0.1)
                await self._send_pjlink("%1POWR ?")
                self._start_transition_monitor()
            case "power_off":
                self.set_state("power", "cooling")
                await self._send_pjlink("%1POWR 0")
                await asyncio.sleep(0.1)
                await self._send_pjlink("%1POWR ?")
                self._start_transition_monitor()
            case "set_input":
                input_name = params.get("input", "")
                input_code = self._input_code(input_name)
                if _is_input_code(input_code):
                    await self._send_pjlink(f"%1INPT {input_code}")
                else:
                    # Nothing goes out, so the command must not read as sent.
                    raise CommandRefusedError(
                        f"'{input_name}' is not an input this projector knows. Use an "
                        f"input name such as hdmi1, or its two-digit PJLink code."
                    )
            case "mute_video":
                await self._send_pjlink("%1AVMT 11")
            case "unmute_video":
                await self._send_pjlink("%1AVMT 10")
            case "mute_audio":
                await self._send_pjlink("%1AVMT 21")
            case "unmute_audio":
                await self._send_pjlink("%1AVMT 20")
            case "mute_all":
                await self._send_pjlink("%1AVMT 31")
            case "unmute_all":
                await self._send_pjlink("%1AVMT 30")
            case "refresh":
                await self.poll()
            case _:
                log.warning(f"[{self.device_id}] Unknown command: {command}")

    # --- Data parsing ---

    async def on_data_received(self, data: bytes) -> None:
        """Parse PJLink responses and update state."""
        response = data.decode("ascii", errors="ignore").strip()

        # Handle PJLink greeting. "PJLINK ERRA" (the auth-rejected reply) also
        # begins with "PJLINK", so intercept it here BEFORE the greeting parser
        # — otherwise it's misread as a no-auth greeting and the auth failure is
        # swallowed (the device would stay "connected" while every command is
        # rejected).
        if response.startswith("PJLINK"):
            if response == "PJLINK ERRA":
                self._on_refused()
                return
            self._parse_greeting(response)
            return

        # Any non-greeting reply means the projector accepted our (authed)
        # command — the auth verdict is success.
        if not self._auth_verdict.is_set():
            self._auth_verdict.set()

        # Log OK acknowledgements
        if response.endswith("=OK"):
            log.info(f"[{self.device_id}] Response: {response}")
            return

        # Handle error responses with context
        if "=ERR" in response:
            self._handle_error_response(response)
            return

        # Find the %1 prefix (may be preceded by auth hash)
        pj_idx = response.find("%1")
        if pj_idx == -1 or "=" not in response[pj_idx:]:
            return

        # Parse: %1CODE=value
        after_prefix = response[pj_idx + 2:]
        code_part, value = after_prefix.split("=", 1)

        if code_part == "POWR":
            power_state = self.POWER_MAP.get(value, "unknown")
            old_power = self.get_state("power")
            self.set_state("power", power_state)
            if power_state != old_power:
                log.info(f"[{self.device_id}] Power: {power_state}")

        elif code_part == "INPT":
            input_name = self.INPUT_REVERSE.get(value, f"input_{value}")
            old_input = self.get_state("input")
            self.set_state("input", input_name)
            if input_name != old_input:
                log.info(f"[{self.device_id}] Input: {input_name}")

        elif code_part == "AVMT":
            if value in ("11", "31"):
                self.set_state("mute_video", True)
            elif value in ("10", "30"):
                self.set_state("mute_video", False)
            if value in ("21", "31"):
                self.set_state("mute_audio", True)
            elif value in ("20", "30"):
                self.set_state("mute_audio", False)

        elif code_part == "LAMP":
            # Format: "hours1 on1 hours2 on2 ..." (multi-lamp support)
            parts = value.split()
            if len(parts) >= 2:
                try:
                    self.set_state("lamp_hours", int(parts[0]))
                    lamp_count = len(parts) // 2
                    self.set_state("lamp_count", lamp_count)
                    # Bounded by the eight lamp{n}_hours variables declared in
                    # DRIVER_INFO — PJLink itself caps the reply at 8 pairs, and
                    # a longer one from a non-conforming projector must not
                    # write a state key nothing declares.
                    for i in range(min(lamp_count, 8)):
                        hours = int(parts[i * 2])
                        self.set_state(f"lamp{i + 1}_hours", hours)
                except (ValueError, IndexError):
                    pass

        elif code_part == "ERST":
            self._parse_error_status(value)

        elif code_part == "NAME":
            self.set_state("projector_name", value)
            log.info(f"[{self.device_id}] Projector name: {value}")

        elif code_part == "INF1":
            self.set_state("manufacturer", value)
            log.info(f"[{self.device_id}] Manufacturer: {value}")

        elif code_part == "INF2":
            self.set_state("product_name", value)
            log.info(f"[{self.device_id}] Product: {value}")

        elif code_part == "CLSS":
            self.set_state("pjlink_class", value)
            log.info(f"[{self.device_id}] PJLink Class: {value}")

        elif code_part == "INST":
            self._parse_available_inputs(value)

    def _on_refused(self) -> None:
        """The projector answered PJLINK ERRA: the password was refused.

        While connecting, _post_connect (waiting on the verdict) or
        _initial_sync raises the typed fault itself. Once connected, the
        refusal arrives here, after the send that drew it returned, whether
        that was a poll, a command or the warming/cooling monitor, so this is
        where the connection drops, typed auth_failed. The projector waits for
        the controller to close after a refusal (spec 5.1 step 5); every later
        send is refused locally.
        """
        first = not self._auth_failed
        self._auth_failed = True
        self._auth_verdict.set()
        if not first:
            return
        if self._session_up and self._connected:
            log.warning(
                f"[{self.device_id}] Projector refused the PJLink password "
                "(PJLINK ERRA); dropping the connection"
            )
            self._force_disconnect("auth_failed", _REFUSED_MESSAGE)
        else:
            log.error(
                f"[{self.device_id}] Projector refused the PJLink password "
                "(PJLINK ERRA)"
            )

    def _parse_greeting(self, response: str) -> None:
        """Parse PJLink greeting and set up authentication if needed."""
        parts = response.split()
        if len(parts) >= 3 and parts[1] == "1":
            # Auth required: PJLINK 1 <random>
            self._auth_required = True
            random_key = parts[2]
            password = self.config.get("password", "")
            if password:
                digest = hashlib.md5(
                    (random_key + password).encode("ascii")
                ).hexdigest()
                self._auth_prefix = digest
                log.info(f"[{self.device_id}] PJLink authentication enabled")
            else:
                log.warning(
                    f"[{self.device_id}] Projector requires authentication "
                    "but no password configured"
                )
        else:
            log.debug(
                f"[{self.device_id}] PJLink greeting: no auth required"
            )
        self._greeting_event.set()

    def _handle_error_response(self, response: str) -> None:
        """Handle PJLink error responses with appropriate log levels."""
        pj_idx = response.find("%1")
        if pj_idx == -1:
            return
        after_prefix = response[pj_idx + 2:]
        if "=" not in after_prefix:
            return

        code_part, error = after_prefix.split("=", 1)
        power_state = self.get_state("power")

        # ERR2 on INPT/AVMT when powered off is expected — don't spam warnings
        if (
            error == "ERR2"
            and code_part in ("INPT", "AVMT")
            and power_state in ("off", "cooling", "warming", None)
        ):
            log.debug(
                f"[{self.device_id}] {code_part} unavailable (projector not on)"
            )
            return

        # ERR3 = unavailable time (during transitions) — expected
        if error == "ERR3":
            log.debug(
                f"[{self.device_id}] {code_part} temporarily unavailable"
            )
            return

        # ERR4 = projector/display failure
        if error == "ERR4":
            log.error(
                f"[{self.device_id}] Projector reports failure on {code_part}"
            )
        else:
            log.warning(f"[{self.device_id}] Error response: {response}")

    def _parse_error_status(self, value: str) -> None:
        """Parse ERST response into individual error state variables."""
        # ERST format: 6 chars, each 0=ok, 1=warning, 2=error
        # Positions: fan, lamp, temp, cover, filter, other
        issues = []
        for i, name in enumerate(self.ERROR_POSITIONS):
            if i < len(value):
                level = self.ERROR_LEVELS.get(value[i], "unknown")
                self.set_state(f"error_{name}", level)
                if level != "ok":
                    issues.append(f"{name}:{level}")

        # Summary string
        self.set_state("error_status", ", ".join(issues) if issues else "ok")

    def _input_code(self, name: Any) -> str:
        """The PJLink code for a Set Input value: a name the Input reading
        reports (``digital4``, ``input_1A``), an alias, or the code itself."""
        word = str(name).strip()
        if word.lower().startswith("input_"):
            return word[len("input_"):].upper()
        return self.INPUT_BY_NAME.get(word.lower(), word)

    def _parse_available_inputs(self, value: str) -> None:
        """Parse INST response into the display list + the picker options.

        The Set Input dropdown (``options_state: input_options``) offers each
        input by the name the Input reading reports, so a rule written from
        the dropdown matches the reading. Set Input takes those names, and a
        two-digit code saved by an older version still sends.
        """
        input_names = [
            self.INPUT_REVERSE.get(c, f"input_{c}")
            for c in (code.strip() for code in value.split())
            if c
        ]
        self.set_state("available_inputs", ", ".join(input_names))
        self.set_state("input_options", json.dumps(input_names))
        log.info(
            f"[{self.device_id}] Available inputs: {', '.join(input_names)}"
        )

    # --- Polling ---

    async def poll(self) -> None:
        """Query status, skipping input/mute when projector is off."""
        if not self.transport or not self.transport.connected:
            return

        try:
            # Always query power
            await self._send_pjlink("%1POWR ?")
            await asyncio.sleep(0.2)

            # Only query input/mute when projector is on
            power = self.get_state("power")
            if power == "on":
                await self._send_pjlink("%1INPT ?")
                await asyncio.sleep(0.2)
                await self._send_pjlink("%1AVMT ?")
                await asyncio.sleep(0.2)

            # Lamp and errors can be queried any time
            await self._send_pjlink("%1LAMP ?")
            await asyncio.sleep(0.2)
            await self._send_pjlink("%1ERST ?")
        except ConnectionFaultError:
            # The projector refused the password; _on_refused has already
            # dropped the connection, typed. Nothing more to send.
            return
        except ConnectionError:
            if self._auth_failed or self.transport is None:
                # Already taken down (a refused password drops it typed,
                # and that teardown can land between this poll's sends).
                return
            # Let it out: the platform counts a poll that fails toward
            # taking the device offline.
            log.warning(f"[{self.device_id}] Poll failed: not connected")
            raise

    # --- Disconnect handler ---


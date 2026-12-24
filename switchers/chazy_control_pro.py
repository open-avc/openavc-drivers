"""
OpenAVC TurtleAV Chazy Control Pro driver.

The Chazy Control Pro is an AV-over-IP matrix controller. One controller
orchestrates up to 762 video encoders (TX) and 762 video decoders (RX) on a
Video LAN, plus video walls, decoder groups, outbound events, schedules,
NAS/FTP media sources, Dante presets, and whole-system configuration presets.
Each of those sub-units is modelled as an OpenAVC *child entity* of this one
device (state keyed ``device.<id>.<type>.<padded_id>.<prop>``), so the whole
matrix is driven through a single OpenAVC device.

Transport / protocol (confirmed against live hardware, TAV-CHAZY-CLTPRO
FW 1.10.11, telnet port 23):

* On connect the controller sends Telnet IAC option negotiation
  (``IAC WILL SGA / WILL ECHO / DONT ECHO / DO BINARY``) followed by a
  welcome banner and a ``CONTROLLER> `` prompt. No login/auth is required.
  The driver strips all Telnet IAC sequences and never answers them — the
  controller proceeds regardless.
* The interface is strictly request/response, one command per line
  terminated with CRLF. The controller **echoes** the command back, then
  emits the response, then re-prints the ``CONTROLLER> `` prompt. The prompt
  is the definitive end-of-response marker (more reliable than the
  ``====`` banner sentinels, which only wrap *some* responses). The one
  exception is a command the controller restarts for (a reboot, a new
  hostname, a confirmed reset): its ``[SUCCESS]`` line is all that comes.
* Most ``SET ...`` commands reply with a single ``[SUCCESS]<msg>.`` or
  ``[ERROR]<msg>.`` line. ``[ERROR]`` is a deterministic protocol rejection
  (e.g. ``[ERROR]Encoder 001 does not exist.``) — surfaced to the caller, not
  retried.
* Status queries (``GET STATUS``, ``GET ENC/DEC [n] STATUS``, ``GET GROUP
  STATUS`` ...) reply with a multi-line banner wrapped in 64-char ``====``
  sentinel lines. Numeric fields are zero-padded on the wire (IP
  ``192.168.004.188``); the driver normalises IPs back to ``192.168.4.188``.
* Every reply starts with the echo of the command it answers, and the
  controller copies every session's commands and replies to every other open
  telnet session: a second telnet client's traffic, and a rename made in the
  controller's own web page (which sends the same command line through
  ``/cgi-bin/submit``), both arrive in this session, echo and all. So the
  driver takes as the answer only the reply whose echo is the command it sent.
  Another client's traffic, a notification, and a reply that turns up after
  the driver stopped waiting for it are set aside, never read as the answer to
  the next question: reading them in order once put an encoder's name and
  address on a decoder, and shifted every name after it. Until a session has
  seen its own echo the next reply is taken as before, so a controller that
  does not echo still works.
* Replies never interleave, even with two sessions sending without pause (200+
  replies checked): the controller handles one command at a time.
* A reply is checked before it is applied: a detail reply must be for the kind
  of endpoint and the ID asked about, and a list (the status roster, groups,
  events, video walls, Dante presets) must carry its own title. Anything else
  changes nothing, so a stray reply can never rename an endpoint or empty a
  list.

Child enumeration on connect:

* Encoders and decoders are read from ``GET STATUS`` on connect and reconciled
  into the platform child registry. Groups, events, video walls, and Dante
  presets are enumerated from their own list banners (``GET GROUP STATUS``,
  ``GET EVENT STATUS``, ``GET WALL STATUS``, ``GET DANTE PRESET STATUS``), so
  instances already configured on the controller — built in its web GUI, or
  surviving an OpenAVC restart — are discovered, not only the ones this driver
  creates.
* Media sources, schedules, and configuration presets are the exception: the
  controller returns ``[ERROR]Unknown parameter`` for their ``GET ... STATUS``
  queries (confirmed against FW 1.10.11), so they cannot be listed. They are
  tracked from the moment this driver creates them, and are not found again
  after a server restart. One deleted elsewhere (the web page or a second
  telnet session) is dropped when its deletion is seen in the traffic the
  controller copies here, or when the controller answers that it does not
  exist.

License: MIT.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from openavc.core.connection_fault import CHILD_NOT_RESPONDING
from openavc.drivers.base import BaseDriver, CommandParamError
from openavc.utils.logger import get_logger

try:
    from openavc.drivers.base import CommandRefusedError
except ImportError:  # OpenAVC before 0.37.1 has no typed command refusal
    CommandRefusedError = RuntimeError

log = get_logger(__name__)

# How long to wait for the controller's connect banner before giving up on
# the session.
BANNER_TIMEOUT_S = 8.0

# How long to wait for the reply to one command.
REQUEST_TIMEOUT_S = 6.0

# The commands the controller works on before it answers (FW 1.10.11): applying
# a configuration preset takes 10 s, and pinging an address nothing answers at
# takes 13 s.
SLOW_TIMEOUT_S = 30.0
_SLOW_COMMANDS = frozenset({"config_preset_apply", "media_addr_ping", "media_addr_list"})

# The commands the whole controller restarts for. It confirms each with a
# [SUCCESS] line and no prompt after it, so that line ends the reply.
_RESTART_COMMANDS = frozenset({"reboot_controller", "net_hostname"})

# The secondary-stream (preview URL) read is optional, and the Control Pro
# answers it in about 0.12 s (FW 1.10.11). It gets a short deadline, and a
# controller that misses it is not asked again for SS_BACKOFF_S, so a slow
# optional read never holds the command line (and every panel press queued
# behind it) for the full request timeout on each detail poll.
SS_TIMEOUT_S = 2.0
SS_BACKOFF_S = 600.0

# Commands this session stopped waiting for. A reply that arrives later is
# recognised by its echo and set aside. Bounded: a reply that never comes
# leaves its entry behind.
_ABANDONED_MAX = 32

# Lines that begin a reply body. A command's echo comes before them; a
# notification can arrive glued in front of the echo.
_BODY_STARTS = ("====", "[SUCCESS]", "[ERROR]")

# After a change is seen (another client's, or this driver's own), what it
# touched is read again this long after the last change in a burst.
REFRESH_SETTLE_S = 0.3

# A change that is not one endpoint's own setting: the roster, walls and the
# rest are read again.
ROSTER = "roster"

# The children the controller cannot list, by the word its replies name one
# with. One it says is deleted, or does not exist, is dropped. Only these: the
# rest are listed on every poll, and a decoder that is only missing from a
# group is answered "Decoder 001 does not exist" too.
_UNLISTED_TYPES = {
    "media": "media",
    "schedule": "schedule",
    "configuration preset": "config_preset",
}
_GONE = re.compile(
    r"^\[(?:ERROR\]|SUCCESS\]Delete )(media|schedule|configuration preset) (\d+)"
    r"(?: does not exist| done)?\.\s*$",
    re.IGNORECASE | re.MULTILINE,
)

# Commands that change nothing.
_READ_VERBS = frozenset({"GET", "HELP", "?", "SEARCH", "NO"})

_ENDPOINT_WORDS = {"ENC": "encoder", "DEC": "decoder"}

# End-of-response marker the controller prints after every reply (and after
# the connect banner). No trailing newline.
PROMPT = b"CONTROLLER> "
# Frame on the CRLF-anchored prompt, not the bare token. The prompt is always
# CRLF-preceded on the wire (verified live: greeting ends ``====\r\nCONTROLLER> ``
# and every response ends ``...\r\nCONTROLLER> ``), so anchoring to the line
# boundary stops an echoed command argument that itself contains the literal
# ``CONTROLLER> `` (e.g. a device name) from false-splitting a response.
_FRAME_DELIM = b"\r\n" + PROMPT

# Telnet IAC bytes.
_IAC = 0xFF
_SB = 0xFA
_SE = 0xF0
_NEGOTIATE = (0xFB, 0xFC, 0xFD, 0xFE)  # WILL / WONT / DO / DONT (+1 option byte)

ENC_MAX = 762
DEC_MAX = 762
HDL_MAX = 256
MEDIA_MAX = 762
CONFIG_PRESET_MAX = 10

SIGNAL_TYPES = ["ALL", "VIDEO", "AUDIO", "IR", "RS232", "USB", "CEC", "MEDIA"]
# The signals a decoder can take from a source of their own.
_LOCKABLE_SIGNALS = ("video", "audio", "ir", "rs232", "usb", "cec")

# A decoder's Rotate column, which holds its flip as well.
_ROTATIONS = {"1": "90", "2": "180", "3": "270", "4": "HOR", "5": "VER"}
# The turns Output Rotate takes: the number sent, and the degrees the reading shows.
_ROTATE_CHOICES = [{"value": "0", "label": "0"},
                   *({"value": code, "label": _ROTATIONS[code]} for code in ("1", "2", "3"))]
# The baud rates the controller takes: the number sent, and the rate the reading shows.
_BAUD_CHOICES = [{"value": str(code), "label": rate}
                 for code, rate in enumerate(("115200", "57600", "38400", "19200", "9600"))]

# The keys a KVM hotkey can use, by character. The controller takes the ASCII
# code of these and refuses every other, capital letters included (FW 1.10.11).
_HOTKEY_KEYS = " ',-./0123456789;=[\\]`abcdefghijklmnopqrstuvwxyz"


def _enc_state_vars() -> dict[str, dict[str, Any]]:
    """Per-encoder (TX) state. `online` + `label` are injected by the platform."""
    return {
        "name": {"type": "string", "label": "Device Name"},
        "gen": {"type": "string", "label": "Generation"},
        "firmware": {"type": "string", "label": "Firmware"},
        "net": {"type": "boolean", "label": "Network Link", "cloud_priority": "high"},
        "signal_present": {
            "type": "boolean", "label": "HDMI Signal", "cloud_priority": "high",
        },
        "edid": {"type": "string", "label": "EDID"},
        "audio_input": {
            "type": "enum", "values": ["HDMI", "ANA"], "label": "Audio Input",
        },
        "multicast": {"type": "boolean", "label": "Multicast"},
        "mainstream_url": {
            "type": "string", "label": "Mainstream URL", "cloud_priority": "low",
        },
        "substream_url": {
            "type": "string", "label": "Substream URL", "cloud_priority": "low",
        },
        # Generic preview-source convention (consumed by the Video Panel plugin
        # to auto-list this encoder as a selectable stream). Derived from the SS
        # URLs above: preview_url is the chosen stream, preview_format tells the
        # consumer how to render it (mjpeg via <img>, rtsp via the WHEP path).
        "preview_url": {
            "type": "string", "label": "Preview Source URL", "cloud_priority": "low",
        },
        "preview_format": {
            "type": "enum", "values": ["mjpeg", "rtsp"], "label": "Preview Type",
            "cloud_priority": "low",
        },
        "arc_source": {
            "type": "integer", "label": "ARC Source (Sel)", "cloud_priority": "high",
        },
        "arc_fix": {"type": "integer", "label": "ARC Source (Fix)"},
        "sac": {"type": "enum", "values": ["ARC", "CEC", "OFF"], "label": "Shared Audio Pin"},
        "guest_enabled": {"type": "boolean", "label": "Serial Guest", "cloud_priority": "low"},
        "guest_baud": {"type": "string", "label": "Guest Baud", "cloud_priority": "low"},
        "guest_framing": {"type": "string", "label": "Guest Framing", "cloud_priority": "low"},
        "ip_mode": {"type": "string", "label": "IP Mode"},
        "mac": {"type": "string", "label": "MAC"},
        "ip": {"type": "string", "label": "IP Address"},
        "gateway": {"type": "string", "label": "Gateway", "cloud_priority": "low"},
        "subnet_mask": {"type": "string", "label": "Subnet Mask", "cloud_priority": "low"},
        "io1_dir": {"type": "string", "label": "IO1 Direction", "cloud_priority": "low"},
        "io1_level": {"type": "integer", "label": "IO1 Level", "cloud_priority": "low"},
        "io1_relay": {"type": "string", "label": "Relay 1", "cloud_priority": "low"},
        "io1_phy": {"type": "string", "label": "PHY", "cloud_priority": "low"},
        "io2_dir": {"type": "string", "label": "IO2 Direction", "cloud_priority": "low"},
        "io2_level": {"type": "integer", "label": "IO2 Level", "cloud_priority": "low"},
        "io2_relay": {"type": "string", "label": "Relay 2", "cloud_priority": "low"},
    }


def _dec_state_vars() -> dict[str, dict[str, Any]]:
    """Per-decoder (RX) state. `online` + `label` are injected by the platform."""
    return {
        "name": {"type": "string", "label": "Device Name"},
        "gen": {"type": "string", "label": "Generation"},
        "firmware": {"type": "string", "label": "Firmware"},
        "net": {"type": "boolean", "label": "Network Link", "cloud_priority": "high"},
        "hpd": {"type": "boolean", "label": "Display Connected (HPD)", "cloud_priority": "high"},
        "mode": {"type": "enum", "values": ["MX", "VW"], "label": "Output Mode"},
        "resolution": {"type": "string", "label": "Output Resolution"},
        "rotate": {"type": "enum", "values": ["0", "90", "180", "270", "HOR", "VER"],
                   "label": "Rotation or Flip"},
        "source_video": {"type": "integer", "label": "Video Source", "cloud_priority": "high"},
        "source_audio": {"type": "integer", "label": "Audio Source", "cloud_priority": "high"},
        "source_ir": {"type": "integer", "label": "IR Source", "cloud_priority": "low"},
        "source_rs232": {"type": "integer", "label": "RS232 Source", "cloud_priority": "low"},
        "source_usb": {"type": "integer", "label": "USB Source", "cloud_priority": "low"},
        "source_cec": {"type": "integer", "label": "CEC Source", "cloud_priority": "low"},
        "fix_video": {"type": "integer", "label": "Video Route (Fix)", "cloud_priority": "low"},
        "fix_audio": {"type": "integer", "label": "Audio Route (Fix)", "cloud_priority": "low"},
        "fix_ir": {"type": "integer", "label": "IR Route (Fix)", "cloud_priority": "low"},
        "fix_rs232": {"type": "integer", "label": "RS232 Route (Fix)", "cloud_priority": "low"},
        "fix_usb": {"type": "integer", "label": "USB Route (Fix)", "cloud_priority": "low"},
        "fix_cec": {"type": "integer", "label": "CEC Route (Fix)", "cloud_priority": "low"},
        "multicast": {"type": "boolean", "label": "Multicast"},
        "video_output": {"type": "boolean", "label": "Output On", "cloud_priority": "high"},
        "video_mute": {"type": "boolean", "label": "Output Muted"},
        "video_freeze": {"type": "boolean", "label": "Output Frozen"},
        "osd": {"type": "boolean", "label": "ID OSD"},
        "ull": {"type": "boolean", "label": "Ultra Low Latency", "cloud_priority": "low"},
        "sac": {"type": "enum", "values": ["ARC", "CEC", "OFF"], "label": "Shared Audio Pin"},
        "osp": {"type": "integer", "label": "OSP", "cloud_priority": "low"},
        "guest_enabled": {"type": "boolean", "label": "Serial Guest", "cloud_priority": "low"},
        "guest_baud": {"type": "string", "label": "Guest Baud", "cloud_priority": "low"},
        "guest_framing": {"type": "string", "label": "Guest Framing", "cloud_priority": "low"},
        "dante_audio_source": {
            "type": "enum", "values": ["DANTE", "NATIVE"], "label": "Dante Audio Source",
            "cloud_priority": "low",
        },
        "arp": {"type": "enum", "values": ["ARC", "SPDIF"], "label": "Audio Return Path",
                "cloud_priority": "low"},
        "earc_downgrade": {"type": "boolean", "label": "eARC Downgrade", "cloud_priority": "low"},
        "ip_mode": {"type": "string", "label": "IP Mode"},
        "mac": {"type": "string", "label": "MAC"},
        "ip": {"type": "string", "label": "IP Address"},
        "gateway": {"type": "string", "label": "Gateway", "cloud_priority": "low"},
        "subnet_mask": {"type": "string", "label": "Subnet Mask", "cloud_priority": "low"},
        "io1_dir": {"type": "string", "label": "IO1 Direction", "cloud_priority": "low"},
        "io1_level": {"type": "integer", "label": "IO1 Level", "cloud_priority": "low"},
        "io1_relay": {"type": "string", "label": "Relay 1", "cloud_priority": "low"},
        "io1_phy": {"type": "string", "label": "PHY", "cloud_priority": "low"},
        "io2_dir": {"type": "string", "label": "IO2 Direction", "cloud_priority": "low"},
        "io2_level": {"type": "integer", "label": "IO2 Level", "cloud_priority": "low"},
        "io2_relay": {"type": "string", "label": "Relay 2", "cloud_priority": "low"},
    }


def _command_line(wire: str) -> bytes:
    """One command as the controller takes it, without its line ending. A line
    break in a value is refused: what follows it would run as a second command.
    """
    if "\r" in wire or "\n" in wire:
        raise CommandParamError("A name or value must be on one line. Take out the line break.")
    return wire.encode("ascii", errors="replace")


class ChazyControlProDriver(BaseDriver):
    """TurtleAV Chazy Control Pro AV-over-IP matrix controller."""

    DRIVER_INFO = {
        "id": "chazy_control_pro",
        "name": "TurtleAV Chazy Control Pro",
        "manufacturer": "TurtleAV",
        "category": "switcher",
        "version": "1.6.16",
        "author": "OpenAVC",
        # The connection lifecycle hooks this driver overrides landed in 0.24.0.
        # Gated on the newest platform surface this driver CALLS:
        # BaseDriver.child_fault(), the child fault vocabulary, which
        # arrived in 0.29.0. On an older box that call is an
        # AttributeError in the middle of a poll, so the gate is what
        # keeps a working system from being handed a driver that takes
        # its endpoint roster down.
        # confirm on the commands that erase, delete or reset needs 0.36.0.
        "min_platform_version": "0.36.0",
        "description": (
            "Controls a TurtleAV Chazy Control Pro AV-over-IP matrix "
            "controller and every sub-unit it manages: video encoders (TX) "
            "and decoders (RX), video walls, decoder groups, events, "
            "schedules, NAS/FTP media sources, Dante presets, and "
            "configuration presets."
        ),
        "source_url": "https://turtleav.com/portfolio/chazy-4k/",
        "tags": ["av-over-ip", "matrix", "encoder", "decoder", "video-wall", "dante"],
        "verified": True,
        "simulated": True,
        "protocols": ["chazy_telnet"],
        "ports": [23],
        "transport": "tcp",
        # A decoder carries six independently routable signals plus, on the Pro,
        # a Dante audio selector. The six go out on dec_route with a signal
        # parameter saying which; dec_dante_audio_source is a separate thing
        # entirely -- it chooses Dante or native audio, not which encoder --
        # and is deliberately not offered as a route.
        "routing": {
            "destination_child_type": "decoder",
            "source_child_type": "encoder",
            "command": "dec_route",
            "planes": [
                {"label": "Video", "route_property": "source_video",
                 "params": {"signal": "VIDEO"}},
                {"label": "Audio", "route_property": "source_audio",
                 "params": {"signal": "AUDIO"}},
                {"label": "USB", "route_property": "source_usb",
                 "params": {"signal": "USB"}},
                {"label": "IR", "route_property": "source_ir",
                 "params": {"signal": "IR"}},
                {"label": "RS-232", "route_property": "source_rs232",
                 "params": {"signal": "RS232"}},
                {"label": "CEC", "route_property": "source_cec",
                 "params": {"signal": "CEC"}},
            ],
        },
        "discovery": {
            # A.5 resolved against live hardware (FW 1.10.11): the controller
            # advertises exactly one mDNS service, the generic Audinate Dante
            # Conmon service (_netaudio-cmc._udp.local.), whose TXT carries only
            # Dante fields and no vendor string. That is not a Chazy fingerprint
            # (every Dante device emits it), so there is no mDNS service-type to
            # claim here. The on-wire identity is the telnet connect banner
            # ("Welcome To TAV-CHAZY-CLTPRO ..."). The tcp_probe below matches
            # that token so an UNINSTALLED Pro identifies straight from the
            # catalog; hostname and port are shared with the other Chazy/Darwin
            # controllers and cannot disambiguate on their own. The banner
            # follows Telnet IAC negotiation in a later TCP segment, which the
            # probe runner accumulates.
            "tcp_probe": {
                "port": 23,
                # Pro model token; never matches "CHAZY CONTROL" (standard) or
                # the Darwin "Controller(h)" / "DARWIN" tokens.
                "expect": "TAV-CHAZY-CLTPRO",
                "timeout_ms": 4000,
                "extract_manufacturer": "TurtleAV",
                "extract": {
                    "model": {
                        "regex": r"Welcome To\s+(.+?)\s+Terminal Control System",
                        "group": 1,
                    },
                    "firmware": {
                        "regex": r"FW Version:\s*([0-9][0-9A-Za-z.\-]*)",
                        "group": 1,
                    },
                },
            },
            "hostname": ["^controller(\\.local)?$"],
            # TurtleAV's IEEE MA-M block, read off a unit (18:66:96:11:11:e1).
            "oui": ["18:66:96:1"],
            "port_open": [23],
            "manufacturer_alias": ["turtleav", "chazy"],
        },
        "compatible_models": [
            {
                "manufacturer": "TurtleAV",
                "models": ["Chazy Control Pro (TAV-CHAZY-CLTPRO)"],
                "confidence": "full",
                "notes": "Telnet API confirmed against FW 1.10.11.",
            },
        ],
        "help": {
            "overview": (
                "The Chazy Control Pro orchestrates an entire Chazy 4K "
                "AV-over-IP system. Add it as one device; its encoders, "
                "decoders, video walls, groups, events, schedules, media "
                "sources, Dante presets, and configuration presets appear as "
                "child entities under the Child Entities tab."
            ),
            "setup": (
                "1. Connect the controller's Control LAN (LAN2) to your "
                "network. The default address is 192.168.6.100; it also "
                "advertises as controller.local.\n"
                "2. Telnet on port 23 is enabled by default with no login.\n"
                "3. Enter the controller's IP in the device config; leave the "
                "port at 23.\n"
                "4. Encoders and decoders are discovered automatically on "
                "connect from GET STATUS. Use 'Find + Add All Devices' to search "
                "the Video LAN and enroll everything new in one step (or Search, "
                "then Add All New Devices, to do it in stages).\n"
                "5. Video walls, groups, events, and Dante presets already "
                "configured on the controller are also listed automatically. "
                "Media sources, schedules, and configuration presets cannot be "
                "listed by the controller, so they appear only once you create "
                "them here."
            ),
        },
        # Buttons at the top of the device view, so the controls people use
        # every day aren't buried in the 200+ entry Send Command list. Labels
        # are inherited from each command. The everyday controls come first;
        # the enrollment buttons and the reboot change the system or drop
        # control, so each asks for a confirmation before it runs.
        "actions": [
            {"id": "dec_route", "kind": "command", "icon": "route"},
            {"id": "group_switch", "kind": "command", "icon": "group"},
            {"id": "dec_output", "kind": "command", "icon": "monitor"},
            {"id": "dec_output_mute", "kind": "command", "icon": "eye-off"},
            {"id": "wall_apply_preset", "kind": "command", "icon": "layout-grid"},
            {
                "id": "discover_add_all",
                "kind": "command",
                "icon": "radar",
                "confirm": (
                    "Search the Video LAN and add every new encoder and decoder "
                    "it finds to the system?"
                ),
            },
            {
                "id": "add_auto_all",
                "kind": "command",
                "icon": "circle-plus",
                "confirm": (
                    "Add every encoder and decoder the last search found to the "
                    "system?"
                ),
            },
            {
                "id": "reboot_controller",
                "kind": "command",
                "icon": "rotate-ccw",
                "confirm": (
                    "Reboot the Chazy controller now? Control is lost until it "
                    "finishes restarting."
                ),
            },
        ],
        "default_config": {
            "host": "",
            "port": 23,
            "poll_interval": 10,
            "detail_poll_interval": 60,
        },
        "config_schema": {
            "host": {"type": "string", "required": True, "label": "IP Address"},
            "port": {
                "type": "integer", "default": 23, "label": "Telnet Port",
                "description": "Chazy Control Pro telnet API port (default 23).",
            },
            "poll_interval": {
                "type": "integer", "default": 10, "min": 0,
                "label": "Status Poll Interval (sec)",
                "description": (
                    "How often to poll GET STATUS for the encoder/decoder "
                    "roster and system state. 0 disables polling."
                ),
            },
            "detail_poll_interval": {
                "type": "integer", "default": 60, "min": 0,
                "label": "Detail Poll Interval (sec)",
                "description": (
                    "How often to refresh full per-encoder/per-decoder state "
                    "(GET ENC/DEC [n] STATUS) and the controller clock, batched. "
                    "0 disables only this heavy detail refresh; the encoder/"
                    "decoder roster and the group/event/wall/dante-preset lists "
                    "still reconcile on every status poll."
                ),
            },
        },
        "state_variables": {
            "firmware": {"type": "string", "label": "Firmware Version"},
            "power": {"type": "boolean", "label": "Power"},
            "ir": {"type": "boolean", "label": "IR Loop"},
            "rs232_baud": {"type": "string", "label": "RS-232 Baud"},
            "encoder_count": {"type": "integer", "label": "Encoders"},
            "decoder_count": {"type": "integer", "label": "Decoders"},
            "lan1_dhcp": {"type": "boolean", "label": "LAN1 (Video) DHCP"},
            "lan1_ip": {"type": "string", "label": "LAN1 (Video) IP"},
            "lan1_gateway": {"type": "string", "label": "LAN1 Gateway"},
            "lan1_subnet_mask": {"type": "string", "label": "LAN1 Subnet Mask"},
            "lan1_mac": {"type": "string", "label": "LAN1 MAC"},
            "lan2_dhcp": {"type": "boolean", "label": "LAN2 (Control) DHCP"},
            "lan2_ip": {"type": "string", "label": "LAN2 (Control) IP"},
            "lan2_gateway": {"type": "string", "label": "LAN2 Gateway"},
            "lan2_subnet_mask": {"type": "string", "label": "LAN2 Subnet Mask"},
            "lan2_mac": {"type": "string", "label": "LAN2 MAC"},
            "telnet_port": {"type": "string", "label": "Telnet Port"},
            "ssh": {"type": "boolean", "label": "SSH Enabled"},
            "https": {"type": "boolean", "label": "HTTPS Enabled"},
            "hostname": {"type": "string", "label": "Hostname"},
            "dns_mode": {"type": "string", "label": "DNS Mode"},
            "dns_preferred": {"type": "string", "label": "DNS Preferred"},
            "dns_alternate": {"type": "string", "label": "DNS Alternate"},
            "date": {"type": "string", "label": "Date / Time"},
            "ntp_server": {"type": "string", "label": "NTP Server"},
            "gpio1_dir": {"type": "string", "label": "GPIO1 Direction"},
            "gpio1_level": {"type": "integer", "label": "GPIO1 Level"},
            "gpio2_dir": {"type": "string", "label": "GPIO2 Direction"},
            "gpio2_level": {"type": "integer", "label": "GPIO2 Level"},
            "gpio3_dir": {"type": "string", "label": "GPIO3 Direction"},
            "gpio3_level": {"type": "integer", "label": "GPIO3 Level"},
            "gpio4_dir": {"type": "string", "label": "GPIO4 Direction"},
            "gpio4_level": {"type": "integer", "label": "GPIO4 Level"},
        },
        "child_entity_types": {
            "encoder": {
                "label": "Encoder",
                "label_plural": "Encoders",
                "id_format": {"type": "integer", "min": 1, "max": ENC_MAX, "pad_width": 3},
                "state_variables": _enc_state_vars(),
                "summary_fields": ["name", "ip", "gen", "signal_present"],
                "label_field": "name",
            },
            "decoder": {
                "label": "Decoder",
                "label_plural": "Decoders",
                "id_format": {"type": "integer", "min": 1, "max": DEC_MAX, "pad_width": 3},
                "state_variables": _dec_state_vars(),
                "summary_fields": ["name", "ip", "source_video", "mode", "hpd"],
                "label_field": "name",
            },
            "video_wall": {
                "label": "Video Wall",
                "label_plural": "Video Walls",
                "id_format": {"type": "integer", "min": 1, "max": HDL_MAX, "pad_width": 2},
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "columns": {"type": "integer", "label": "Columns"},
                    "rows": {"type": "integer", "label": "Rows"},
                    "active_preset": {
                        "type": "integer", "label": "Active Preset",
                        "help": "The preset last applied to the wall. 0 when that preset "
                                "has been deleted.",
                    },
                },
                "summary_fields": ["name", "columns", "rows", "active_preset"],
                "label_field": "name",
            },
            "group": {
                "label": "Group",
                "label_plural": "Groups",
                "id_format": {"type": "integer", "min": 1, "max": HDL_MAX, "pad_width": 2},
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "member_count": {"type": "integer", "label": "Decoders"},
                },
                "summary_fields": ["name", "member_count"],
                "label_field": "name",
            },
            "event": {
                "label": "Event",
                "label_plural": "Events",
                "id_format": {"type": "integer", "min": 1, "max": HDL_MAX, "pad_width": 2},
                # `event_type` and `address` are parsed from GET EVENT STATUS.
                # There is no banner field for a started/stopped flag, so no
                # `running` state var (event_start/event_stop have no read-back).
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "event_type": {"type": "string", "label": "Type"},
                    "address": {"type": "string", "label": "Address"},
                },
                "summary_fields": ["name", "event_type", "address"],
                "label_field": "name",
            },
            "schedule": {
                "label": "Schedule",
                "label_plural": "Schedules",
                "id_format": {"type": "integer", "min": 1, "max": HDL_MAX, "pad_width": 2},
                # Schedules can't be enumerated (GET SCHEDULE STATUS ->
                # [ERROR]Unknown parameter on FW 1.10.11), so only the name we
                # seed at create time is ever known. time_type / running have no
                # read-back and would render permanently blank — omitted.
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                },
                "summary_fields": ["name"],
                "label_field": "name",
            },
            # media / schedule / config_preset cannot be enumerated by the
            # controller (GET ... STATUS returns [ERROR]Unknown parameter on
            # FW 1.10.11). They are registered only when this driver creates
            # them and are not re-discovered after a restart — create-time
            # tracking only.
            "media": {
                "label": "Media Source",
                "label_plural": "Media Sources",
                "id_format": {"type": "integer", "min": 1, "max": MEDIA_MAX, "pad_width": 3},
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "media_type": {"type": "enum", "values": ["SAMBA", "NFS", "FTP"], "label": "Type"},
                    "address": {"type": "string", "label": "Address"},
                    "file": {"type": "string", "label": "File"},
                },
                "summary_fields": ["name", "media_type", "address"],
                "label_field": "name",
            },
            "dante_preset": {
                "label": "Dante Preset",
                "label_plural": "Dante Presets",
                "id_format": {"type": "integer", "min": 1, "max": HDL_MAX, "pad_width": 2},
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                },
                "summary_fields": ["name"],
                "label_field": "name",
            },
            "config_preset": {
                "label": "Configuration Preset",
                "label_plural": "Configuration Presets",
                "id_format": {
                    "type": "integer", "min": 1, "max": CONFIG_PRESET_MAX, "pad_width": 2,
                },
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                },
                "summary_fields": ["name"],
                "label_field": "name",
            },
        },
        # Command surface — see _COMMAND_TEMPLATES for the wire format of each.
        # Commands that target a sub-unit take a child_id parameter.
        "commands": {},  # populated below by _build_commands()
    }

    def __init__(
        self, device_id: str, config: dict[str, Any], state, events,
    ) -> None:
        self._rx_buffer = b""
        self._iac_state = "normal"
        # The one request waiting for its reply: (the command as sent, or None
        # for the connect banner; the future its reply resolves).
        self._pending: tuple[str | None, asyncio.Future[str]] | None = None
        # The command waiting that restarts the controller, else None.
        self._restart_wire: str | None = None
        self._abandoned: list[str] = []
        self._echo_seen = False
        self._others_seen = False
        self._ss_resume_at = 0.0
        self._refresh_targets: set[tuple[str, int] | str] = set()
        self._refresh_task: asyncio.Task | None = None
        self._cmd_lock = asyncio.Lock()
        self._poll_count = 0
        super().__init__(device_id, config, state, events)

    # ── Connection lifecycle ──

    async def _pre_connect(self) -> None:
        # The controller speaks first — Telnet negotiation and the welcome
        # banner arrive the instant the socket opens — so the receive
        # machinery must be ready before the transport exists: a clean
        # session, and the banner already expected.
        self._reset_session()
        self._pending = (None, self._new_future())

    def _transport_kwargs(
        self, transport_type: str, kwargs: dict[str, Any]
    ) -> dict[str, Any]:
        # Raw transport: we do our own Telnet IAC stripping and prompt-based
        # framing, and need to see blank lines that a delimiter parser drops.
        kwargs["delimiter"] = None
        return kwargs

    async def _post_connect(self) -> None:
        # Consume the connect banner (ends at the first prompt) before the
        # device reports connected.
        host = self.config.get("host", "")
        port = int(self.config.get("port", 23))
        pending = self._pending
        try:
            if pending is None:
                raise asyncio.TimeoutError
            await asyncio.wait_for(pending[1], timeout=BANNER_TIMEOUT_S)
        except (asyncio.TimeoutError, ConnectionError):
            raise ConnectionError(
                f"[{self.device_id}] No banner/prompt from controller at "
                f"{host}:{port}"
            )
        finally:
            if self._pending is pending:
                self._pending = None

    async def _initial_sync(self) -> None:
        # Prime full state + child roster before steady-state polling. Each
        # step is best-effort and independent: a controller that answers the
        # banner but stumbles on one read still comes up with everything else,
        # decoders included when an encoder read fails, and the next poll
        # cycle retries.
        await self._best_effort(self._poll_status(), "Initial enumeration")
        await self._best_effort(
            self.poll_children("encoder", self._fetch_encoder_detail),
            "Initial encoder detail read",
        )
        await self._best_effort(
            self.poll_children("decoder", self._fetch_decoder_detail),
            "Initial decoder detail read",
        )
        await self._best_effort(
            self._reconcile_config_children(), "Initial list read"
        )
        await self._best_effort(self._poll_system_clock(), "Initial clock read")

    async def _best_effort(self, step, what: str) -> None:
        try:
            await step
        except Exception:
            log.exception(f"[{self.device_id}] {what} failed")

    async def _close_session(self) -> None:
        # Runs on every teardown path, so the next session starts clean.
        self._reset_session()

    def _reset_session(self) -> None:
        """Forget the last session's conversation: partial bytes, the IAC
        filter, abandoned commands, and any request still waiting (it fails
        with ConnectionError rather than waiting out its timeout)."""
        self._rx_buffer = b""
        self._iac_state = "normal"
        self._abandoned.clear()
        self._echo_seen = False
        self._others_seen = False
        self._refresh_targets.clear()
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
        self._refresh_task = None
        pending, self._pending = self._pending, None
        if pending is not None and not pending[1].done():
            pending[1].set_exception(
                ConnectionError(f"[{self.device_id}] Connection closed")
            )

    def _new_future(self) -> asyncio.Future[str]:
        fut: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        # A session torn down mid-request fails the future; read the outcome
        # here so one nobody awaits never logs "exception was never retrieved".
        fut.add_done_callback(lambda f: f.cancelled() or f.exception())
        return fut

    # ── Telnet framing ──

    def _filter_telnet(self, data: bytes) -> bytes:
        """Strip Telnet IAC negotiation/subnegotiation, returning clean bytes.

        Stateful across calls so an IAC sequence split across TCP segments is
        handled. The controller only negotiates at connect, but we filter the
        whole stream defensively.
        """
        out = bytearray()
        for b in data:
            st = self._iac_state
            if st == "normal":
                if b == _IAC:
                    self._iac_state = "iac"
                else:
                    out.append(b)
            elif st == "iac":
                if b == _IAC:
                    out.append(_IAC)  # escaped literal 0xFF
                    self._iac_state = "normal"
                elif b == _SB:
                    self._iac_state = "sb"
                elif b in _NEGOTIATE:
                    self._iac_state = "iac_opt"  # one option byte follows
                else:
                    self._iac_state = "normal"  # standalone command (NOP/GA/...)
            elif st == "iac_opt":
                self._iac_state = "normal"  # consume the option byte
            elif st == "sb":
                if b == _IAC:
                    self._iac_state = "sb_iac"
            elif st == "sb_iac":
                self._iac_state = "normal" if b == _SE else "sb"
        return bytes(out)

    async def on_data_received(self, data: bytes) -> None:
        """Accumulate bytes; emit one queue item per prompt-delimited unit.

        The prompt is matched only when CRLF-preceded (``_FRAME_DELIM``), so an
        echoed command argument containing the literal ``CONTROLLER> `` can't
        false-split a response. The trailing ``\\r\\n`` is consumed as part of
        the delimiter; ``_route_unit`` then matches the unit to its command.
        """
        self._rx_buffer += self._filter_telnet(data)
        while True:
            idx = self._rx_buffer.find(_FRAME_DELIM)
            if idx == -1:
                break
            unit = self._rx_buffer[:idx]
            self._rx_buffer = self._rx_buffer[idx + len(_FRAME_DELIM):]
            self._route_unit(unit.decode("latin-1", errors="replace"))
        self._take_restart_reply()

    def _take_restart_reply(self) -> None:
        """End the reply to a command the controller restarts for at its
        [SUCCESS] line: no prompt follows it (FW 1.10.11), so waiting for one
        reported a restart that worked as a controller that did not answer. A
        refusal has its prompt, and is read like any other reply."""
        if self._restart_wire is None or self._pending is None:
            return
        confirmed = self._rx_buffer.partition(b"[SUCCESS]")[2]
        if self._pending[0] != self._restart_wire or b"\r\n" not in confirmed:
            return
        lines = _unit_lines(self._rx_buffer.decode("latin-1", errors="replace"))
        if self._answer_pending(lines, by_echo=True):
            self._rx_buffer = b""

    # ── Matching a reply to its command ──

    def _route_unit(self, text: str) -> None:
        """Hand one prompt-delimited unit to the request it answers, or set it
        aside (see the module docstring for why order alone is not enough)."""
        lines = _unit_lines(text)
        if self._answer_pending(lines, by_echo=True):
            return
        first = _first_line(lines)
        if self._take_abandoned(first):
            log.warning(
                f"[{self.device_id}] The reply to {first!r} arrived after the "
                f"driver stopped waiting for it; set aside so it is not read "
                f"as the answer to a later command"
            )
            return
        if self._answer_pending(lines, by_echo=False):
            return
        self._note_unclaimed(lines)

    def _answer_pending(self, lines: list[str], *, by_echo: bool) -> bool:
        """Resolve the waiting request with this unit if it is the answer.

        ``by_echo``: the unit carries the echo of the command sent (anything
        glued in front of the echo is a notification, set aside). Otherwise
        the unit is taken whole: the connect banner, or, in a session that has
        never seen its own echo, a unit that opens with a reply body. Another
        client's reply opens with that client's command line, so it is never
        taken this way (with another client busy from the first second, taking
        any unit once read its replies as this session's).
        """
        pending = self._pending
        if pending is None or pending[1].done():
            return False
        echo, fut = pending
        at = self._answer_start(lines, echo, by_echo)
        if at is None:
            return False
        fut.set_result("\n".join(lines[at + 1:]).strip("\n"))
        self._pending = None
        return True

    def _answer_start(
        self, lines: list[str], echo: str | None, by_echo: bool
    ) -> int | None:
        """The line the answer follows (-1: the whole unit), or None when this
        unit is not the answer."""
        if echo is None:
            return -1  # the connect banner answers no command
        if not by_echo:
            return -1 if self._may_take_unechoed(lines) else None
        at = _echo_index(lines, echo)
        if at is not None:
            self._echo_seen = True
            if _first_line(lines[:at]):
                self._note_unclaimed(lines[:at])
        return at

    def _may_take_unechoed(self, lines: list[str]) -> bool:
        return not self._echo_seen and _first_line(lines).startswith(_BODY_STARTS)

    def _take_abandoned(self, first: str) -> bool:
        for i, cmd in enumerate(self._abandoned):
            if _same_command(cmd, first):
                del self._abandoned[i]
                return True
        return False

    def _abandon(self, echo: str) -> None:
        self._abandoned.append(echo)
        del self._abandoned[:-_ABANDONED_MAX]

    def _note_unclaimed(self, lines: list[str]) -> None:
        """A unit no request asked for: another client's command and reply, or
        a notification. Never read as an answer, but it says what changed: a
        rename or route made in the controller's web page arrives here the
        moment it is made, so what it touched is read again at once instead
        of at the next detail poll."""
        first = _first_line(lines)
        if not first:
            return
        if not self._others_seen:
            self._others_seen = True
            log.info(
                f"[{self.device_id}] Another client is also sending commands "
                f"to this controller (seen: {first!r}); its replies are set "
                f"aside"
            )
        else:
            log.debug(f"[{self.device_id}] Set aside: {first!r}")
        text = "\n".join(lines)
        self._forget_deleted(text)
        if "[SUCCESS]" in text:
            self._schedule_refresh(_change_target(first))
        elif "[ERROR]" not in text and "====" not in text:
            # Neither a reply nor a report: a notification, so re-read the
            # roster (link, signal and display state live there).
            self._schedule_refresh(ROSTER)

    def _forget_deleted(self, text: str) -> None:
        """Drop each media source, schedule or configuration preset a reply
        says is gone. No poll lists them, so one deleted in the controller's
        web page would otherwise stay until OpenAVC restarts."""
        for word, cid in _GONE.findall(text):
            ctype = _UNLISTED_TYPES[word.lower()]
            if self.is_child_registered(ctype, int(cid)):
                self.deregister_child(ctype, int(cid))
                log.info(f"[{self.device_id}] {word.capitalize()} {cid} is no longer on the controller")

    # ── Re-reading what just changed ──

    def _schedule_refresh(self, target: tuple[str, int] | str | None) -> None:
        """Queue a re-read of one endpoint, or of the roster, soon. Only reads
        are sent, so two systems watching one controller never set each other
        off."""
        if target is None:
            return
        self._refresh_targets.add(target)
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = asyncio.get_running_loop().create_task(
                self._run_refreshes()
            )

    async def _run_refreshes(self) -> None:
        while self._refresh_targets:
            # Let a burst of changes (a page applying several settings) settle
            # into one read each.
            await asyncio.sleep(REFRESH_SETTLE_S)
            targets, self._refresh_targets = self._refresh_targets, set()
            try:
                await self._refresh(targets)
            except Exception:
                log.debug(f"[{self.device_id}] Change re-read failed", exc_info=True)
                return

    async def _refresh(self, targets: set[tuple[str, int] | str]) -> None:
        endpoints = {t for t in targets if t != ROSTER}
        if ROSTER in targets:
            endpoints |= await self._refresh_roster()
        for ctype, cid in sorted(endpoints):
            await self._refresh_endpoint(ctype, cid)

    async def _refresh_roster(self) -> set[tuple[str, int]]:
        """Read the roster and lists again; return the endpoints it added, so
        a newly added endpoint gets its name now, not at the next poll."""
        before = {ct: set(self.list_children(ct)) for ct in ("encoder", "decoder")}
        await self._poll_status()
        await self._reconcile_config_children()
        return {
            (ct, cid) for ct, known in before.items()
            for cid in set(self.list_children(ct)) - known
        }

    async def _refresh_endpoint(self, ctype: str, cid: int) -> None:
        fetch = (
            self._fetch_encoder_detail if ctype == "encoder"
            else self._fetch_decoder_detail
        )
        found = await fetch([cid])
        if cid in found and self.is_child_registered(ctype, cid):
            self.set_child_state_batch(ctype, cid, found[cid])

    async def _send_request(
        self, wire: str, timeout: float = REQUEST_TIMEOUT_S
    ) -> str:
        """Send one command line and return the reply to THAT command (echo
        stripped, prompt removed). Serialised: one request waits at a time.
        """
        async with self._cmd_lock:
            return await self._exchange(wire, timeout)

    async def _exchange(self, wire: str, timeout: float = REQUEST_TIMEOUT_S) -> str:
        """One command and its reply. The caller holds ``_cmd_lock``."""
        payload = _command_line(wire)
        if not self.transport or not self.transport.connected:
            raise ConnectionError(f"[{self.device_id}] Not connected")
        echo = payload.decode("ascii")
        fut = self._new_future()
        self._pending = (echo, fut)
        try:
            await self.transport.send(payload + b"\r\n")
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as e:
            self._abandon(echo)
            raise TimeoutError(
                f"[{self.device_id}] No response to {wire!r}"
            ) from e
        finally:
            if self._pending is not None and self._pending[1] is fut:
                self._pending = None

    async def _send_set(self, wire: str, timeout: float = REQUEST_TIMEOUT_S) -> str:
        """Send a command expected to ack with [SUCCESS]/[ERROR]. Raises on
        [ERROR] (a deterministic protocol rejection — not retried).
        """
        return self._accepted(await self._send_request(wire, timeout=timeout))

    def _accepted(self, resp: str) -> str:
        """The reply back, or its [ERROR] line raised as a refusal."""
        for line in resp.splitlines():
            ls = line.strip()
            if ls.startswith("[ERROR]"):
                self._forget_deleted(ls)
                raise CommandRefusedError(ls[len("[ERROR]"):].strip().rstrip("."))
        return resp

    async def _exchange_restart(self, wire: str) -> str:
        """``_exchange`` for a command the controller restarts for; its
        confirmation is the whole reply (``_take_restart_reply``)."""
        self._restart_wire = _command_line(wire).decode("ascii")
        try:
            return self._accepted(await self._exchange(wire))
        finally:
            self._restart_wire = None

    async def _check_group_source(self, source: int, signal: str) -> None:
        """Refuse to send a group to an encoder or media source that is not
        there. The controller does not check: its control software restarts and
        drops every connection (FW 1.10.11). 0 is no source."""
        if not source:
            return
        if signal == "MEDIA":
            # A bare SET MEDIA changes nothing: it is refused either way, and
            # names the media source when that is what is missing.
            resp = await self._send_request(f"SET MEDIA {source}")
        elif self.is_child_registered("encoder", source):
            return
        else:
            resp = await self._send_request(f"GET ENC {source} STATUS")
        if "does not exist" in resp:
            raise CommandRefusedError(_first_line(_unit_lines(resp)).removeprefix("[ERROR]").rstrip("."))

    # ── Polling ──

    async def poll(self) -> None:
        await self._poll_status()
        # Config-child lists (groups/events/walls/dante presets) are cheap
        # single-banner queries and the only steady-state path that picks up
        # children built in the controller's web GUI and drops ones deleted
        # there. Reconcile every poll so they stay in sync even when detail
        # polling (the heavy per-encoder/decoder fetch) is disabled.
        await self._reconcile_config_children()
        detail_interval = self.config.get("detail_poll_interval", 60)
        poll_interval = self.config.get("poll_interval", 10) or 10
        self._poll_count += 1
        if detail_interval and detail_interval > 0:
            every = max(1, round(detail_interval / poll_interval))
            if self._poll_count % every == 0:
                await self.poll_children("encoder", self._fetch_encoder_detail)
                await self.poll_children("decoder", self._fetch_decoder_detail)
                await self._poll_system_clock()

    # ── send_command dispatch ──

    async def send_command(
        self, command: str, params: dict[str, Any] | None = None
    ) -> Any:
        params = dict(params or {})
        self._coerce_child_ids(command, params)
        if command == "dec_hotkey":
            params["k1"] = _hotkey_code(params["k1"])

        # Lifecycle commands that register/deregister children, plus the few
        # multi-step flows, are handled explicitly. Everything else maps
        # straight to a wire template.
        if command in _LIFECYCLE_COMMANDS:
            return await self._handle_lifecycle(command, params)
        if command in _RESET_CONFIRM:
            return await self._send_with_confirm(_RESET_CONFIRM[command])
        if command == "search":
            return await self._do_search()
        if command == "add_auto_all":
            resp = await self._send_set("ADD AUTO ALL")
            # The roster, and the names of the endpoints just added.
            await self._refresh({ROSTER})
            return resp
        if command == "discover_add_all":
            # One step: search the Video LAN, enroll everything new, refresh the
            # roster. ADD AUTO ALL returns [SUCCESS] even when nothing is new
            # ("No new device add to system."), so this is safe to re-run.
            await self._send_request("SEARCH", timeout=60.0)
            resp = await self._send_set("ADD AUTO ALL")
            await self._refresh({ROSTER})
            return resp

        return await self._send_template(command, params)

    async def _send_template(self, command: str, params: dict[str, Any]) -> str:
        """A command that is one line, and what follows from it."""
        template = _COMMAND_TEMPLATES.get(command)
        if template is None:
            log.warning(f"[{self.device_id}] Unknown command: {command}")
            raise ValueError(f"Unknown command: {command}")
        wire = template.format(**params)
        if command in _RESTART_COMMANDS:
            async with self._cmd_lock:
                return await self._exchange_restart(wire)
        if command == "group_switch":
            await self._check_group_source(params["encoder_id"], params["signal"])
        resp = await self._send_set(
            wire, SLOW_TIMEOUT_S if command in _SLOW_COMMANDS else REQUEST_TIMEOUT_S
        )
        # Reflect device settings the controller has no GET read-back for into
        # child state, so the UI shows the commanded value instead of a blank.
        self._apply_post_set_state(command, params)
        # Read back what the command changed (a rename shows at once).
        self._schedule_refresh(_change_target(wire))
        # Date / NTP do have a read-back — refresh them after a successful set.
        if command in ("set_date", "set_ntp_server"):
            await self._poll_system_clock()
        return resp

    def _apply_post_set_state(self, command: str, params: dict[str, Any]) -> None:
        """Optimistically write a just-succeeded SET into child state for the
        device settings the controller can't report back via GET (so the IDE
        doesn't show them permanently blank/stale). No-op for any other command.
        """
        spec = _POST_SET_STATE.get(command)
        if not spec:
            return
        ctype, id_param, builder = spec
        try:
            cid = int(params[id_param])
        except (KeyError, TypeError, ValueError):
            return
        if not self.is_child_registered(ctype, cid):
            return
        try:
            updates = builder(params)
        except KeyError:
            return
        if updates:
            self.set_child_state_batch(ctype, cid, updates)

    def _coerce_child_ids(self, command: str, params: dict[str, Any]) -> None:
        """Coerce any child_id-typed param to a bare int for the wire format
        (the IDE may hand us a zero-padded string from the child picker).
        """
        cmd_def = self.DRIVER_INFO["commands"].get(command, {})
        for pname, pdef in cmd_def.get("params", {}).items():
            if pdef.get("type") == "child_id" and pname in params and params[pname] != "":
                try:
                    params[pname] = int(params[pname])
                except (TypeError, ValueError) as e:
                    raise ValueError(
                        f"{command}: parameter {pname!r} must be an integer "
                        f"id, got {params[pname]!r}"
                    ) from e

    async def _handle_lifecycle(self, command: str, params: dict[str, Any]) -> Any:
        """Create/delete/renumber commands: send the wire, then update the
        platform child registry on success.
        """
        spec = _LIFECYCLE_COMMANDS[command]
        wire = spec["template"].format(**params)
        resp = await self._send_set(wire)
        self._schedule_refresh(_change_target(wire))
        ctype = spec["child_type"]
        action = spec["action"]
        if action == "register":
            lid = int(params[spec["id_param"]])
            initial = {}
            if "name" in params and "name" in self.get_child_entity_types().get(
                ctype, {}
            ).get("state_variables", {}):
                initial["name"] = params["name"]
            self.register_child(ctype, lid, initial_state=initial or None)
        elif action == "deregister":
            lid = int(params[spec["id_param"]])
            self.deregister_child(ctype, lid)
        elif action == "renumber":
            old = int(params[spec["id_param"]])
            new = int(params[spec["new_id_param"]])
            if old != new and self.is_child_registered(ctype, old):
                prev = self.get_child_state(ctype, old)
                self.deregister_child(ctype, old)
                # Carry every effective-schema prop (declared vars + the
                # platform-managed `online` and `label`) so a renumber doesn't
                # silently drop the user's custom label — register_child under
                # the new id would otherwise re-source label from a project
                # entry that doesn't exist yet and reset it to "".
                seed = {
                    k: v for k, v in prev.items()
                    if k in self.get_child_entity_types()[ctype]["state_variables"]
                }
                self.register_child(ctype, new, initial_state=seed or None)
        return resp

    async def _do_search(self) -> str:
        """Trigger a Video LAN device search and reconcile the result.

        The controller returns the whole reply as ONE prompt-delimited unit:
        the ``[SUCCESS]...done.`` progress line and the result banner arrive
        together (confirmed live, FW 1.10.11), so a single long-timeout read
        captures it — no separate GET SEARCH STATUS poll is needed.
        """
        resp = await self._send_request("SEARCH", timeout=60.0)
        await self._poll_status()
        return resp

    async def _send_with_confirm(self, base: str) -> str:
        """Two-step confirmable command (factory resets). The controller
        replies to ``base`` with a 'Sure to RESET ...? Type "Yes" ...' question
        (terminated by the normal prompt), then we send ``Yes`` to proceed.
        Both go out under one hold of the lock: the controller takes whatever
        comes next as the answer, so a poll in between called the reset off.
        """
        async with self._cmd_lock:
            question = await self._exchange(base)
            if "confirm" not in question.lower() and '"Yes"' not in question:
                return question  # no confirmation requested; nothing more to send
            try:
                return await self._exchange_restart("Yes")
            except (TimeoutError, ConnectionError):
                # The controller restarts, so it can close the session first.
                return "The controller is resetting and will restart."

    # ── refresh_children (IDE "Refresh from Device") ──

    async def refresh_children(self) -> dict[str, Any]:
        await self._poll_status()
        await self.poll_children("encoder", self._fetch_encoder_detail)
        await self.poll_children("decoder", self._fetch_decoder_detail)
        await self._reconcile_config_children()
        return {
            "encoders": len(self.list_children("encoder")),
            "decoders": len(self.list_children("decoder")),
            "video_walls": len(self.list_children("video_wall")),
            "groups": len(self.list_children("group")),
            "events": len(self.list_children("event")),
            "dante_presets": len(self.list_children("dante_preset")),
            # Create-tracked types (not re-enumerable) — unchanged by the
            # refresh, but reported so the IDE summary doesn't show 0.
            "schedules": len(self.list_children("schedule")),
            "media": len(self.list_children("media")),
            "config_presets": len(self.list_children("config_preset")),
        }

    # ── Status refresh + child reconciliation ──

    async def _poll_status(self) -> None:
        """GET STATUS once: parse controller system state + the encoder/
        decoder roster, then reconcile the platform child registry. Also
        refreshes the controller's own GPIO state.
        """
        resp = await self._send_request("GET STATUS")
        if "Status Info" not in resp:
            # Not the status report, so it says nothing about which endpoints
            # exist; reconciling against it would deregister every one.
            log.warning(
                f"[{self.device_id}] GET STATUS answered without the status "
                f"report; the encoder/decoder list is left as it was"
            )
            return
        parsed = _parse_status(resp)

        declared = self.DRIVER_INFO["state_variables"]
        sys_state = {k: v for k, v in parsed["system"].items() if k in declared}
        if sys_state:
            self.set_states(sys_state)

        self._reconcile_roster("encoder", parsed["encoders"])
        self._reconcile_roster("decoder", parsed["decoders"])
        self.set_state("encoder_count", len(self.list_children("encoder")))
        self.set_state("decoder_count", len(self.list_children("decoder")))

        try:
            gpio_resp = await self._send_request("GET GPIO 0 STATUS")
            gpio = {k: v for k, v in _parse_gpio(gpio_resp).items() if k in declared}
            if gpio:
                self.set_states(gpio)
        except Exception:
            log.debug(f"[{self.device_id}] GPIO poll failed", exc_info=True)

    async def _poll_system_clock(self) -> None:
        """Read the controller clock + NTP server. These have no field in
        GET STATUS and change rarely, so they're polled on a slow cadence
        (and re-read right after a set). Each query is guarded independently.
        """
        declared = self.DRIVER_INFO["state_variables"]
        for wire, key in (("GET DATE", "date"), ("GET NTP SERVER", "ntp_server")):
            if key not in declared:
                continue
            try:
                val = _parse_success_line(await self._send_request(wire))
                if val is not None:
                    self.set_state(key, val)
            except Exception:
                log.debug(f"[{self.device_id}] {wire} poll failed", exc_info=True)

    def _net_presence(self, props: dict[str, Any]) -> dict[str, Any]:
        """Presence for an enrolled endpoint, plus WHY when it is missing.

        The controller keeps an endpoint in its database once it has been
        enrolled, so an entry it still lists whose ``net`` link is down is one
        it expects and cannot reach — ``not_responding``, which is exactly
        "it is listed and it is not answering, go and find it".

        `not_responding` and not `service_fault`, and the difference matters:
        `net` is the endpoint's link to the controller, and an endpoint that
        has lost it is indistinguishable from an unplugged one — the controller
        has nothing further to say about a box it cannot talk to. A wedged
        endpoint that still answers reads `net` up and is not this case.

        Clearing matters as much as setting: an endpoint that comes back gets
        the fault keys cleared in the same write that turns `online` back on,
        so one power cut does not leave a fault sitting on a working endpoint
        for as long as the controller stays up.
        """
        return (
            self.child_fault()
            if bool(props.get("net", False))
            else self.child_fault(CHILD_NOT_RESPONDING)
        )

    def _reconcile_children(
        self,
        ctype: str,
        parsed_map: dict[int, dict[str, Any]],
        *,
        online_from_net: bool,
    ) -> None:
        """Register newly-seen children, update the light state of known ones,
        and deregister any that the controller no longer reports.

        ``online_from_net`` derives the platform ``online`` flag from the
        parsed ``net`` link state (encoders/decoders, whose presence and link
        are independent). Config-style children (groups/events/walls/dante
        presets) have no link concept — if the controller lists them they
        exist, so ``online`` is forced True.
        """
        schema = self.get_child_entity_types()[ctype]["state_variables"]
        current = set(self.list_children(ctype))
        seen: set[int] = set()
        for cid, props in parsed_map.items():
            seen.add(cid)
            clean = {k: v for k, v in props.items() if k in schema}
            # Config-style children have no link concept, so "in service,
            # nothing claimed" is the whole truth about them.
            clean.update(
                self._net_presence(props) if online_from_net else self.child_fault()
            )
            if cid not in current:
                self.register_child(ctype, cid, initial_state=clean)
            else:
                self._note_link(ctype, cid, props, online_from_net)
                self.set_child_state_batch(ctype, cid, clean)
        for cid in current - seen:
            self.deregister_child(ctype, cid)

    def _note_link(
        self, ctype: str, cid: int, props: dict[str, Any], has_link: bool
    ) -> None:
        """An endpoint whose link has just come up is read again at once.

        Right after an endpoint is added, rebooted or plugged back in, the
        controller reports it with a blank name until it has heard from it
        (Control Pro FW 1.10.11: a decoder deleted and added back read blank,
        then "Main Display" seconds later). Its link coming up is when the
        real values are there to read, rather than at the next detail poll.
        """
        if not has_link:
            return
        was_up = bool(self.get_child_state(ctype, cid).get("net"))
        if props.get("net") and not was_up:
            self._schedule_refresh((ctype, cid))

    def _reconcile_roster(
        self, ctype: str, parsed_map: dict[int, dict[str, Any]]
    ) -> None:
        """Encoder/decoder roster reconcile (online derived from the net flag)."""
        if ctype == "decoder":
            parsed_map = {
                cid: props | self._following(cid, props["main_route"])
                for cid, props in parsed_map.items()
            }
        self._reconcile_children(ctype, parsed_map, online_from_net=True)

    def _following(self, cid: int, main_route: int) -> dict[str, int]:
        """The sources of a decoder's signals that follow its main route, which
        is all the roster reports. A signal routed on its own is locked to that
        source (its >>Fix column) whatever the main route does. Until the locks
        have been read, only the video is taken to follow."""
        state = self.get_child_state("decoder", cid)
        if state.get("fix_video") is None:
            return {"source_video": main_route}
        return {
            f"source_{signal}": main_route
            for signal in _LOCKABLE_SIGNALS if not state.get(f"fix_{signal}")
        }

    async def _reconcile_config_children(self) -> None:
        """Enumerate the queryable non-encoder/decoder child types from their
        list banners and reconcile the platform registry, so a group/event/
        wall/dante-preset built in the controller's web GUI (or surviving an
        OpenAVC restart) is discovered — not only the ones this driver creates.

        Each query is independent; a failure on one type is logged and the rest
        still run. media / schedule / config_preset are intentionally absent
        (the controller cannot enumerate them — create-time tracking only).
        """
        # Each list is applied only when the reply carries that list's title,
        # since an empty parse deregisters every child of the type. The group
        # and event lists are titled "Dante Preset Info" (a firmware bug, FW
        # 1.10.11, checked again live).
        queries = (
            ("group", "GET GROUP STATUS", "Dante Preset Info", _parse_group_status),
            ("event", "GET EVENT STATUS", "Dante Preset Info", _parse_event_status),
            ("video_wall", "GET WALL STATUS", "Video Wall Info", _parse_wall_status),
            ("dante_preset", "GET DANTE PRESET STATUS", "Dante Preset Info",
             _parse_dante_preset_status),
        )
        for ctype, query, title, parser in queries:
            try:
                resp = await self._send_request(query)
                if title in resp:
                    self._reconcile_children(
                        ctype, parser(resp), online_from_net=False
                    )
            except Exception:
                log.debug(
                    f"[{self.device_id}] {ctype} enumeration failed",
                    exc_info=True,
                )

    async def _fetch_encoder_detail(
        self, ids: list[int]
    ) -> dict[int, dict[str, Any]]:
        out: dict[int, dict[str, Any]] = {}
        schema = self.get_child_entity_types()["encoder"]["state_variables"]
        for eid in ids:
            props = await self._read_endpoint("encoder", eid)
            clean = {k: v for k, v in (props or {}).items() if k in schema}
            if clean:
                clean.update(self._net_presence(props))
                clean.update(await self._read_preview(eid, schema))
                out[eid] = clean
        return out

    async def _fetch_decoder_detail(
        self, ids: list[int]
    ) -> dict[int, dict[str, Any]]:
        out: dict[int, dict[str, Any]] = {}
        schema = self.get_child_entity_types()["decoder"]["state_variables"]
        for did in ids:
            props = await self._read_endpoint("decoder", did)
            clean = {k: v for k, v in (props or {}).items() if k in schema}
            if clean:
                clean.update(self._net_presence(props))
                out[did] = clean
        return out

    async def _read_endpoint(self, kind: str, cid: int) -> dict[str, Any] | None:
        """One endpoint's detail, or None to keep its last known values.

        One endpoint that does not answer costs only itself: the endpoints
        already read in the sweep keep their results and the rest are still
        asked (a timeout once discarded the whole sweep and skipped decoders).
        """
        word = "ENC" if kind == "encoder" else "DEC"
        try:
            resp = await self._send_request(f"GET {word} {cid} STATUS")
        except TimeoutError:
            log.warning(
                f"[{self.device_id}] {kind.capitalize()} {cid} did not answer "
                f"in time; its last known values are kept"
            )
            return None
        if "does not exist" in resp or resp.lstrip().startswith("[ERROR]"):
            return None
        if not _detail_is_for(resp, kind, cid):
            log.warning(
                f"[{self.device_id}] The reply to GET {word} {cid} STATUS was "
                f"not that {kind}'s report; nothing was changed"
            )
            return None
        if kind == "encoder":
            return _parse_encoder_detail(resp)
        return _parse_decoder_detail(resp)

    async def _read_preview(
        self, eid: int, schema: dict[str, Any]
    ) -> dict[str, Any]:
        """The encoder's preview URLs, best-effort: a failure never drops the
        encoder."""
        if time.monotonic() < self._ss_resume_at:
            return {}
        try:
            ss_resp = await self._send_request(
                f"GET ENC {eid} SS STATUS", timeout=SS_TIMEOUT_S
            )
        except TimeoutError:
            self._ss_resume_at = time.monotonic() + SS_BACKOFF_S
            log.warning(
                f"[{self.device_id}] Encoder {eid}'s preview URL read took "
                f"longer than {SS_TIMEOUT_S:g} s; preview URLs are not read "
                f"again for {SS_BACKOFF_S / 60:g} minutes"
            )
            return {}
        except Exception:
            log.debug(f"[{self.device_id}] ENC {eid} SS poll failed", exc_info=True)
            return {}
        if ss_resp.lstrip().startswith("[ERROR]"):
            return {}
        urls = {k: v for k, v in _parse_ss_status(ss_resp).items() if k in schema}
        preview_url, preview_format = _derive_preview(
            urls.get("mainstream_url", ""), urls.get("substream_url", ""),
        )
        if "preview_url" in schema:
            urls["preview_url"] = preview_url
        if "preview_format" in schema:
            urls["preview_format"] = preview_format
        return urls


# ── Banner parsers ──
#
# The controller emits fixed-width column banners. Crucially, columns are
# blank (space-filled) when a value is unknown — e.g. Type/gen and Ver/firmware
# come back blank while a device is offline — so the data must be sliced by the
# header word positions, not whitespace-split. All parsers below are validated
# against byte-exact captures in tests/fixtures/chazy_control_pro_banners.py.


def _column_starts(header: str) -> list[int]:
    """Start index of each column header word (each run of non-space)."""
    starts: list[int] = []
    in_word = False
    for i, ch in enumerate(header):
        if ch != " ":
            if not in_word:
                starts.append(i)
                in_word = True
        else:
            in_word = False
    return starts


def _split_columns(header: str, data: str) -> dict[str, str]:
    """Slice ``data`` at the column boundaries implied by ``header`` and return
    ``{header_word: value}``. The final column extends to end of line. Only
    valid for headers whose column labels are single words (the Telnet/MAC row,
    which has two-word labels, is parsed separately).
    """
    starts = _column_starts(header)
    words = header.split()
    out: dict[str, str] = {}
    for idx, word in enumerate(words):
        s = starts[idx]
        e = starts[idx + 1] if idx + 1 < len(starts) else len(data)
        out[word] = data[s:e].strip()
    return out


def _norm_ip(value: str) -> str:
    """Strip zero-padding from a dotted IP (169.254.010.001 -> 169.254.10.1)."""
    value = value.strip()
    parts = value.split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        return ".".join(str(int(p)) for p in parts)
    return value


def _is_on(value: str) -> bool:
    return value.strip() == "On"


def _parse_success_line(text: str) -> str | None:
    """Pull the payload out of a single-line ``[SUCCESS]<value>.`` reply.

    Live examples: ``[SUCCESS]2026-05-31 03:55:35 (Australia/Sydney).`` and
    ``[SUCCESS]time.nist.gov.``. Strips the ``[SUCCESS]`` prefix and the single
    trailing period; returns None on an ``[ERROR]`` reply or an empty payload.
    """
    stripped = text.strip()
    line = stripped.splitlines()[0].strip() if stripped else ""
    if line.startswith("[ERROR]"):
        return None
    if line.startswith("[SUCCESS]"):
        line = line[len("[SUCCESS]"):].strip()
    line = line.rstrip(".").strip()
    return line or None


def _split_flag_pair(value: str) -> tuple[bool, bool]:
    """Parse a 'X/Y' flag pair like 'Off/Off' -> (False, False)."""
    a, _, b = value.strip().partition("/")
    return a.strip() == "On", b.strip() == "On"


def _parse_status(text: str) -> dict[str, Any]:
    """Parse a GET STATUS banner into system state + encoder/decoder rosters."""
    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    system: dict[str, Any] = {}
    encoders: dict[int, dict[str, Any]] = {}
    decoders: dict[int, dict[str, Any]] = {}
    n = len(lines)
    i = 0
    while i < n:
        line = lines[i]
        s = line.strip()
        if s.startswith("FW Version:"):
            system["firmware"] = s.split(":", 1)[1].strip()
        elif s.startswith("Power") and "Baud" in s:
            parts = lines[i + 1].split() if i + 1 < n else []
            if len(parts) >= 3:
                system["power"] = parts[0] == "On"
                system["ir"] = parts[1] == "On"
                system["rs232_baud"] = parts[2]
            i += 2
            continue
        elif line.startswith("ENC") and "EDID" in line and "NET/Sig" in line:
            i += 1
            while i < n and lines[i].strip() and lines[i].strip() != "NONE":
                cols = _split_columns(line, lines[i])
                eid = cols.get("ENC", "")
                if eid.isdigit():
                    net, sig = _split_flag_pair(cols.get("NET/Sig", ""))
                    encoders[int(eid)] = {
                        "gen": cols.get("Type", ""),
                        "edid": cols.get("EDID", ""),
                        "ip": _norm_ip(cols.get("IP", "")),
                        "net": net,
                        "signal_present": sig,
                    }
                i += 1
            continue
        elif line.startswith("DEC") and "From" in line and "Mode" in line:
            i += 1
            while i < n and lines[i].strip() and lines[i].strip() != "NONE":
                cols = _split_columns(line, lines[i])
                did = cols.get("DEC", "")
                if did.isdigit():
                    net, hpd = _split_flag_pair(cols.get("NET/HDMI", ""))
                    frm = cols.get("From", "")
                    decoders[int(did)] = {
                        "gen": cols.get("Type", ""),
                        "main_route": int(frm) if frm.isdigit() else 0,
                        "ip": _norm_ip(cols.get("IP", "")),
                        "net": net,
                        "hpd": hpd,
                        "resolution": cols.get("Res", ""),
                        "mode": cols.get("Mode", "")[:2],  # VW009: on wall 9
                    }
                i += 1
            continue
        elif line.startswith("LAN") and "DHCP" in line and "SubnetMask" in line:
            i += 1
            while i < n and lines[i].strip():
                row = lines[i]
                if row.lstrip().startswith("(static"):
                    i += 1
                    continue
                cols = _split_columns(line, row)
                lan = cols.get("LAN", "")
                pfx = "lan1" if ("POE" in lan or lan.startswith("01")) else (
                    "lan2" if ("CTRL" in lan or lan.startswith("02")) else None)
                if pfx:
                    system[f"{pfx}_dhcp"] = cols.get("DHCP", "") == "On"
                    system[f"{pfx}_ip"] = _norm_ip(cols.get("IP", ""))
                    system[f"{pfx}_gateway"] = _norm_ip(cols.get("Gateway", ""))
                    system[f"{pfx}_subnet_mask"] = _norm_ip(cols.get("SubnetMask", ""))
                i += 1
            continue
        elif line.startswith("Telnet") and "HTTPS" in line:
            parts = lines[i + 1].split() if i + 1 < n else []
            if len(parts) >= 3:
                system["telnet_port"] = parts[0].lstrip("0") or "0"
                system["ssh"] = parts[1] != "Off"
                system["https"] = parts[2] != "Off"
            if len(parts) >= 5:
                system["lan1_mac"] = parts[3]
                system["lan2_mac"] = parts[4]
            i += 2
            continue
        elif line.startswith("DNS") and "Preferred" in line:
            cols = _split_columns(line, lines[i + 1]) if i + 1 < n else {}
            if cols.get("Mode"):
                system["dns_mode"] = cols.get("Mode", "")
            if cols.get("Preferred"):
                system["dns_preferred"] = _norm_ip(cols.get("Preferred", ""))
            if cols.get("Alternate"):
                system["dns_alternate"] = _norm_ip(cols.get("Alternate", ""))
            i += 2
            continue
        elif s == "Domain Name":
            if i + 1 < n:
                system["hostname"] = lines[i + 1].strip()
            i += 2
            continue
        i += 1
    return {"system": system, "encoders": encoders, "decoders": decoders}


def _parse_gpio(text: str) -> dict[str, Any]:
    """Parse GET GPIO 0 STATUS into gpio{1..4}_dir / gpio{1..4}_level.

    An output's level is its Set column: Get still read 1 on a port driven low
    (FW 1.10.11). An input has no Set (``-``), so its level is Get.
    """
    out: dict[str, Any] = {}
    for ln in text.split("\n"):
        parts = ln.split()
        if len(parts) >= 4 and parts[0].isdigit():
            n = int(parts[0])
            if 1 <= n <= 4:
                out[f"gpio{n}_dir"] = parts[1]
                driven, read = parts[2], parts[-1]
                level = driven if driven.isdigit() else read
                out[f"gpio{n}_level"] = int(level) if level.isdigit() else 0
    return out


# ── Pre-existing-child enumeration parsers ──
#
# Encoders/decoders come from GET STATUS; the remaining queryable child types
# are enumerated from their own list banners on connect (and on Refresh). All
# four below are validated byte-for-byte against
# tests/fixtures/chazy_control_pro_child_banners.py.
#
# These parsers key off the body/columns, NOT the Info-header line: FW 1.10.11
# mislabels the GET GROUP STATUS and GET EVENT STATUS Info headers as
# "TAV-CHAZY-CLTPRO Dante Preset Info" (a firmware copy-paste bug). Each list
# query returns {local_id: {prop: value}} for the props declared on that child
# type; empty controllers reply with a "No <Type>" body and parse to {}.
#
# media / schedule / config_preset are intentionally absent: the controller
# returns "[ERROR]Unknown parameter" for their GET ... STATUS, so they cannot
# be re-discovered after a restart (create-time tracking only — see the
# child_entity_types comment on the driver class).


def _parse_group_status(text: str) -> dict[int, dict[str, Any]]:
    """Parse GET GROUP STATUS. Each group is ``ID nnn Name: <name>`` followed
    by an indented ``Decoders:`` line listing the IDs of its decoders, with
    nothing after the colon while it has none.
    """
    out: dict[int, dict[str, Any]] = {}
    cur: int | None = None
    for ln in text.split("\n"):
        s = ln.strip()
        if s.startswith("ID ") and "Name:" in s:
            head, _, name = s.partition("Name:")
            parts = head.split()
            if len(parts) >= 2 and parts[1].isdigit():
                cur = int(parts[1])
                out[cur] = {"name": name.strip(), "member_count": 0}
            else:
                cur = None
        elif cur is not None and s.startswith("Decoders:"):
            out[cur]["member_count"] = len(re.findall(r"\d+", s))
    return out


def _parse_event_status(text: str) -> dict[int, dict[str, Any]]:
    """Parse GET EVENT STATUS. Each event is ``ID nnn Name: <name>`` followed
    by indented ``<Label>: <value>`` field lines (Type / Address / Port /
    Interface / Data / Request / Resend Delay / Resending). Only the declared
    props (name, event_type, address) are extracted; the rest are decoration.
    """
    out: dict[int, dict[str, Any]] = {}
    cur: int | None = None
    field_map = {"Type": "event_type", "Address": "address"}
    for ln in text.split("\n"):
        s = ln.strip()
        if s.startswith("ID ") and "Name:" in s:
            head, _, name = s.partition("Name:")
            parts = head.split()
            if len(parts) >= 2 and parts[1].isdigit():
                cur = int(parts[1])
                out[cur] = {"name": name.strip()}
            else:
                cur = None
        elif cur is not None and ":" in s:
            label, _, val = s.partition(":")
            key = field_map.get(label.strip())
            if key:
                out[cur][key] = val.strip()
    return out


def _parse_wall_status(text: str) -> dict[int, dict[str, Any]]:
    """Parse GET WALL STATUS. Each video wall is a ``VW Col Row CfgSel Name``
    header + a single data row, followed by an OutID grid and per-preset class
    detail (decoration the schema doesn't track). The device's ``NULL`` name
    sentinel (an unnamed wall) is normalised to an empty string.
    """
    out: dict[int, dict[str, Any]] = {}
    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    for i, ln in enumerate(lines):
        if ln.startswith("VW") and "Col" in ln and "CfgSel" in ln and "Name" in ln:
            if i + 1 >= len(lines):
                continue
            cols = _split_columns(ln, lines[i + 1])
            vid = cols.get("VW", "")
            if not vid.isdigit():
                continue
            name = cols.get("Name", "").strip()
            if name == "NULL":
                name = ""
            col = cols.get("Col", "")
            row = cols.get("Row", "")
            preset = cols.get("CfgSel", "")
            out[int(vid)] = {
                "name": name,
                "columns": int(col) if col.isdigit() else 0,
                "rows": int(row) if row.isdigit() else 0,
                "active_preset": int(preset) if preset.isdigit() else 0,
            }
    return out


def _parse_dante_preset_status(text: str) -> dict[int, dict[str, Any]]:
    """Parse GET DANTE PRESET STATUS. Each preset is an ``ID    Name`` header +
    a ``nnn   <name>`` data row, then an indented ``>>Dev`` routing block the
    schema doesn't track. The header is distinct from the enc/dec detail header
    (which has a ``Type`` column), so it's matched on its exact two columns.
    """
    out: dict[int, dict[str, Any]] = {}
    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    for i, ln in enumerate(lines):
        if ln.strip().split() != ["ID", "Name"]:
            continue
        j = i + 1
        while j < len(lines):
            row = lines[j]
            stripped = row.strip()
            if not stripped or row.lstrip().startswith(">>") or "====" in row:
                break
            # Gate on the first token (robust to any ID pad width), then read
            # the name via column slice so multi-word names survive.
            toks = stripped.split()
            if toks and toks[0].isdigit():
                name = _split_columns(ln, row).get("Name", "").strip()
                out[int(toks[0])] = {"name": name}
            j += 1
    return out


def _detail_sections(text: str) -> tuple[str | None, str, list[str]]:
    """Return (header_line, data_line, body_lines) for a GET ENC/DEC STATUS
    banner — the 'ID ... Name' header, the single data row, and the indented
    >> sub-block lines after it (sentinels stripped).
    """
    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    for i, ln in enumerate(lines):
        if ln.lstrip().startswith("ID") and "Name" in ln:
            data = lines[i + 1] if i + 1 < len(lines) else ""
            body = [b for b in lines[i + 2:] if "====" not in b]
            return ln, data, body
    return None, "", []


def _detail_is_for(text: str, kind: str, want_id: int) -> bool:
    """Whether a GET ENC/DEC [n] STATUS reply is the report of that endpoint.

    The kind is told by the header's columns (an encoder reports Sig, a
    decoder HPD), not by the title, whose wording varies by firmware; the ID
    by the data row.
    """
    header, data, _ = _detail_sections(text)
    if not header or not data:
        return False
    if ("Sig" if kind == "encoder" else "HPD") not in header.split():
        return False
    rid = _split_columns(header, data).get("ID", "")
    return rid.isdigit() and int(rid) == want_id


def _hotkey_code(key: Any) -> int:
    """The code the controller takes for a hotkey's key, given the key itself
    or its code. A single digit is the key: no key's code is that short."""
    text = str(key)
    if len(text) > 1 and text.isdecimal():
        text = chr(min(int(text), 127))
    char = text.lower()
    if len(char) != 1 or char not in _HOTKEY_KEYS:
        raise ValueError(
            f"A hotkey cannot use the key {str(key)!r}. Use a letter, a digit, 32 for "
            "the space bar, or one of ' , - . / ; = [ \\ ] `."
        )
    return ord(char)


def _change_target(command: str) -> tuple[str, int] | str | None:
    """What a successful command line changed: ``("encoder"|"decoder", id)``
    for one endpoint's own setting (its name, route, output ...), ``ROSTER``
    for anything else, None for a read."""
    words = command.upper().split()
    if not words or words[0] in _READ_VERBS:
        return None
    return _endpoint_setting(words) or ROSTER


def _endpoint_setting(words: list[str]) -> tuple[str, int] | None:
    """The endpoint whose own setting ``SET ENC|DEC <id> <setting> ...``
    changes; None for anything else (a renumber or delete changes the
    roster)."""
    if len(words) < 4 or words[0] != "SET":
        return None
    kind = _ENDPOINT_WORDS.get(words[1])
    if kind is None or not words[2].isdigit():
        return None
    if words[3] in ("ID", "DELETE"):
        return None
    return kind, int(words[2])


def _unit_lines(text: str) -> list[str]:
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _first_line(lines: list[str]) -> str:
    return next((ln.strip() for ln in lines if ln.strip()), "")


def _same_command(a: str, b: str) -> bool:
    """One command line against another, ignoring spacing (the controller
    trims an argument's leading and trailing spaces)."""
    return a.split() == b.split()


def _echo_index(lines: list[str], echo: str) -> int | None:
    """Where this unit echoes ``echo``: looked for ahead of the reply body
    only, since a notification can arrive glued in front of the echo."""
    for i, ln in enumerate(lines):
        if _same_command(ln, echo):
            return i
        if ln.strip().startswith(_BODY_STARTS):
            return None
    return None


def _detail_blocks(body: list[str]) -> list[tuple[str, list[str]]]:
    """Group sub-block lines into (label_line, [value_lines]) pairs. Each '>>'
    line starts a block; following non-empty lines are its values (the Pin
    block can have two rows).
    """
    blocks: list[tuple[str, list[str]]] = []
    cur: tuple[str, list[str]] | None = None
    for ln in body:
        if ">>" in ln:
            cur = (ln, [])
            blocks.append(cur)
        elif cur is not None and ln.strip():
            cur[1].append(ln)
    return blocks


def _slash_ints(value: str) -> list[int]:
    """Parse a '/'-separated route row ('001 /001 /001 ...') into ints."""
    out: list[int] = []
    for tok in value.split():
        tok = tok.lstrip("/")
        if tok.isdigit():
            out.append(int(tok))
    return out


# (state suffix, heading, the words recognised when a row does not line up)
_PIN_COLUMNS = (("relay", "RLY", ("Open", "Close")), ("phy", "PHY", ("Copper", "Fiber")))


def _parse_pin(label: str, values: list[str], out: dict[str, Any]) -> None:
    """Parse the >>Pin per-IO rows under their ``label`` line.

    Header ``>>Pin IOVOL/IODIR/IODAT IRVOL RLY PHY``; row per port
    ``(N) IOVOL IODIR IODAT IRVOL RLY PHY``. Port 2 leaves the IRVOL and PHY
    columns blank (``(2) 12 Out 0 Open``), its RLY value still under the RLY
    heading. The relay and PHY values are read under their headings, so a
    word other than Open/Close or Copper/Fiber is still read; a row that does
    not line up with the header falls back to recognising those words. The
    direction and level are found by value. Offline devices report a single
    ``NA`` (skipped). Confirmed against an online TX+RX.
    """
    anchored = {"RLY", "PHY"} <= set(label.split())
    for ln in values:
        toks = ln.split()
        idx = toks[0].strip("()") if toks and toks[0].startswith("(") else ""
        if idx not in ("1", "2"):
            continue
        p = f"io{idx}_"
        _read_pin_direction(toks, p, out)
        cols = _split_columns(label, ln) if anchored else {}
        for key, heading, words in _PIN_COLUMNS:
            value = _pin_column_value(cols.get(heading, ""), toks, words)
            if value:
                out[p + key] = value


def _read_pin_direction(toks: list[str], p: str, out: dict[str, Any]) -> None:
    """A Pin row's direction (In/Out) and the level after it, into ``out``."""
    for j, tok in enumerate(toks):
        if tok not in ("In", "Out"):
            continue
        out[p + "dir"] = tok
        nxt = toks[j + 1] if j + 1 < len(toks) else ""
        if nxt.lstrip("-").isdigit():
            out[p + "level"] = int(nxt)


def _pin_column_value(under_heading: str, toks: list[str], words: tuple[str, ...]) -> str | None:
    """The value under its heading when the row lines up with the header,
    else the first of ``words`` in the row."""
    if under_heading and under_heading in toks:
        return under_heading
    return next((tok for tok in toks if tok in words), None)


def _parse_sac_guest(value: str, out: dict[str, Any], with_osp: bool) -> None:
    """Parse a >>SAC value row. Encoder: 'ARC Off /9 /8n1'. Decoder adds an OSP
    column: 'ARC 4 Off /9 /8n1'.
    """
    toks = value.split()
    if not toks:
        return
    out["sac"] = toks[0]
    rest = toks[1:]
    if with_osp:
        if rest and rest[0].isdigit():
            out["osp"] = int(rest[0])
        rest = rest[1:]
    rest = [t.lstrip("/") for t in rest]
    if len(rest) >= 1:
        out["guest_enabled"] = rest[0] == "On"
    if len(rest) >= 2:
        out["guest_baud"] = rest[1]
    if len(rest) >= 3:
        out["guest_framing"] = rest[2]


def _derive_preview(mainstream_url: str, substream_url: str) -> tuple[str, str]:
    """Pick an encoder's preview stream and classify its format.

    Returns ``(preview_url, preview_format)`` for the generic preview-source
    convention (see ``creating-drivers.md`` / ``AGENTS.md``). Prefers the
    mainstream URL — on live Gen-2/Pro hardware that is the MJPEG
    ``?action=stream`` form — and falls back to the substream (the Gen-1 RTSP
    variant). ``preview_format`` is ``rtsp`` for an ``rtsp://`` URL, else
    ``mjpeg``. Both empty when neither stream is present (offline / ``NA``).
    """
    url = (mainstream_url or "").strip() or (substream_url or "").strip()
    if not url:
        return "", ""
    return url, ("rtsp" if url.lower().startswith("rtsp") else "mjpeg")


def _parse_ss_status(text: str) -> dict[str, str]:
    """Parse ``GET ENC [n] SS STATUS`` into ``{mainstream_url, substream_url}``.

    The banner carries a ``>>MainStream URL`` / ``>>SubStream URL`` marker, each
    followed by the URL (or ``NA``) on the next line, e.g.::

        ID    WorkMode    Version
        001   NA
            >>MainStream URL
              http://169.254.10.1:8080/?action=stream
            >>SubStream URL
              NA

    ``NA`` (no stream of that kind on this generation) normalises to ``""``.
    """
    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    markers = {">>mainstream url": "mainstream_url", ">>substream url": "substream_url"}
    out: dict[str, str] = {}
    for i, line in enumerate(lines):
        key = markers.get(line.strip().lower())
        if key is None:
            continue
        for nxt in lines[i + 1:]:
            val = nxt.strip()
            if not val or val.startswith("="):
                continue
            if val.startswith(">>"):
                break  # next marker reached with no value
            out[key] = "" if val.upper() == "NA" else val
            break
    return out


def _parse_encoder_detail(text: str) -> dict[str, Any]:
    """Parse a GET ENC [n] STATUS banner for a single encoder."""
    header, data, body = _detail_sections(text)
    out: dict[str, Any] = {}
    if header and data:
        c = _split_columns(header, data)
        out["gen"] = c.get("Type", "")
        out["net"] = _is_on(c.get("Net", ""))
        out["signal_present"] = _is_on(c.get("Sig", ""))
        if c.get("Ver"):
            out["firmware"] = c.get("Ver", "")
        out["edid"] = c.get("EDID", "")
        if c.get("Aud"):
            out["audio_input"] = c.get("Aud", "")
        out["multicast"] = _is_on(c.get("MCast", ""))
        if c.get("Name"):
            out["name"] = c.get("Name", "")
    for label, values in _detail_blocks(body):
        v0 = values[0].strip() if values else ""
        if ">>SAC" in label:
            _parse_sac_guest(values[0] if values else "", out, with_osp=False)
        elif ">>Fix" in label:
            if v0.isdigit():
                out["arc_fix"] = int(v0)
        elif ">>Sel" in label:
            if v0.isdigit():
                out["arc_source"] = int(v0)
        elif ">>Pin" in label:
            _parse_pin(label, values, out)
        elif ">>IM" in label:
            toks = v0.split()
            if toks:
                out["ip_mode"] = toks[0]
            if len(toks) >= 2:
                out["mac"] = toks[1]
        elif ">>IP" in label:
            toks = v0.split()
            if len(toks) >= 1:
                out["ip"] = _norm_ip(toks[0])
            if len(toks) >= 2:
                out["gateway"] = _norm_ip(toks[1])
            if len(toks) >= 3:
                out["subnet_mask"] = _norm_ip(toks[2])
    return out


def _parse_decoder_detail(text: str) -> dict[str, Any]:
    """Parse a GET DEC [n] STATUS banner for a single decoder."""
    header, data, body = _detail_sections(text)
    out: dict[str, Any] = {}
    if header and data:
        c = _split_columns(header, data)
        out["gen"] = c.get("Type", "")
        out["net"] = _is_on(c.get("Net", ""))
        out["hpd"] = _is_on(c.get("HPD", ""))
        if c.get("Ver"):
            out["firmware"] = c.get("Ver", "")
        out["mode"] = c.get("Mode", "")
        out["resolution"] = c.get("Res", "")
        out["rotate"] = _ROTATIONS.get(c.get("Rotate", ""), c.get("Rotate", ""))
        if c.get("Name"):
            out["name"] = c.get("Name", "")
    fix_keys = ["fix_video", "fix_audio", "fix_ir", "fix_rs232", "fix_usb", "fix_cec"]
    sel_keys = ["source_video", "source_audio", "source_ir",
                "source_rs232", "source_usb", "source_cec"]
    for label, values in _detail_blocks(body):
        v0 = values[0] if values else ""
        if ">>Fix" in label:
            toks = v0.split()
            for k, r in zip(fix_keys, toks[:6]):
                r = r.lstrip("/")
                if r.isdigit():
                    out[k] = int(r)
            # MCast/Video/Mute follow the 6 slash-routes; anchor them to the
            # header columns (the label line) rather than positional toks[6:],
            # so an added/reordered route column can't shift these booleans
            # onto the wrong field.
            cols = _split_columns(label, v0)
            if cols.get("MCast"):
                out["multicast"] = cols["MCast"] == "On"
            if cols.get("Video"):
                out["video_output"] = cols["Video"] == "On"
            if cols.get("Mute"):
                out["video_mute"] = cols["Mute"] == "On"
        elif ">>Sel" in label:
            for k, val in zip(sel_keys, _slash_ints(v0)):
                out[k] = val
        elif ">>SAC" in label:
            _parse_sac_guest(v0, out, with_osp=True)
        elif ">>Pin" in label:
            _parse_pin(label, values, out)
        elif ">>IM" in label:
            toks = v0.split()
            if toks:
                out["ip_mode"] = toks[0]
            if len(toks) >= 2:
                out["mac"] = toks[1]
        elif ">>IP" in label:
            toks = v0.split()
            if len(toks) >= 1:
                out["ip"] = _norm_ip(toks[0])
            if len(toks) >= 2:
                out["gateway"] = _norm_ip(toks[1])
            if len(toks) >= 3:
                out["subnet_mask"] = _norm_ip(toks[2])
    return out


# ── Command templates (wire format per command) ──
#
# {param} placeholders are filled from the command's params. Child-id params
# are coerced to bare ints by _coerce_child_ids before formatting.

_COMMAND_TEMPLATES: dict[str, str] = {
    # System
    "reboot_controller": "SET REBOOT",
    "set_rs232_baud": "SET RS232BAUDRATE {baud}",
    # Encoder
    "enc_set_name": "SET ENC {encoder_id} NAME {name}",
    "enc_switch_arc": "SET ENC {encoder_id} SWITCH {decoder_id} ARC",
    "enc_led": "SET ENC {encoder_id} LED {state}",
    "enc_led_timeout": "SET ENC {encoder_id} LED ON 90",
    "enc_multicast": "SET ENC {encoder_id} MULTICAST {state}",
    "enc_dante_bridge": "SET ENC {encoder_id} DANTE BRIDGE {state}",
    "enc_dante_vlan": "SET ENC {encoder_id} DANTE VLAN {state}",
    "enc_dante_vlan_tag": "SET ENC {encoder_id} DANTE VLAN TAG {tag}",
    "enc_audio_stream": "SET ENC {encoder_id} AUDIO STREAM {stream}",
    "enc_audio_input": "SET ENC {encoder_id} AUDIO INPUT {source}",
    "enc_edid_copy": "SET ENC {encoder_id} EDID COPY {decoder_id}",
    "enc_edid_default": "SET ENC {encoder_id} EDID DEFAULT {edid}",
    "enc_ir_vol": "SET ENC {encoder_id} IR VOL {voltage}",
    "enc_io_vol": "SET ENC {encoder_id} IO VOL {voltage}",
    "enc_io_dir": "SET ENC {encoder_id} IO {port} DIR {direction}",
    "enc_io_out": "SET ENC {encoder_id} IO {port} OUT {level}",
    "enc_relay": "SET ENC {encoder_id} RELAY {relay} {state}",
    "enc_sac": "SET ENC {encoder_id} SAC {mode}",
    "enc_net": "SET ENC {encoder_id} NET {phy}",
    "enc_usbmode": "SET ENC {encoder_id} USBMODE {mode}",
    "enc_source": "SET ENC {encoder_id} SOURCE {source}",
    "enc_source_auto_priority": "SET ENC {encoder_id} SOURCE AUTO {priority}",
    "enc_fan": "SET ENC {encoder_id} FAN {speed}",
    "enc_cec_send": "SET ENC {encoder_id} CEC SEND {data}",
    "enc_ir_send": "SET ENC {encoder_id} IR SEND {data}",
    "enc_guest_config": "SET ENC {encoder_id} GUEST {state} BR {baud} BIT {bits}",
    "enc_guest_start": "SET ENC {encoder_id} GUEST",
    "enc_sendguest_ascii": "SET ENC {encoder_id} SENDGUEST ASCII {message}",
    "enc_sendguest_hex": "SET ENC {encoder_id} SENDGUEST HEX {message}",
    "enc_ipmode": "SET ENC {encoder_id} IPMODE {mode}",
    "enc_static_ip": "SET ENC {encoder_id} STATIC IP {ip}",
    "enc_static_gateway": "SET ENC {encoder_id} STATIC GATEWAY {gateway}",
    "enc_static_mask": "SET ENC {encoder_id} STATIC MASK {mask}",
    "enc_network_reboot": "SET ENC {encoder_id} NETWORK REBOOT",
    "enc_lanmode": "SET ENC {encoder_id} LANMODE {lanmode}",
    "enc_lan2_ipmode": "SET ENC {encoder_id} LAN2 IPMODE {mode}",
    "enc_lan2_static_ip": "SET ENC {encoder_id} LAN2 STATIC IP {ip}",
    "enc_lan2_static_gateway": "SET ENC {encoder_id} LAN2 STATIC GATEWAY {gateway}",
    "enc_lan2_static_mask": "SET ENC {encoder_id} LAN2 STATIC MASK {mask}",
    "enc_preset_ipmode": "SET ENC PRESET IPMODE {mode}",
    "enc_preset_start_ip": "SET ENC PRESET START IP {ip}",
    "enc_preset_end_ip": "SET ENC PRESET END IP {ip}",
    "enc_preset_gw": "SET ENC PRESET GW {gateway}",
    "enc_preset_sm": "SET ENC PRESET SM {mask}",
    "enc_preset_apply": "SET ENC PRESET APPLY",
    "enc_reboot": "SET ENC {encoder_id} REBOOT",
    "enc_reset": "SET ENC {encoder_id} RESET",
    # Decoder
    "dec_set_name": "SET DEC {decoder_id} NAME {name}",
    "dec_route": "SET DEC {decoder_id} SWITCH {encoder_id} {signal}",
    "dec_led": "SET DEC {decoder_id} LED {state}",
    "dec_led_timeout": "SET DEC {decoder_id} LED ON 90",
    "dec_multicast": "SET DEC {decoder_id} MULTICAST {state}",
    "dec_ull": "SET DEC {decoder_id} ULL {state}",
    "dec_audio_stream": "SET DEC {decoder_id} AUDIO STREAM {stream}",
    "dec_dante_bridge": "SET DEC {decoder_id} DANTE BRIDGE {state}",
    "dec_dante_vlan": "SET DEC {decoder_id} DANTE VLAN {state}",
    "dec_dante_vlan_tag": "SET DEC {decoder_id} DANTE VLAN TAG {tag}",
    "dec_dante_audio_source": "SET DEC {decoder_id} DANTE AUDIO SOURCE {source}",
    "dec_output": "SET DEC {decoder_id} OUTPUT {state}",
    "dec_output_freeze": "SET DEC {decoder_id} OUTPUT FREEZE {state}",
    "dec_output_mute": "SET DEC {decoder_id} OUTPUT MUTE {state}",
    "dec_output_osd": "SET DEC {decoder_id} OUTPUT OSD {state}",
    "dec_output_resolution": "SET DEC {decoder_id} OUTPUT RESOLUTION {resolution}",
    "dec_output_colorspace": "SET DEC {decoder_id} OUTPUT COLORSPACE {colorspace}",
    "dec_output_rotate": "SET DEC {decoder_id} OUTPUT ROTATE {rotate}",
    "dec_output_flip": "SET DEC {decoder_id} OUTPUT FLIP {flip}",
    "dec_mode": "SET DEC {decoder_id} MODE {mode}",
    "dec_ir_vol": "SET DEC {decoder_id} IR VOL {voltage}",
    "dec_io_vol": "SET DEC {decoder_id} IO VOL {voltage}",
    "dec_io_dir": "SET DEC {decoder_id} IO {port} DIR {direction}",
    "dec_io_out": "SET DEC {decoder_id} IO {port} OUT {level}",
    "dec_relay": "SET DEC {decoder_id} RELAY {relay} {state}",
    "dec_arp": "SET DEC {decoder_id} ARP {path}",
    "dec_earc_downgrade": "SET DEC {decoder_id} EARC DOWNGRADE {state}",
    "dec_sac": "SET DEC {decoder_id} SAC {mode}",
    "dec_net": "SET DEC {decoder_id} NET {phy}",
    "dec_usb_data": "SET DEC {decoder_id} USB DATA {state}",
    "dec_cec_send": "SET DEC {decoder_id} CEC SEND {data}",
    "dec_ir_send": "SET DEC {decoder_id} IR SEND {data}",
    "dec_hotkey": (
        "SET DEC {decoder_id} HOTKEY {hotkey} KEY {k0} {k1} "
        "ACTION {action} SRC {src}"
    ),
    "dec_hotkey_del": "SET DEC {decoder_id} HOTKEY {hotkey} DEL",
    "dec_guest_config": "SET DEC {decoder_id} GUEST {state} BR {baud} BIT {bits}",
    "dec_guest_start": "SET DEC {decoder_id} GUEST",
    "dec_sendguest_ascii": "SET DEC {decoder_id} SENDGUEST ASCII {message}",
    "dec_sendguest_hex": "SET DEC {decoder_id} SENDGUEST HEX {message}",
    "dec_ipmode": "SET DEC {decoder_id} IPMODE {mode}",
    "dec_static_ip": "SET DEC {decoder_id} STATIC IP {ip}",
    "dec_static_gateway": "SET DEC {decoder_id} STATIC GATEWAY {gateway}",
    "dec_static_mask": "SET DEC {decoder_id} STATIC MASK {mask}",
    "dec_network_reboot": "SET DEC {decoder_id} NETWORK REBOOT",
    "dec_lanmode": "SET DEC {decoder_id} LANMODE {lanmode}",
    "dec_lan2_ipmode": "SET DEC {decoder_id} LAN2 IPMODE {mode}",
    "dec_lan2_static_ip": "SET DEC {decoder_id} LAN2 STATIC IP {ip}",
    "dec_lan2_static_gateway": "SET DEC {decoder_id} LAN2 STATIC GATEWAY {gateway}",
    "dec_lan2_static_mask": "SET DEC {decoder_id} LAN2 STATIC MASK {mask}",
    "dec_preset_ipmode": "SET DEC PRESET IPMODE {mode}",
    "dec_preset_start_ip": "SET DEC PRESET START IP {ip}",
    "dec_preset_end_ip": "SET DEC PRESET END IP {ip}",
    "dec_preset_gw": "SET DEC PRESET GW {gateway}",
    "dec_preset_sm": "SET DEC PRESET SM {mask}",
    "dec_preset_apply": "SET DEC PRESET APPLY",
    "dec_reboot": "SET DEC {decoder_id} REBOOT",
    "dec_reset": "SET DEC {decoder_id} RESET",
    "exit_guest": "EXITGUEST",
    # Video wall (non-lifecycle)
    "wall_set_name": "SET WALL {wall_id} NAME {name}",
    "wall_set_size": "SET WALL {wall_id} C {columns} R {rows}",
    "wall_set_dec": "SET WALL {wall_id} DEC {decoder_id} H {h} V {v}",
    "wall_create_preset": "CREATE WALL {wall_id} PRESET {preset}",
    "wall_delete_preset": "DELETE WALL {wall_id} PRESET {preset}",
    "wall_set_preset_name": "SET WALL {wall_id} PRESET {preset} NAME {name}",
    "wall_apply_preset": "APPLY WALL {wall_id} PRESET {preset}",
    "wall_preset_class": "SET WALL {wall_id} PRESET {preset} CLASS {cls} H {h} V {v}",
    "wall_preset_class_source": "SET WALL {wall_id} PRESET {preset} CLASS {cls} SOURCE {encoder_id}",
    "wall_preset_matrix": "SET WALL {wall_id} PRESET {preset} MATRIX H {h} V {v}",
    "wall_preset_matrix_source": "SET WALL {wall_id} PRESET {preset} MATRIX H {h} V {v} SOURCE {encoder_id}",
    "wall_bezel_width": "SET WALL {wall_id} H {h} V {v} WIDTH BEZEL BW {bw} IW {iw}",
    "wall_bezel_height": "SET WALL {wall_id} H {h} V {v} HEIGHT BEZEL BH {bh} IH {ih}",
    # Media (non-lifecycle)
    "media_addr_list": "SET MEDIA ADDR {address} LIST",
    "media_addr_ping": "SET MEDIA ADDR {address} PING",
    "media_set_name": "SET MEDIA {media_id} NAME {name}",
    "media_set_type": "SET MEDIA {media_id} TYPE {media_type}",
    "media_set_addr_file": "SET MEDIA {media_id} ADDR {address} FILE {file}",
    "media_set_user": "SET MEDIA {media_id} USER {user} PWD {password} VER {version}",
    "media_transparency_on": "SET MEDIA {media_id} TRANSPARENCY ON {transparency}",
    "media_transparency_off": "SET MEDIA {media_id} TRANSPARENCY OFF",
    "media_reload": "SET MEDIA {media_id} RELOAD",
    # Group (non-lifecycle)
    "group_set_name": "SET GROUP {group_id} NAME {name}",
    "group_add_dec": "ADD GROUP {group_id} DEC {decoder_id}",
    "group_del_dec": "DELETE GROUP {group_id} DEC {decoder_id}",
    "group_switch": "SET GROUP {group_id} SWITCH {encoder_id} {signal}",
    # Event (non-lifecycle)
    "event_set_name": "SET EVENT {event_id} NAME {name}",
    "event_set_type": "SET EVENT {event_id} TYPE {event_type}",
    "event_set_addr": "SET EVENT {event_id} ADDR {address}",
    "event_set_addr_port": "SET EVENT {event_id} ADDR {address} PORT {port} DEV {dev}",
    "event_set_data": "SET EVENT {event_id} DATA {data}",
    "event_set_data_hex": "SET EVENT {event_id} DATA HEX {data}",
    "event_set_params": "SET EVENT {event_id} PARAMS {params}",
    "event_set_request": "SET EVENT {event_id} REQUEST {request}",
    "event_set_resend_delay": "SET EVENT {event_id} RESEND DELAY {delay}",
    "event_start": "SET EVENT {event_id} START",
    "event_stop": "SET EVENT {event_id} STOP",
    # Schedule (non-lifecycle)
    "schedule_set_name": "SET SCHEDULE {schedule_id} NAME {name}",
    "schedule_set_color": "SET SCHEDULE {schedule_id} COLOR {color}",
    "schedule_set_time_type": "SET SCHEDULE {schedule_id} TIME TYPE {time_type}",
    "schedule_set_week_type": "SET SCHEDULE {schedule_id} WEEK TYPE {week_type} DAY {day}",
    "schedule_set_date": "SET SCHEDULE {schedule_id} DATE S {start} E {end}",
    "schedule_set_time": "SET SCHEDULE {schedule_id} TIME S {start} E {end}",
    "schedule_action_dec_enc": "SET SCHEDULE {schedule_id} ACTION DEC {decoder_id} ENC {encoder_id}",
    "schedule_action_dec_media": "SET SCHEDULE {schedule_id} ACTION DEC {decoder_id} MEDIA {media_id}",
    "schedule_action_group_enc": "SET SCHEDULE {schedule_id} ACTION GROUP {group_id} ENC {encoder_id}",
    "schedule_action_group_media": "SET SCHEDULE {schedule_id} ACTION GROUP {group_id} MEDIA {media_id}",
    "schedule_action_dante_preset": "SET SCHEDULE {schedule_id} ACTION DANTE PRESET {dante_preset_id}",
    "schedule_action_event": "SET SCHEDULE {schedule_id} ACTION EVENT {event_id}",
    "schedule_delete_action": "DELETE SCHEDULE {schedule_id} ACTION",
    "schedule_start": "SET SCHEDULE {schedule_id} START",
    "schedule_stop": "SET SCHEDULE {schedule_id} STOP",
    # Configuration presets (non-lifecycle)
    "config_preset_apply": "APPLY CONFIG PRESET {config_preset_id}",
    # Dante (controller-level, addressed by Dante device name)
    "dante_set_name": "SET DANTE DEV {devname} NAME {name}",
    "dante_set_srate": "SET DANTE DEV {devname} SRATE {rate}",
    "dante_set_encoding": "SET DANTE DEV {devname} ENC {encoding}",
    "dante_set_latency": "SET DANTE DEV {devname} LATENCY {latency}",
    "dante_preferred": "SET DANTE DEV {devname} PREFERRED {state}",
    "dante_aes67": "SET DANTE DEV {devname} AES67 {state}",
    "dante_aes67_prefix": "SET DANTE DEV {devname} AES67 PREFIX {prefix}",
    "dante_reboot": "SET DANTE DEV {devname} REBOOT {mode}",
    "dante_txchn_name": "SET DANTE DEV {devname} {flow} TXCHN {channel} NAME {name}",
    "dante_txflow_add": "SET DANTE DEV {devname} {flow} TXFLOW {name} ID {flow_id} SLOT {slot}",
    "dante_txflow_delete": "SET DANTE DEV {devname} {flow} TXFLOW {flow_id} DELETE",
    "dante_rxchn_name": "SET DANTE DEV {devname} {flow} RXCHN {channel} NAME {name}",
    "dante_rxchn_subscribe": (
        "SET DANTE DEV {devname} {flow} RXCHN {channel} SOURCE {txdev} CHN {src_channel}"
    ),
    "dante_clear_config": "SET DANTE DEV {devname} CLEAR CONFIG {scope}",
    "dante_interface_static": (
        "SET DANTE DEV {devname} INTERFACE {intf} STATIC IP {ip} "
        "MASK {mask} GW {gateway} DNS {dns}"
    ),
    "dante_interface_dynamic": "SET DANTE DEV {devname} INTERFACE {intf} DYNAMIC",
    "dante_search": "DANTE DEV SEARCH",
    "dante_event_clear": "SET DANTE EVENT CLEAR",
    # Dante presets (non-lifecycle)
    "dante_preset_set_name": "SET DANTE PRESET {dante_preset_id} NAME {name}",
    "dante_preset_apply": "APPLY DANTE PRESET {dante_preset_id}",
    # Device management
    "search_reset": "SEARCH RESET",
    "add_dev_enc": "ADD DEV {dev} ENC {encoder_id}",
    "add_dev_dec": "ADD DEV {dev} DEC {decoder_id}",
    "add_dev_reset": "ADD DEV RESET",
    # GPIO (controller)
    "gpio_dir": "SET GPIO {gpio} DIR {direction}",
    "gpio_level": "SET GPIO {gpio} LEVEL {level}",
    # Network (controller)
    "net_dhcp": "SET NETWORK {lan} DHCP {state}",
    "net_static_ip": "SET NETWORK {lan} STATIC IP {ip}",
    "net_static_gateway": "SET NETWORK {lan} STATIC GATEWAY {gateway}",
    "net_static_mask": "SET NETWORK {lan} STATIC MASK {mask}",
    "net_reboot": "SET NETWORK REBOOT",
    "net_telnet": "SET NETWORK TELNET {state}",
    "net_telnet_port": "SET NETWORK TELNET PORT {port}",
    "net_ssh": "SET NETWORK SSH {state}",
    "net_ssh_port": "SET NETWORK SSH PORT {port}",
    "net_https": "SET NETWORK HTTPS {state}",
    "net_hostname": "SET NETWORK HOSTNAME {hostname}",
    "net_dns": "SET NETWORK DNS MODE {mode} PREFER {prefer} BACKUP {backup} DEV {lan}",
    # Date / time
    "set_date": "SET DATE {datetime}",
    "set_ntp_server": "SET NTP SERVER {address}",
}

# Lifecycle commands: send the wire, then mutate the platform child registry.
_LIFECYCLE_COMMANDS: dict[str, dict[str, Any]] = {
    "enc_delete": {
        "template": "SET ENC {encoder_id} DELETE", "child_type": "encoder",
        "action": "deregister", "id_param": "encoder_id",
    },
    "enc_set_id": {
        "template": "SET ENC {encoder_id} ID {new_id}", "child_type": "encoder",
        "action": "renumber", "id_param": "encoder_id", "new_id_param": "new_id",
    },
    "dec_delete": {
        "template": "SET DEC {decoder_id} DELETE", "child_type": "decoder",
        "action": "deregister", "id_param": "decoder_id",
    },
    "dec_set_id": {
        "template": "SET DEC {decoder_id} ID {new_id}", "child_type": "decoder",
        "action": "renumber", "id_param": "decoder_id", "new_id_param": "new_id",
    },
    "wall_create": {
        "template": "CREATE WALL HANDLE {wall_id}", "child_type": "video_wall",
        "action": "register", "id_param": "wall_id",
    },
    "wall_delete": {
        "template": "DELETE WALL HANDLE {wall_id}", "child_type": "video_wall",
        "action": "deregister", "id_param": "wall_id",
    },
    "group_create": {
        "template": "CREATE GROUP HANDLE {group_id}", "child_type": "group",
        "action": "register", "id_param": "group_id",
    },
    "group_delete": {
        "template": "DELETE GROUP HANDLE {group_id}", "child_type": "group",
        "action": "deregister", "id_param": "group_id",
    },
    "event_create": {
        "template": "CREATE EVENT HANDLE {event_id}", "child_type": "event",
        "action": "register", "id_param": "event_id",
    },
    "event_delete": {
        "template": "DELETE EVENT HANDLE {event_id}", "child_type": "event",
        "action": "deregister", "id_param": "event_id",
    },
    "schedule_create": {
        "template": "CREATE SCHEDULE HANDLE {schedule_id}", "child_type": "schedule",
        "action": "register", "id_param": "schedule_id",
    },
    "schedule_delete": {
        "template": "DELETE SCHEDULE HANDLE {schedule_id}", "child_type": "schedule",
        "action": "deregister", "id_param": "schedule_id",
    },
    "media_add": {
        "template": "ADD MEDIA HANDLE {media_id}", "child_type": "media",
        "action": "register", "id_param": "media_id",
    },
    "media_set_id": {
        "template": "SET MEDIA {media_id} ID {new_id}", "child_type": "media",
        "action": "renumber", "id_param": "media_id", "new_id_param": "new_id",
    },
    "media_delete": {
        "template": "SET MEDIA {media_id} DELETE", "child_type": "media",
        "action": "deregister", "id_param": "media_id",
    },
    "dante_preset_create": {
        "template": "CREATE DANTE PRESET HANDLE {dante_preset_id}",
        "child_type": "dante_preset", "action": "register", "id_param": "dante_preset_id",
    },
    "dante_preset_delete": {
        "template": "DELETE DANTE PRESET HANDLE {dante_preset_id}",
        "child_type": "dante_preset", "action": "deregister", "id_param": "dante_preset_id",
    },
    "config_preset_save": {
        "template": "SAVE CONFIG PRESET {config_preset_id} NAME {name}",
        "child_type": "config_preset", "action": "register", "id_param": "config_preset_id",
    },
    "config_preset_delete": {
        "template": "DELETE CONFIG PRESET {config_preset_id}",
        "child_type": "config_preset", "action": "deregister", "id_param": "config_preset_id",
    },
}

# Destructive commands that require a 'Yes' confirmation (handled by
# _send_with_confirm). Mapped to their base wire command.
_RESET_CONFIRM: dict[str, str] = {
    "reset_system_confirm": "SET RESET",
    "reset_network_confirm": "SET RESET NETWORK",
    "reset_all_confirm": "SET RESET ALL",
}

# Wire code -> child enum value for media source type (the SET command takes the
# numeric code; the child state var carries the human label).
_MEDIA_TYPE_CODE = {"01": "SAMBA", "02": "NFS", "03": "FTP"}

# Optimistic child-state writes applied after a SET command succeeds, for the
# device settings the controller has no GET read-back for (so the IDE doesn't
# show them permanently blank). Maps command ->
# (child_type, id_param, builder(params) -> {state_var: value}).
_POST_SET_STATE: dict[str, tuple[str, str, Any]] = {
    "dec_output_freeze": ("decoder", "decoder_id", lambda p: {"video_freeze": p["state"] == "ON"}),
    "dec_output_osd": ("decoder", "decoder_id", lambda p: {"osd": p["state"] == "ON"}),
    "dec_ull": ("decoder", "decoder_id", lambda p: {"ull": p["state"] == "ON"}),
    "dec_dante_audio_source": ("decoder", "decoder_id", lambda p: {"dante_audio_source": p["source"]}),
    "dec_arp": ("decoder", "decoder_id", lambda p: {"arp": p["path"]}),
    "dec_earc_downgrade": ("decoder", "decoder_id", lambda p: {"earc_downgrade": p["state"] == "ON"}),
    "media_set_name": ("media", "media_id", lambda p: {"name": p["name"]}),
    "media_set_type": ("media", "media_id",
                       lambda p: {"media_type": _MEDIA_TYPE_CODE.get(p["media_type"], p["media_type"])}),
    "media_set_addr_file": ("media", "media_id",
                            lambda p: {"address": p["address"], "file": p["file"]}),
}


def _build_commands() -> dict[str, dict[str, Any]]:
    """Build the DRIVER_INFO['commands'] dict (labels, params, help) that the
    IDE renders. Wire formats live in _COMMAND_TEMPLATES / _LIFECYCLE_COMMANDS.
    """
    onoff = {"type": "enum", "values": ["ON", "OFF"], "required": True}

    def enc_id(label="Encoder"):
        return {"type": "child_id", "child_type": "encoder", "required": True, "label": label}

    def dec_id(label="Decoder"):
        return {"type": "child_id", "child_type": "decoder", "required": True, "label": label}

    cmds: dict[str, dict[str, Any]] = {
        # ── System ──
        # Answered its next connection 21 s after SET REBOOT and 25 s after
        # the hostname change (FW 1.10.11), and says to allow about 40.
        "reboot_controller": {"label": "Reboot Controller", "params": {},
                              "restarts_device_for": 60,
                              "help": "Reboot the controller."},
        "set_rs232_baud": {
            "label": "Set RS-232 Baud", "params": {
                "baud": {"type": "enum", "values": _BAUD_CHOICES, "required": True},
            }, "help": "Set the controller RS-232 baud rate."},
        "reset_system_confirm": {"label": "Factory Reset: System Settings", "params": {},
                                 "help": "Resets the controller's system settings to their factory defaults.",
                                 "confirm": "Resets the controller's system settings to their factory defaults."},
        "reset_network_confirm": {"label": "Factory Reset: Network Settings", "params": {},
                                  "help": "Resets the controller's network settings to their factory defaults, so it may come back on a different address.",
                                  "confirm": "Resets the controller's network settings to their factory defaults, so it may come back on a different address."},
        "reset_all_confirm": {"label": "Factory Reset: System + Network", "params": {},
                              "help": "Resets all of the controller's settings, system and network, to their factory defaults.",
                              "confirm": "Resets all of the controller's settings, system and network, to their factory defaults."},

        # ── Encoder ──
        "enc_set_name": {"label": "Encoder: Set Name", "params": {
            "encoder_id": enc_id(), "name": {"type": "string", "required": True}},
            "help": "Set an encoder's name (max 32 chars)."},
        "enc_set_id": {"label": "Encoder: Renumber", "params": {
            "encoder_id": enc_id(), "new_id": {"type": "integer", "required": True, "min": 1,
                                               "max": ENC_MAX, "label": "New ID"}},
            "help": "Change an encoder's index ID."},
        "enc_delete": {"label": "Encoder: Delete", "params": {"encoder_id": enc_id()},
                       "help": "Remove an encoder from the controller config.",
                       "confirm": "Removes the encoder from the system configuration."},
        "enc_switch_arc": {"label": "Encoder: Route ARC", "params": {
            "encoder_id": enc_id(), "decoder_id": dec_id("Decoder (0 = clear)")},
            "help": "Selects which decoder the encoder takes its ARC/eARC return "
                    "audio from. Decoder 0 clears the selection."},
        "enc_led": {"label": "Encoder: Power LED Flash", "params": {
            "encoder_id": enc_id(), "state": onoff},
            "help": "Starts (On) or stops (Off) flashing the encoder's front-panel "
                    "power LED; Off leaves it steady."},
        "enc_multicast": {"label": "Encoder: Multicast", "params": {
            "encoder_id": enc_id(), "state": onoff}, "help": "Multicast transmit on/off."},
        "enc_dante_bridge": {"label": "Encoder: Dante Bridge", "params": {
            "encoder_id": enc_id(), "state": onoff},
            "help": "When on, the encoder takes audio from the Dante network and "
                    "passes it into the system as the audio source for decoders "
                    "without Dante. Its HDMI loop output keeps its own audio."},
        "enc_dante_vlan": {"label": "Encoder: Dante VLAN", "params": {
            "encoder_id": enc_id(), "state": onoff},
            "help": "Turns Dante VLAN tagging on or off for the encoder."},
        "enc_dante_vlan_tag": {"label": "Encoder: Dante VLAN Tag", "params": {
            "encoder_id": enc_id(), "tag": {"type": "integer", "required": True, "min": 1, "max": 4095}},
            "help": "Sets the VLAN tag (1-4095) the encoder uses for Dante."},
        "enc_audio_stream": {"label": "Encoder: Audio Stream", "params": {
            "encoder_id": enc_id(), "stream": {"type": "enum", "values": ["DANTE", "AES67", "NONE"],
                                               "required": True}},
            "help": "Sets which network audio stream the encoder uses: Dante, AES67, or none."},
        "enc_audio_input": {"label": "Encoder: Audio Input", "params": {
            "encoder_id": enc_id(), "source": {"type": "enum", "values": ["HDMI", "ANA"],
                                               "required": True}},
            "help": "Selects the encoder's audio source: its HDMI input or "
                    "its analog L/R input. That audio feeds the encoder's "
                    "HDMI loop output and the decoders it is routed to."},
        "enc_edid_copy": {"label": "Encoder: Copy EDID from Decoder", "params": {
            "encoder_id": enc_id(), "decoder_id": dec_id()},
            "help": "Copies the EDID from the chosen decoder's display to the encoder."},
        "enc_edid_default": {"label": "Encoder: Set Default EDID", "params": {
            "encoder_id": enc_id(), "edid": {"type": "string", "required": True,
                                             "help": "EDID preset index (00-27 built-in, 101/102 user)."}},
            "help": "Sets the encoder's EDID to a built-in "
                    "preset (00-27) or a user EDID (101 or 102)."},
        "enc_ir_vol": {"label": "Encoder: IR Voltage", "params": {
            "encoder_id": enc_id(), "voltage": {"type": "enum", "values": ["5V", "12V"],
                                                "required": True}},
            "help": "Sets the encoder's IR voltage to 5 V or 12 V, to match the IR cable in use."},
        "enc_io_vol": {"label": "Encoder: IO Voltage", "params": {
            "encoder_id": enc_id(), "voltage": {"type": "enum", "values": ["5V", "12V"],
                                                "required": True}},
            "help": "Sets the voltage of the encoder's IO ports to 5 V or 12 V."},
        "enc_io_dir": {"label": "Encoder: IO Direction", "params": {
            "encoder_id": enc_id(), "port": {"type": "enum", "values": ["1", "2"], "required": True},
            "direction": {"type": "enum", "values": ["IN", "OUT"], "required": True}},
            "help": "Sets the encoder's IO port 1 or 2 as an input or an output."},
        "enc_io_out": {"label": "Encoder: IO Output Level", "params": {
            "encoder_id": enc_id(), "port": {"type": "enum", "values": ["1", "2"], "required": True},
            "level": {"type": "enum", "values": ["0", "1"], "required": True}},
            "help": "Drives the encoder's IO port 1 or 2 low (0) or "
                    "high (1). Works only on a port set as an output."},
        "enc_relay": {"label": "Encoder: Relay", "params": {
            "encoder_id": enc_id(), "relay": {"type": "enum", "values": ["1", "2"], "required": True},
            "state": {"type": "enum", "values": ["OPEN", "CLOSE"], "required": True}},
            "help": "Opens or closes the encoder's relay 1 or 2."},
        "enc_sac": {"label": "Encoder: Shared Audio Pin", "params": {
            "encoder_id": enc_id(), "mode": {"type": "enum", "values": ["ARC", "CEC", "OFF"],
                                             "required": True}},
            "help": "Sets the encoder's shared CEC/ARC pin to ARC, CEC, or off "
                    "(neither). The encoder reboots if the setting changes."},
        "enc_net": {"label": "Encoder: Network PHY", "params": {
            "encoder_id": enc_id(), "phy": {"type": "enum", "values": ["FIBER", "COPPER"],
                                            "required": True}},
            "help": "Selects the encoder's network port: fiber "
                    "or copper. Only on encoders that have both."},
        "enc_usbmode": {"label": "Encoder: USB Mode", "params": {
            "encoder_id": enc_id(), "mode": {"type": "enum", "values": ["AUTO", "HOST", "TYPEC"],
                                             "required": True}},
            "help": "Sets the encoder's USB mode: Auto, Host, or Type-C."},
        "enc_source": {"label": "Encoder: Video Source", "params": {
            "encoder_id": enc_id(), "source": {"type": "enum", "values": ["AUTO", "HDMI", "TYPEC"],
                                               "required": True}},
            "help": "Selects the encoder's video input: Auto, HDMI, or Type-C."},
        "enc_fan": {"label": "Encoder: Fan Speed", "params": {
            "encoder_id": enc_id(), "speed": {"type": "enum",
                                              "values": ["SILENT", "LOW", "STANDARD", "HIGH", "AUTO"],
                                              "required": True}},
            "help": "Sets the encoder's fan speed: Silent, Low, Standard, High, or Auto."},
        "enc_cec_send": {"label": "Encoder: Send CEC", "params": {
            "encoder_id": enc_id(), "data": {"type": "string", "required": True,
                                             "help": "Hex bytes, e.g. '40 04'."}},
            "help": "Sends a CEC message (hex bytes) from the encoder over HDMI."},
        "enc_ir_send": {"label": "Encoder: Send IR", "params": {
            "encoder_id": enc_id(), "data": {"type": "string", "required": True,
                                             "help": "Hex IR data."}},
            "help": "Sends an IR code (hex, CCF format) out of the encoder's IR port."},
        "enc_sendguest_ascii": {"label": "Encoder: Send Serial (ASCII)", "params": {
            "encoder_id": enc_id(), "message": {"type": "string", "required": True}},
            "help": "Sends a text message out of the encoder's RS-232 port."},
        "enc_sendguest_hex": {"label": "Encoder: Send Serial (Hex)", "params": {
            "encoder_id": enc_id(), "message": {"type": "string", "required": True}},
            "help": "Sends hex bytes out of the encoder's RS-232 port."},
        "enc_led_timeout": {"label": "Encoder: Flash LED (90s)", "params": {"encoder_id": enc_id()},
            "help": "Flashes the encoder's power LED for 90 seconds, then leaves it steady."},
        "enc_source_auto_priority": {"label": "Encoder: Auto Source Priority", "params": {
            "encoder_id": enc_id(), "priority": {"type": "enum", "values": ["NONE", "HDMI", "TYPEC"],
                                                 "required": True}},
            "help": "Sets which input the encoder prefers when its "
                    "video source is Auto: none, HDMI, or Type-C."},
        "enc_guest_config": {"label": "Encoder: Serial Guest Config", "params": {
            "encoder_id": enc_id(), "state": onoff, "baud": _baud(),
            "bits": {"type": "string", "required": True, "help": "Data/parity/stop, e.g. 8n1"}},
            "help": "Turns the encoder's RS-232 command relay (serial guest "
                    "mode) on or off and sets its baud rate and data format."},
        "enc_guest_start": {"label": "Encoder: Start Serial Guest", "params": {"encoder_id": enc_id()},
                            "help": "Enter interactive serial guest mode (exit with Exit Serial Guest)."},
        "enc_ipmode": {"label": "Encoder: IP Mode", "params": {
            "encoder_id": enc_id(), "mode": _ipmode_ds()},
            "help": "Sets the encoder to get its IP address from DHCP or use a static one. "
                    "Takes effect when the encoder's network restarts (Encoder: Reboot NIC)."},
        "enc_static_ip": {"label": "Encoder: Static IP", "params": {
            "encoder_id": enc_id(), "ip": _ipparam()},
            "help": "Sets the encoder's static IP address. Takes effect when "
                    "the encoder's network restarts (Encoder: Reboot NIC)."},
        "enc_static_gateway": {"label": "Encoder: Static Gateway", "params": {
            "encoder_id": enc_id(), "gateway": _ipparam("Gateway")},
            "help": "Sets the encoder's static gateway address. Takes effect "
                    "when the encoder's network restarts (Encoder: Reboot NIC)."},
        "enc_static_mask": {"label": "Encoder: Static Mask", "params": {
            "encoder_id": enc_id(), "mask": _ipparam("Subnet Mask")},
            "help": "Sets the encoder's static subnet mask. Takes effect when "
                    "the encoder's network restarts (Encoder: Reboot NIC)."},
        "enc_network_reboot": {"label": "Encoder: Reboot NIC", "params": {"encoder_id": enc_id()},
            "help": "Restarts the encoder's network connection and applies its new network "
                    "settings. The encoder drops off the network until it reconnects."},
        "enc_lanmode": {"label": "Encoder: LAN Mode", "params": {
            "encoder_id": enc_id(), "lanmode": {"type": "enum", "values": ["1", "2"], "required": True}},
            "help": "Sets the encoder's LAN mode: 1 carries video and Dante "
                    "audio on the LAN1 (PoE) port, 2 moves Dante audio to "
                    "the LAN2 port. The encoder reboots to apply it."},
        "enc_lan2_ipmode": {"label": "Encoder: LAN2 IP Mode", "params": {
            "encoder_id": enc_id(), "mode": _ipmode_ds()},
            "help": "Sets the encoder's LAN2 port to get its "
                    "address from DHCP or use a static one."},
        "enc_lan2_static_ip": {"label": "Encoder: LAN2 Static IP", "params": {
            "encoder_id": enc_id(), "ip": _ipparam()},
            "help": "Sets the static IP address of the encoder's LAN2 port."},
        "enc_lan2_static_gateway": {"label": "Encoder: LAN2 Static Gateway", "params": {
            "encoder_id": enc_id(), "gateway": _ipparam("Gateway")},
            "help": "Sets the static gateway address of the encoder's LAN2 port."},
        "enc_lan2_static_mask": {"label": "Encoder: LAN2 Static Mask", "params": {
            "encoder_id": enc_id(), "mask": _ipparam("Subnet Mask")},
            "help": "Sets the static subnet mask of the encoder's LAN2 port."},
        "enc_preset_ipmode": {"label": "Encoder Preset: IP Mode", "params": {"mode": _ipmode_012()},
            "help": "Sets the IP mode (Auto IP, DHCP, or static) the controller gives encoders "
                    "when they are added to the system. Saved by Encoder Preset: Apply."},
        "enc_preset_start_ip": {"label": "Encoder Preset: Start IP", "params": {"ip": _ipparam()},
            "help": "Sets the first address of the range the controller gives encoders "
                    "when they are added to the system. Saved by Encoder Preset: Apply."},
        "enc_preset_end_ip": {"label": "Encoder Preset: End IP", "params": {"ip": _ipparam()},
            "help": "Sets the last address of the range the controller gives encoders "
                    "when they are added to the system. Saved by Encoder Preset: Apply."},
        "enc_preset_gw": {"label": "Encoder Preset: Gateway", "params": {"gateway": _ipparam("Gateway")},
            "help": "Sets the gateway address the controller gives encoders when "
                    "they are added to the system. Saved by Encoder Preset: Apply."},
        "enc_preset_sm": {"label": "Encoder Preset: Subnet Mask", "params": {"mask": _ipparam("Subnet Mask")},
            "help": "Sets the subnet mask the controller gives encoders when they "
                    "are added to the system. Saved by Encoder Preset: Apply."},
        "enc_preset_apply": {"label": "Encoder Preset: Apply", "params": {},
            "help": "Saves the encoder address preset (IP mode, address range, gateway, "
                    "and mask) that the controller uses for encoders added to the system."},
        "enc_reboot": {"label": "Encoder: Reboot", "params": {"encoder_id": enc_id()},
            "help": "Reboots the encoder; its video to every decoder drops until it is back."},
        "enc_reset": {"label": "Encoder: Factory Reset", "params": {"encoder_id": enc_id()},
            "help": "Resets the encoder to factory settings, erasing its configuration.",
            "confirm": "Returns the encoder to its factory settings, erasing its configuration."},

        # ── Decoder ──
        "dec_set_name": {"label": "Decoder: Set Name", "params": {
            "decoder_id": dec_id(), "name": {"type": "string", "required": True}},
            "help": "Renames the decoder (up to 32 characters)."},
        "dec_set_id": {"label": "Decoder: Renumber", "params": {
            "decoder_id": dec_id(), "new_id": {"type": "integer", "required": True, "min": 1,
                                               "max": DEC_MAX, "label": "New ID"}},
            "help": "Changes the decoder's ID number (1-762). "
                    "The new ID must not already be in use."},
        "dec_delete": {"label": "Decoder: Delete", "params": {"decoder_id": dec_id()},
            "help": "Removes the decoder from the system configuration.",
            "confirm": "Removes the decoder from the system configuration."},
        "dec_route": {"label": "Decoder: Route Source", "params": {
            "decoder_id": dec_id(), "encoder_id": enc_id("Encoder (0 = clear/follow)"),
            "signal": {"type": "enum", "values": SIGNAL_TYPES, "required": True}},
            "help": "Routes the chosen encoder to the decoder, for every signal (ALL) or one "
                    "signal only. Video, audio, IR, RS-232, USB, or CEC routed alone stays on "
                    "that encoder when ALL is routed later; route it to encoder 0 to have it "
                    "follow ALL again. With ALL, encoder 0 clears the route. "
                    "For MEDIA, enter a media source's ID instead of an encoder's."},
        "dec_led": {"label": "Decoder: Power LED Flash", "params": {
            "decoder_id": dec_id(), "state": onoff},
            "help": "Starts (On) or stops (Off) flashing the decoder's "
                    "front-panel power LED; Off leaves it steady."},
        "dec_multicast": {"label": "Decoder: Multicast", "params": {
            "decoder_id": dec_id(), "state": onoff},
            "help": "Turns multicast on or off for the decoder (off is unicast)."},
        "dec_ull": {"label": "Decoder: Ultra Low Latency", "params": {
            "decoder_id": dec_id(), "state": onoff},
            "help": "Turns ultra low latency mode on or off for the decoder."},
        "dec_audio_stream": {"label": "Decoder: Audio Stream", "params": {
            "decoder_id": dec_id(), "stream": {"type": "enum", "values": ["DANTE", "AES67", "NONE"],
                                               "required": True}},
            "help": "Sets which network audio stream the decoder uses: Dante, AES67, or none."},
        "dec_dante_bridge": {"label": "Decoder: Dante Bridge", "params": {
            "decoder_id": dec_id(), "state": onoff},
            "help": "When on, the decoder passes the audio it receives "
                    "onto the Dante network, so Dante devices can use it."},
        "dec_dante_vlan": {"label": "Decoder: Dante VLAN", "params": {
            "decoder_id": dec_id(), "state": onoff},
            "help": "Turns Dante VLAN tagging on or off for the decoder."},
        "dec_dante_vlan_tag": {"label": "Decoder: Dante VLAN Tag", "params": {
            "decoder_id": dec_id(), "tag": {"type": "integer", "required": True, "min": 1, "max": 4095}},
            "help": "Sets the VLAN tag (1-4095) the decoder uses for Dante."},
        "dec_dante_audio_source": {"label": "Decoder: Dante Audio Source", "params": {
            "decoder_id": dec_id(), "source": {"type": "enum", "values": ["DANTE", "NATIVE"],
                                               "required": True}},
            "help": "Chooses the audio on the decoder's HDMI and analog outputs: Native (the "
                    "system's own audio stream) or Dante (audio from the Dante network)."},
        "dec_output": {"label": "Decoder: Output", "params": {
            "decoder_id": dec_id(), "state": onoff}, "help": "HDMI output on/off."},
        "dec_output_freeze": {"label": "Decoder: Output Freeze", "params": {
            "decoder_id": dec_id(), "state": onoff},
            "help": "Freezes the picture on the decoder's output, or unfreezes it."},
        "dec_output_mute": {"label": "Decoder: Output Mute", "params": {
            "decoder_id": dec_id(), "state": onoff},
            "help": "Mutes the decoder's HDMI output to a black screen, or unmutes it."},
        "dec_output_osd": {"label": "Decoder: ID OSD", "params": {
            "decoder_id": dec_id(), "state": onoff},
            "help": "Shows or hides the decoder's ID on its display."},
        "dec_output_resolution": {"label": "Decoder: Output Resolution", "params": {
            "decoder_id": dec_id(), "resolution": {"type": "string", "required": True,
                                                   "help": "Resolution index (00-17)."}},
            "help": "Sets the resolution the decoder sends to its "
                    "display: 00 Bypass, or a fixed resolution (01-17)."},
        "dec_output_colorspace": {"label": "Decoder: Output Color Space", "params": {
            "decoder_id": dec_id(), "colorspace": {"type": "enum",
                                                   "values": ["00", "01", "02", "03"],
                                                   "required": True,
                                                   "help": "00:RGB 01:YUV444 02:YUV422 03:YUV420. "
                                                           "YUV420 needs a 4K50/4K60 output; requires "
                                                           "endpoint firmware that supports it (older "
                                                           "firmware returns 'does not support this command')."}},
            "help": "Sets the color space of the decoder's output: RGB, YUV "
                    "4:4:4, YUV 4:2:2, or YUV 4:2:0 (4:2:0 only at 4K50 or 4K60)."},
        "dec_output_rotate": {"label": "Decoder: Output Rotate", "params": {
            "decoder_id": dec_id(), "rotate": {"type": "enum", "values": _ROTATE_CHOICES,
                                               "required": True, "help": "Degrees."}},
            "help": "Rotates the decoder's picture by 0, 90, 180, or 270 degrees. "
                    "A rotation replaces any flip."},
        "dec_output_flip": {"label": "Decoder: Output Flip", "params": {
            "decoder_id": dec_id(), "flip": {"type": "enum", "values": ["HOR", "VER", "OFF"],
                                             "required": True}},
            "help": "Flips the decoder's picture horizontally or vertically, or turns "
                    "flipping off. A flip replaces any rotation, and OFF clears both."},
        "dec_mode": {"label": "Decoder: Output Mode", "params": {
            "decoder_id": dec_id(), "mode": {"type": "enum", "values": ["MX", "VW"], "required": True}},
            "help": "For a decoder in a video wall, switches between showing the whole image "
                    "(MX, matrix) and its own part of the wall image (VW, video wall)."},
        "dec_ir_vol": {"label": "Decoder: IR Voltage", "params": {
            "decoder_id": dec_id(), "voltage": {"type": "enum", "values": ["5V", "12V"],
                                                "required": True}},
            "help": "Sets the decoder's IR voltage to 5 V or 12 V, to match the IR cable in use."},
        "dec_io_vol": {"label": "Decoder: IO Voltage", "params": {
            "decoder_id": dec_id(), "voltage": {"type": "enum", "values": ["5V", "12V"],
                                                "required": True}},
            "help": "Sets the voltage of the decoder's IO ports to 5 V or 12 V."},
        "dec_io_dir": {"label": "Decoder: IO Direction", "params": {
            "decoder_id": dec_id(), "port": {"type": "enum", "values": ["1", "2"], "required": True},
            "direction": {"type": "enum", "values": ["IN", "OUT"], "required": True}},
            "help": "Sets the decoder's IO port 1 or 2 as an input or an output."},
        "dec_io_out": {"label": "Decoder: IO Output Level", "params": {
            "decoder_id": dec_id(), "port": {"type": "enum", "values": ["1", "2"], "required": True},
            "level": {"type": "enum", "values": ["0", "1"], "required": True}},
            "help": "Drives the decoder's IO port 1 or 2 low (0) or "
                    "high (1). Works only on a port set as an output."},
        "dec_relay": {"label": "Decoder: Relay", "params": {
            "decoder_id": dec_id(), "relay": {"type": "enum", "values": ["1", "2"], "required": True},
            "state": {"type": "enum", "values": ["OPEN", "CLOSE"], "required": True}},
            "help": "Opens or closes the decoder's relay 1 or 2."},
        "dec_arp": {"label": "Decoder: Audio Return Path", "params": {
            "decoder_id": dec_id(), "path": {"type": "enum", "values": ["ARC", "SPDIF"],
                                             "required": True}},
            "help": "Chooses where the decoder's return audio comes from: the "
                    "display's ARC/eARC on HDMI, or the decoder's S/PDIF input. "
                    "Works only when the decoder's shared pin is set to ARC."},
        "dec_earc_downgrade": {"label": "Decoder: eARC Downgrade", "params": {
            "decoder_id": dec_id(), "state": onoff},
            "help": "When on, the decoder returns audio as ARC instead of eARC, for an "
                    "ARC-only amplifier on the encoder's HDMI input. It also applies "
                    "to every encoder that takes its return audio from this decoder."},
        "dec_sac": {"label": "Decoder: Shared Audio Pin", "params": {
            "decoder_id": dec_id(), "mode": {"type": "enum", "values": ["ARC", "CEC", "OFF"],
                                             "required": True}},
            "help": "Sets the decoder's shared CEC/ARC pin to ARC, CEC, or off "
                    "(neither). The decoder reboots if the setting changes."},
        "dec_net": {"label": "Decoder: Network PHY", "params": {
            "decoder_id": dec_id(), "phy": {"type": "enum", "values": ["FIBER", "COPPER"],
                                            "required": True}},
            "help": "Selects the decoder's network port: fiber "
                    "or copper. Only on decoders that have both."},
        "dec_usb_data": {"label": "Decoder: USB Data", "params": {
            "decoder_id": dec_id(), "state": onoff},
            "help": "Allows (on) or blocks (off) USB storage and cameras on the "
                    "decoder's USB route. Keyboards and mice pass either way. The "
                    "decoder restarts to apply it, which takes about 40 seconds."},
        "dec_cec_send": {"label": "Decoder: Send CEC", "params": {
            "decoder_id": dec_id(), "data": {"type": "string", "required": True}},
            "help": "Sends a CEC message (hex bytes) from the decoder to its display over HDMI."},
        "dec_ir_send": {"label": "Decoder: Send IR", "params": {
            "decoder_id": dec_id(), "data": {"type": "string", "required": True}},
            "help": "Sends an IR code (hex, CCF format) out of the decoder's IR port."},
        "dec_hotkey_del": {"label": "Decoder: Delete Hotkey", "params": {
            "decoder_id": dec_id(), "hotkey": {"type": "integer", "required": True, "min": 1, "max": 20}},
            "help": "Deletes one of the decoder's KVM hotkeys (1-20).",
            "confirm": "Deletes this KVM hotkey from the decoder."},
        "dec_sendguest_ascii": {"label": "Decoder: Send Serial (ASCII)", "params": {
            "decoder_id": dec_id(), "message": {"type": "string", "required": True}},
            "help": "Sends a text message out of the decoder's RS-232 port."},
        "dec_sendguest_hex": {"label": "Decoder: Send Serial (Hex)", "params": {
            "decoder_id": dec_id(), "message": {"type": "string", "required": True}},
            "help": "Sends hex bytes out of the decoder's RS-232 port."},
        "dec_led_timeout": {"label": "Decoder: Flash LED (90s)", "params": {"decoder_id": dec_id()},
            "help": "Flashes the decoder's power LED for 90 seconds, then leaves it steady."},
        "dec_hotkey": {"label": "Decoder: Set KVM Hotkey", "params": {
            "decoder_id": dec_id(),
            "hotkey": {"type": "integer", "required": True, "min": 1, "max": 20, "label": "Hotkey #"},
            "k0": {"type": "enum", "values": ["01", "02", "03", "04", "05", "06", "07", "08", "09"],
                   "required": True, "label": "Modifier",
                   "help": "01:LCtrl 02:RCtrl 03:LShift 04:RShift 05:LAlt 06:RAlt "
                           "07:LCtrl+LShift 08:LCtrl+LAlt 09:LShift+LAlt"},
            "k1": {"type": "string", "required": True, "label": "Key",
                   "help": "A letter, a digit, or one of ' , - . / ; = [ \\ ] `. "
                           "Enter 32 for the space bar."},
            "action": {"type": "enum", "values": ["PULL", "PUSH"], "required": True},
            "src": {"type": "integer", "required": True, "label": "Source ID",
                    "help": "Encoder or decoder ID"}},
            "help": "Sets one of the decoder's 20 KVM hotkeys. Pressing the modifier "
                    "and key together three times within a second on the decoder's "
                    "keyboard either switches this decoder to the chosen source "
                    "(Pull) or sends its source to the chosen decoder (Push)."},
        "dec_guest_config": {"label": "Decoder: Serial Guest Config", "params": {
            "decoder_id": dec_id(), "state": onoff, "baud": _baud(),
            "bits": {"type": "string", "required": True, "help": "Data/parity/stop, e.g. 8n1"}},
            "help": "Turns the decoder's RS-232 command relay (serial guest mode) "
                    "on or off and sets its baud rate and data format. While it "
                    "is on, the decoder's locked signal routing is disabled."},
        "dec_guest_start": {"label": "Decoder: Start Serial Guest", "params": {"decoder_id": dec_id()},
                            "help": "Enter interactive serial guest mode (exit with Exit Serial Guest)."},
        "dec_ipmode": {"label": "Decoder: IP Mode", "params": {
            "decoder_id": dec_id(), "mode": _ipmode_ds()},
            "help": "Sets the decoder to get its IP address from DHCP or use a static one. "
                    "Takes effect when the decoder's network restarts (Decoder: Reboot NIC)."},
        "dec_static_ip": {"label": "Decoder: Static IP", "params": {
            "decoder_id": dec_id(), "ip": _ipparam()},
            "help": "Sets the decoder's static IP address. Takes effect when "
                    "the decoder's network restarts (Decoder: Reboot NIC)."},
        "dec_static_gateway": {"label": "Decoder: Static Gateway", "params": {
            "decoder_id": dec_id(), "gateway": _ipparam("Gateway")},
            "help": "Sets the decoder's static gateway address. Takes effect "
                    "when the decoder's network restarts (Decoder: Reboot NIC)."},
        "dec_static_mask": {"label": "Decoder: Static Mask", "params": {
            "decoder_id": dec_id(), "mask": _ipparam("Subnet Mask")},
            "help": "Sets the decoder's static subnet mask. Takes effect when "
                    "the decoder's network restarts (Decoder: Reboot NIC)."},
        "dec_network_reboot": {"label": "Decoder: Reboot NIC", "params": {"decoder_id": dec_id()},
            "help": "Restarts the decoder's network connection and applies its new network "
                    "settings. The decoder drops off the network until it reconnects."},
        "dec_lanmode": {"label": "Decoder: LAN Mode", "params": {
            "decoder_id": dec_id(), "lanmode": {"type": "enum", "values": ["1", "2"], "required": True}},
            "help": "Sets the decoder's LAN mode: 1 carries video and Dante "
                    "audio on the LAN1 (PoE) port, 2 moves Dante audio to "
                    "the LAN2 port. The decoder reboots to apply it."},
        "dec_lan2_ipmode": {"label": "Decoder: LAN2 IP Mode", "params": {
            "decoder_id": dec_id(), "mode": _ipmode_ds()},
            "help": "Sets the decoder's LAN2 port to get its "
                    "address from DHCP or use a static one."},
        "dec_lan2_static_ip": {"label": "Decoder: LAN2 Static IP", "params": {
            "decoder_id": dec_id(), "ip": _ipparam()},
            "help": "Sets the static IP address of the decoder's LAN2 port."},
        "dec_lan2_static_gateway": {"label": "Decoder: LAN2 Static Gateway", "params": {
            "decoder_id": dec_id(), "gateway": _ipparam("Gateway")},
            "help": "Sets the static gateway address of the decoder's LAN2 port."},
        "dec_lan2_static_mask": {"label": "Decoder: LAN2 Static Mask", "params": {
            "decoder_id": dec_id(), "mask": _ipparam("Subnet Mask")},
            "help": "Sets the static subnet mask of the decoder's LAN2 port."},
        "dec_preset_ipmode": {"label": "Decoder Preset: IP Mode", "params": {"mode": _ipmode_012()},
            "help": "Sets the IP mode (Auto IP, DHCP, or static) the controller gives decoders "
                    "when they are added to the system. Saved by Decoder Preset: Apply."},
        "dec_preset_start_ip": {"label": "Decoder Preset: Start IP", "params": {"ip": _ipparam()},
            "help": "Sets the first address of the range the controller gives decoders "
                    "when they are added to the system. Saved by Decoder Preset: Apply."},
        "dec_preset_end_ip": {"label": "Decoder Preset: End IP", "params": {"ip": _ipparam()},
            "help": "Sets the last address of the range the controller gives decoders "
                    "when they are added to the system. Saved by Decoder Preset: Apply."},
        "dec_preset_gw": {"label": "Decoder Preset: Gateway", "params": {"gateway": _ipparam("Gateway")},
            "help": "Sets the gateway address the controller gives decoders when "
                    "they are added to the system. Saved by Decoder Preset: Apply."},
        "dec_preset_sm": {"label": "Decoder Preset: Subnet Mask", "params": {"mask": _ipparam("Subnet Mask")},
            "help": "Sets the subnet mask the controller gives decoders when they "
                    "are added to the system. Saved by Decoder Preset: Apply."},
        "dec_preset_apply": {"label": "Decoder Preset: Apply", "params": {},
            "help": "Saves the decoder address preset (IP mode, address range, gateway, "
                    "and mask) that the controller uses for decoders added to the system."},
        "dec_reboot": {"label": "Decoder: Reboot", "params": {"decoder_id": dec_id()},
            "help": "Reboots the decoder; its output drops until it is back."},
        "dec_reset": {"label": "Decoder: Factory Reset", "params": {"decoder_id": dec_id()},
            "help": "Resets the decoder to factory settings, erasing its configuration.",
            "confirm": "Returns the decoder to its factory settings, erasing its configuration."},
        "exit_guest": {"label": "Exit Serial Guest Mode", "params": {},
                       "help": "Exit encoder/decoder RS-232 guest mode."},

        # ── Video wall ──
        "wall_create": {"label": "Video Wall: Create", "params": {
            "wall_id": {"type": "integer", "required": True, "min": 1, "max": HDL_MAX, "label": "Wall"}},
            "help": "Creates a video wall with this ID on the controller."},
        "wall_delete": {"label": "Video Wall: Delete", "params": {
            "wall_id": {"type": "integer", "required": True, "min": 1, "max": HDL_MAX, "label": "Wall"}},
            "help": "Deletes the video wall from the controller.",
            "confirm": "Deletes the video wall from the controller."},
        "wall_set_name": {"label": "Video Wall: Set Name", "params": {
            "wall_id": _wall_id(), "name": {"type": "string", "required": True}},
            "help": "Renames the video wall."},
        "wall_set_size": {"label": "Video Wall: Set Size", "params": {
            "wall_id": _wall_id(), "columns": {"type": "integer", "required": True, "min": 1, "max": 9},
            "rows": {"type": "integer", "required": True, "min": 1, "max": 9}},
            # Sizing a wall that has a name and presets clears both (FW 1.10.11
            # answers "Create video wall 9: NULL." and lists Preset 1 alone).
            "help": "Sets the wall's columns and rows. The controller starts the wall "
                    "over at the new size, so name it and set up its presets afterwards.",
            "confirm": "Starts the video wall over at this size, clearing its name and presets."},
        "wall_set_dec": {"label": "Video Wall: Place Decoder", "params": {
            "wall_id": _wall_id(), "decoder_id": dec_id("Decoder (0 = remove)"),
            "h": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Column"},
            "v": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Row"}},
            "help": "Places the decoder at a column and row of the "
                    "video wall. Decoder 0 empties that position."},
        "wall_create_preset": {"label": "Video Wall: Create Preset", "params": {
            "wall_id": _wall_id(), "preset": _preset()},
            "help": "Creates a preset (1-9) for the video wall."},
        "wall_delete_preset": {"label": "Video Wall: Delete Preset", "params": {
            "wall_id": _wall_id(), "preset": _preset()},
            "help": "Deletes one of the video wall's presets.",
            "confirm": "Deletes this video wall preset."},
        "wall_set_preset_name": {"label": "Video Wall: Set Preset Name", "params": {
            "wall_id": _wall_id(), "preset": _preset(), "name": {"type": "string", "required": True}},
            "help": "Renames one of the video wall's presets."},
        "wall_apply_preset": {"label": "Video Wall: Apply Preset", "params": {
            "wall_id": _wall_id(), "preset": _preset()},
            "help": "Switches the video wall to the chosen preset: "
                    "the screen layout and the sources saved in it."},
        "wall_preset_class": {"label": "Video Wall: Preset Class Cell", "params": {
            "wall_id": _wall_id(), "preset": _preset(), "cls": _cls(),
            "h": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Column"},
            "v": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Row"}},
            "help": "In a video wall preset, assigns the screen at this column and row to a "
                    "class (A-G). Screens in the same class show one image spread across them."},
        "wall_preset_class_source": {"label": "Video Wall: Preset Class Source", "params": {
            "wall_id": _wall_id(), "preset": _preset(), "cls": _cls(), "encoder_id": enc_id()},
            "help": "In a video wall preset, sets which encoder "
                    "a class (A-G) shows. Encoder 0 clears it."},
        "wall_preset_matrix": {"label": "Video Wall: Preset Matrix Cell", "params": {
            "wall_id": _wall_id(), "preset": _preset(),
            "h": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Column"},
            "v": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Row"}},
            "help": "In a video wall preset, sets the screen at this column "
                    "and row to matrix mode, showing a whole image of its own."},
        "wall_preset_matrix_source": {"label": "Video Wall: Preset Matrix Source", "params": {
            "wall_id": _wall_id(), "preset": _preset(),
            "h": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Column"},
            "v": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Row"},
            "encoder_id": enc_id()},
            "help": "In a video wall preset, sets which encoder the matrix-mode "
                    "screen at this column and row shows. Encoder 0 clears it."},
        "wall_bezel_width": {"label": "Video Wall: Bezel Width", "params": {
            "wall_id": _wall_id(),
            "h": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Column"},
            "v": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Row"},
            "bw": {"type": "integer", "required": True, "min": 100, "max": 1000, "label": "Base Width"},
            "iw": {"type": "integer", "required": True, "min": 100, "max": 1000, "label": "Image Width"}},
            "help": "Sets bezel compensation for the screen at this column and row by cropping "
                    "its image width (visible image width against base width, 100-1000)."},
        "wall_bezel_height": {"label": "Video Wall: Bezel Height", "params": {
            "wall_id": _wall_id(),
            "h": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Column"},
            "v": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Row"},
            "bh": {"type": "integer", "required": True, "min": 100, "max": 1000, "label": "Base Height"},
            "ih": {"type": "integer", "required": True, "min": 100, "max": 1000, "label": "Image Height"}},
            "help": "Sets bezel compensation for the screen at this column and row by cropping "
                    "its image height (visible image height against base height, 100-1000)."},

        # ── Media ──
        "media_add": {"label": "Media: Add Source", "params": {
            "media_id": {"type": "integer", "required": True, "min": 1, "max": MEDIA_MAX, "label": "Media"}},
            "help": "Creates a media player with this ID. A media player shows "
                    "an image from a network share on top of a decoder's video."},
        "media_delete": {"label": "Media: Delete Source", "params": {"media_id": _media_id()},
            "help": "Deletes the media player from the controller.",
            "confirm": "Deletes the media source from the controller."},
        "media_addr_list": {"label": "Media: List NAS Files", "params": {
            "address": {"type": "string", "required": True, "label": "NAS Path"}},
            "help": "Lists the files at a SAMBA or NFS share path, "
                    "which shows whether the controller can reach it."},
        "media_addr_ping": {"label": "Media: Ping Address", "params": {
            "address": {"type": "string", "required": True, "label": "NAS Path"}},
            "help": "Pings an address and reports whether the controller can reach it."},
        "media_set_id": {"label": "Media: Set ID", "params": {
            "media_id": _media_id(), "new_id": {"type": "integer", "required": True, "min": 1,
                                                "max": MEDIA_MAX, "label": "New ID"}},
            "help": "Changes the media player's ID number."},
        "media_set_name": {"label": "Media: Set Name", "params": {
            "media_id": _media_id(), "name": {"type": "string", "required": True}},
            "help": "Renames the media player."},
        "media_set_type": {"label": "Media: Set Type", "params": {
            "media_id": _media_id(), "media_type": {"type": "enum", "values": ["01", "02", "03"],
                                                    "required": True,
                                                    "help": "01:SAMBA 02:NFS 03:FTP"}},
            "help": "Sets the kind of network share the media "
                    "player reads from: SAMBA, NFS, or FTP."},
        "media_set_addr_file": {"label": "Media: Set Address + File", "params": {
            "media_id": _media_id(), "address": {"type": "string", "required": True},
            "file": {"type": "string", "required": True}},
            "help": "Sets the network share path and the image file the media player shows."},
        "media_set_user": {"label": "Media: Set NAS Credentials", "params": {
            "media_id": _media_id(), "user": {"type": "string", "required": True},
            "password": {"type": "string", "required": True, "secret": True},
            "version": {"type": "string", "required": True, "label": "Protocol Version"}},
            "help": "Sets the user name, password, and protocol version "
                    "the media player uses to log in to the network share."},
        "media_transparency_on": {"label": "Media: Transparency On", "params": {
            "media_id": _media_id(), "transparency": {"type": "integer", "required": True,
                                                      "min": 0, "max": 31}},
            "help": "Turns on transparency for the media "
                    "player's image, at a level from 0 to 31."},
        "media_transparency_off": {"label": "Media: Transparency Off", "params": {"media_id": _media_id()},
            "help": "Turns transparency off for the media player's image."},
        "media_reload": {"label": "Media: Reload", "params": {"media_id": _media_id()},
            "help": "Reloads the media player's file from the network share."},

        # ── Group ──
        "group_create": {"label": "Group: Create", "params": {
            "group_id": {"type": "integer", "required": True, "min": 1, "max": HDL_MAX, "label": "Group"}},
            "help": "Creates a decoder group with this ID. A "
                    "group switches all of its decoders together."},
        "group_delete": {"label": "Group: Delete", "params": {
            "group_id": {"type": "integer", "required": True, "min": 1, "max": HDL_MAX, "label": "Group"}},
            "help": "Deletes the decoder group from the controller.",
            "confirm": "Deletes the decoder group from the controller."},
        "group_set_name": {"label": "Group: Set Name", "params": {
            "group_id": _group_id(), "name": {"type": "string", "required": True}},
            "help": "Renames the decoder group."},
        "group_add_dec": {"label": "Group: Add Decoder", "params": {
            "group_id": _group_id(), "decoder_id": dec_id()},
            "help": "Adds the decoder to the group."},
        "group_del_dec": {"label": "Group: Remove Decoder", "params": {
            "group_id": _group_id(), "decoder_id": dec_id()},
            "help": "Removes the decoder from the group."},
        "group_switch": {"label": "Group: Route Source", "params": {
            "group_id": _group_id(), "encoder_id": enc_id("Encoder (0 = clear)"),
            "signal": {"type": "enum", "values": ["ALL", "MEDIA"], "required": True}},
            "help": "Routes the chosen encoder to every decoder in the group, for all signals "
                    "(ALL) or media only (MEDIA). Encoder 0 sets the group to no source. "
                    "For MEDIA, enter a media source's ID instead of an encoder's."},

        # ── Event ──
        "event_create": {"label": "Event: Create", "params": {
            "event_id": {"type": "integer", "required": True, "min": 1, "max": HDL_MAX, "label": "Event"}},
            "help": "Creates an event with this ID: a stored IR, RS-232, CEC, or "
                    "network message the controller can send to another device."},
        "event_delete": {"label": "Event: Delete", "params": {
            "event_id": {"type": "integer", "required": True, "min": 1, "max": HDL_MAX, "label": "Event"}},
            "help": "Deletes the event from the controller.",
            "confirm": "Deletes the event from the controller."},
        "event_set_name": {"label": "Event: Set Name", "params": {
            "event_id": _event_id(), "name": {"type": "string", "required": True}},
            "help": "Renames the event."},
        "event_set_type": {"label": "Event: Set Type", "params": {
            "event_id": _event_id(), "event_type": {"type": "enum",
                                                    "values": ["01", "02", "03", "04", "05",
                                                               "06", "07", "08", "09"],
                                                    "required": True,
                                                    "help": "01:IR 02:RS232 03:CEC 04:TCP 05:UDP "
                                                            "06:HTTP GET 07:HTTP POST 08:HTTPS GET "
                                                            "09:HTTPS POST"}},
            "help": "Sets what kind of message the event sends: IR, RS-232, "
                    "CEC, TCP, UDP, HTTP GET or POST, or HTTPS GET or POST."},
        # Bare ADDR is only valid for IR/RS232/CEC events (types 01-03), where
        # `address` is the target TX/RX id. Network events (TCP/UDP/HTTP, types
        # 04-09) require the Address + Port form below — the firmware rejects a
        # bare ADDR on a network event with "[ERROR]EVENT unknow param".
        "event_set_addr": {"label": "Event: Set Address (IR/RS232/CEC)", "params": {
            "event_id": _event_id(), "address": {"type": "string", "required": True,
                "help": "IR/RS232/CEC events only — target TX/RX id. Network events "
                        "(TCP/UDP/HTTP) must use 'Set Address + Port' instead."}},
            "help": "Sets which encoder or decoder an IR, RS-232, or CEC event is sent through."},
        "event_set_addr_port": {"label": "Event: Set Address + Port (network)", "params": {
            "event_id": _event_id(), "address": {"type": "string", "required": True,
                "help": "For network events (TCP/UDP/HTTP). DEV selects the egress "
                        "interface: CLAN = Control LAN, VLAN = Video LAN."},
            "port": {"type": "integer", "required": True},
            "dev": {"type": "enum", "values": ["CLAN", "VLAN"], "required": True}},
            "help": "Sets the IP address and port a TCP, UDP, or HTTP event is sent "
                    "to, and whether it goes out the Control LAN or the Video LAN."},
        "event_set_data": {"label": "Event: Set Data (ASCII)", "params": {
            "event_id": _event_id(), "data": {"type": "string", "required": True,
                                              "help": "Max 512 bytes."}},
            "help": "Sets the message the event sends, as ASCII text (up to 512 bytes)."},
        "event_set_data_hex": {"label": "Event: Set Data (Hex)", "params": {
            "event_id": _event_id(), "data": {"type": "string", "required": True}},
            "help": "Sets the message the event sends, as hex bytes (up to 512 bytes)."},
        "event_set_params": {"label": "Event: Set Params", "params": {
            "event_id": _event_id(), "params": {"type": "string", "required": True}},
            "help": "Sets the event's parameters (up to 512 bytes)."},
        "event_set_request": {"label": "Event: Set Request", "params": {
            "event_id": _event_id(), "request": {"type": "string", "required": True}},
            "help": "Sets the event's request address (up to 512 bytes)."},
        "event_set_resend_delay": {"label": "Event: Set Resend Delay", "params": {
            "event_id": _event_id(), "delay": {"type": "integer", "required": True, "min": 0, "max": 100}},
            "help": "Sets the event's resend delay, from 0 to 100 seconds."},
        "event_start": {"label": "Event: Start", "params": {"event_id": _event_id()},
            "help": "Starts the event, sending its message to its target."},
        "event_stop": {"label": "Event: Stop", "params": {"event_id": _event_id()},
            "help": "Stops the event."},

        # ── Schedule ──
        "schedule_create": {"label": "Schedule: Create", "params": {
            "schedule_id": {"type": "integer", "required": True, "min": 1, "max": HDL_MAX,
                            "label": "Schedule"}},
            "help": "Creates a schedule with this ID. A schedule runs its actions (routes, "
                    "media, Dante presets, events) at the dates and times set on it."},
        "schedule_delete": {"label": "Schedule: Delete", "params": {
            "schedule_id": {"type": "integer", "required": True, "min": 1, "max": HDL_MAX,
                            "label": "Schedule"}},
            "help": "Deletes the schedule from the controller.",
            "confirm": "Deletes the schedule from the controller."},
        "schedule_set_name": {"label": "Schedule: Set Name", "params": {
            "schedule_id": _schedule_id(), "name": {"type": "string", "required": True}},
            "help": "Renames the schedule."},
        "schedule_set_color": {"label": "Schedule: Set Color", "params": {
            "schedule_id": _schedule_id(), "color": {"type": "integer", "required": True,
                                                     "min": 0, "max": 14}},
            "help": "Sets the color the schedule is highlighted "
                    "in on the controller's web calendar."},
        "schedule_set_time_type": {"label": "Schedule: Set Time Type", "params": {
            "schedule_id": _schedule_id(), "time_type": {"type": "enum", "values": ["00", "01", "02"],
                                                         "required": True,
                                                         "help": "00:all-day 01:event-date 02:recurring"}},
            "help": "Sets when the schedule is active: all day every "
                    "day, at a set date and time, or recurring."},
        "schedule_set_week_type": {"label": "Schedule: Set Week Type", "params": {
            "schedule_id": _schedule_id(), "week_type": {"type": "enum", "values": ["00", "01", "02", "03"],
                                                         "required": True,
                                                         "help": "00:all 01:weekends 02:weekdays 03:days"},
            "day": {"type": "string", "required": True,
                    "help": "Days 0-6 (Sun-Sat), comma separated."}},
            "help": "Sets which days the schedule runs: every "
                    "day, weekends, weekdays, or the listed days."},
        "schedule_set_date": {"label": "Schedule: Set Date Range", "params": {
            "schedule_id": _schedule_id(), "start": {"type": "string", "required": True,
                                                     "label": "Start (YYYY-mm-dd)"},
            "end": {"type": "string", "required": True, "label": "End (YYYY-mm-dd)"}},
            "help": "Sets the first and last dates the schedule is in effect."},
        "schedule_set_time": {"label": "Schedule: Set Time Range", "params": {
            "schedule_id": _schedule_id(), "start": {"type": "string", "required": True,
                                                     "label": "Start (HH:MM)"},
            "end": {"type": "string", "required": True, "label": "End (HH:MM)"}},
            "help": "Sets the start and end times of day the schedule is in effect."},
        "schedule_action_dec_enc": {"label": "Schedule: Action Route Decoder", "params": {
            "schedule_id": _schedule_id(), "decoder_id": dec_id(), "encoder_id": enc_id()},
            "help": "Adds a schedule action that routes the encoder to the decoder."},
        "schedule_action_dec_media": {"label": "Schedule: Action Decoder Media", "params": {
            "schedule_id": _schedule_id(), "decoder_id": dec_id(), "media_id": _media_id()},
            "help": "Adds a schedule action that shows the media player on the decoder."},
        "schedule_action_group_enc": {"label": "Schedule: Action Route Group", "params": {
            "schedule_id": _schedule_id(), "group_id": _group_id(), "encoder_id": enc_id()},
            "help": "Adds a schedule action that routes the "
                    "encoder to every decoder in the group."},
        "schedule_action_group_media": {"label": "Schedule: Action Group Media", "params": {
            "schedule_id": _schedule_id(), "group_id": _group_id(), "media_id": _media_id()},
            "help": "Adds a schedule action that shows the media "
                    "player on every decoder in the group."},
        "schedule_action_dante_preset": {"label": "Schedule: Action Dante Preset", "params": {
            "schedule_id": _schedule_id(), "dante_preset_id": _dante_preset_id()},
            "help": "Adds a schedule action that applies the Dante preset."},
        "schedule_action_event": {"label": "Schedule: Action Event", "params": {
            "schedule_id": _schedule_id(), "event_id": _event_id()},
            "help": "Adds a schedule action that sends the event."},
        "schedule_delete_action": {"label": "Schedule: Delete Actions", "params": {
            "schedule_id": _schedule_id()},
            "help": "Removes every action from the schedule.",
            "confirm": "Removes every action from the schedule."},
        "schedule_start": {"label": "Schedule: Start", "params": {"schedule_id": _schedule_id()},
            "help": "Starts the schedule, so its actions run at the set times."},
        "schedule_stop": {"label": "Schedule: Stop", "params": {"schedule_id": _schedule_id()},
            "help": "Stops the schedule; its actions no longer run."},

        # ── Configuration presets ──
        "config_preset_save": {"label": "Config Preset: Save", "params": {
            "config_preset_id": {"type": "integer", "required": True, "min": 1, "max": CONFIG_PRESET_MAX,
                                 "label": "Preset"},
            "name": {"type": "string", "required": True, "help": "Max 16 chars."}},
            "help": "Saves the controller's current configuration "
                    "as a preset (1-10) with this name."},
        "config_preset_delete": {"label": "Config Preset: Delete", "params": {
            "config_preset_id": {"type": "integer", "required": True, "min": 1, "max": CONFIG_PRESET_MAX,
                                 "label": "Preset"}},
            "help": "Deletes the configuration preset.",
            "confirm": "Deletes the configuration preset."},
        "config_preset_apply": {"label": "Config Preset: Apply", "params": {
            "config_preset_id": _config_preset_id()},
            "help": "Applies the saved configuration preset, changing "
                    "the controller's current configuration to match it."},

        # ── Dante ──
        "dante_set_name": {"label": "Dante: Set Name", "params": {
            "devname": _devname(), "name": {"type": "string", "required": True}},
            "help": "Renames a third-party Dante device. Chazy encoders "
                    "and decoders are renamed with their own Set Name."},
        "dante_set_srate": {"label": "Dante: Set Sample Rate", "params": {
            "devname": _devname(), "rate": {"type": "string", "required": True}},
            "help": "Sets the Dante device's audio sample rate."},
        "dante_set_encoding": {"label": "Dante: Set Encoding", "params": {
            "devname": _devname(), "encoding": {"type": "string", "required": True}},
            "help": "Sets the Dante device's audio encoding (PCM bit depth)."},
        "dante_set_latency": {"label": "Dante: Set Latency", "params": {
            "devname": _devname(), "latency": {"type": "string", "required": True}},
            "help": "Sets the Dante device's receive latency."},
        "dante_preferred": {"label": "Dante: Preferred Master", "params": {
            "devname": _devname(), "state": onoff},
            "help": "Turns the Dante device's preferred clock leader setting on or off."},
        "dante_aes67": {"label": "Dante: AES67", "params": {
            "devname": _devname(), "state": onoff},
            "help": "Turns AES67 on or off on a third-party Dante device."},
        "dante_aes67_prefix": {"label": "Dante: AES67 Prefix", "params": {
            "devname": _devname(), "prefix": {"type": "integer", "required": True, "min": 0, "max": 255}},
            "help": "Sets the Dante device's AES67 prefix (0-255)."},
        "dante_reboot": {"label": "Dante: Reboot", "params": {
            "devname": _devname(), "mode": {"type": "enum", "values": ["SOFT", "FACTORY"],
                                            "required": True}},
            "help": "Reboots the Dante device (Soft or Factory); "
                    "its audio stops until it is back.",
            "confirm": "Reboots the Dante device, and its audio stops until it is back. FACTORY may also return it to its factory settings."},
        "dante_txchn_name": {"label": "Dante: TX Channel Name", "params": {
            "devname": _devname(), "flow": _flow(),
            "channel": {"type": "integer", "required": True, "label": "Channel"},
            "name": {"type": "string", "required": True}},
            "help": "Renames one of the Dante device's transmit channels (audio or video)."},
        "dante_txflow_add": {"label": "Dante: Add TX Flow", "params": {
            "devname": _devname(), "flow": _flow(), "name": {"type": "string", "required": True},
            "flow_id": {"type": "integer", "required": True, "label": "Flow ID"},
            "slot": {"type": "string", "required": True, "label": "Slots",
                     "help": "Transmit channel IDs, e.g. 1:2:3"}},
            "help": "Adds a multicast transmit flow to the Dante "
                    "device, carrying the listed transmit channels."},
        "dante_txflow_delete": {"label": "Dante: Delete TX Flow", "params": {
            "devname": _devname(), "flow": _flow(),
            "flow_id": {"type": "integer", "required": True, "label": "Flow ID"}},
            "help": "Deletes one of the Dante device's multicast transmit flows.",
            "confirm": "Deletes this multicast transmit flow from the Dante device."},
        "dante_rxchn_name": {"label": "Dante: RX Channel Name", "params": {
            "devname": _devname(), "flow": _flow(),
            "channel": {"type": "integer", "required": True, "label": "Channel"},
            "name": {"type": "string", "required": True}},
            "help": "Renames one of the Dante device's receive channels (audio or video)."},
        "dante_rxchn_subscribe": {"label": "Dante: Subscribe RX Channel", "params": {
            "devname": _devname(), "flow": _flow(),
            "channel": {"type": "integer", "required": True, "label": "Channel"},
            "txdev": {"type": "string", "required": True, "label": "Source Device"},
            "src_channel": {"type": "integer", "required": True, "label": "Source Channel"}},
            "help": "Subscribes one of the Dante device's receive channels to a channel on "
                    "another Dante device. Source device 0 or channel 0 clears the subscription."},
        "dante_clear_config": {"label": "Dante: Clear Config", "params": {
            "devname": _devname(), "scope": {"type": "enum", "values": ["KEEPIP", "ALL"],
                                             "required": True}},
            "help": "Clears the Dante device's configuration, keeping its "
                    "IP settings (KEEPIP) or clearing everything (ALL).",
            "confirm": "Clears the Dante device's configuration. ALL also clears its IP settings."},
        "dante_interface_static": {"label": "Dante: Interface Static IP", "params": {
            "devname": _devname(), "intf": {"type": "string", "required": True, "label": "Interface"},
            "ip": _ipparam(), "mask": _ipparam("Subnet Mask"), "gateway": _ipparam("Gateway"),
            "dns": _ipparam("DNS")},
            "help": "Gives one of the Dante device's network interfaces a static IP address, "
                    "mask, gateway, and DNS server. Its address changes to the one given."},
        "dante_interface_dynamic": {"label": "Dante: Interface DHCP", "params": {
            "devname": _devname(), "intf": {"type": "string", "required": True, "label": "Interface"}},
            "help": "Sets one of the Dante device's network interfaces to "
                    "get its address from DHCP. Its address may change."},
        "dante_search": {"label": "Dante: Search Devices", "params": {},
            "help": "Searches the network for Dante devices and lists them."},
        "dante_event_clear": {"label": "Dante: Clear Events", "params": {},
            "help": "Clears the Dante event log shown on the controller's Dante Events page."},

        # ── Dante presets ──
        "dante_preset_create": {"label": "Dante Preset: Create", "params": {
            "dante_preset_id": {"type": "integer", "required": True, "min": 1, "max": HDL_MAX,
                                "label": "Preset"}},
            "help": "Saves the current Dante routing as a new Dante preset with this ID."},
        "dante_preset_delete": {"label": "Dante Preset: Delete", "params": {
            "dante_preset_id": {"type": "integer", "required": True, "min": 1, "max": HDL_MAX,
                                "label": "Preset"}},
            "help": "Deletes the Dante preset.",
            "confirm": "Deletes the Dante preset."},
        "dante_preset_set_name": {"label": "Dante Preset: Set Name", "params": {
            "dante_preset_id": _dante_preset_id(), "name": {"type": "string", "required": True}},
            "help": "Renames the Dante preset."},
        "dante_preset_apply": {"label": "Dante Preset: Apply", "params": {
            "dante_preset_id": _dante_preset_id()},
            "help": "Applies the Dante preset, restoring the Dante routing saved in it."},

        # ── Device management ──
        "search": {"label": "Search for Devices", "params": {},
                   "help": "Search the Video LAN for new encoders/decoders."},
        "discover_add_all": {"label": "Find + Add All Devices", "params": {},
                             "help": "One step: search the Video LAN, add every new "
                                     "encoder/decoder, and refresh the list."},
        "search_reset": {"label": "Reset Search Results", "params": {},
            "help": "Clears the list of devices found by the last search."},
        "add_auto_all": {"label": "Add All New Devices", "params": {},
                         "help": "Add every newly-found encoder/decoder to the system."},
        "add_dev_enc": {"label": "Add Encoder from Search", "params": {
            "dev": {"type": "integer", "required": True, "min": 1, "label": "Search Index"},
            "encoder_id": {"type": "integer", "required": True, "min": 0, "max": ENC_MAX,
                           "label": "Assign ID", "help": "0 = auto-assign the next free ID."}},
            "help": "Adds the new encoder at this position in the last search's results "
                    "to the system, with the chosen ID (0 picks one automatically)."},
        "add_dev_dec": {"label": "Add Decoder from Search", "params": {
            "dev": {"type": "integer", "required": True, "min": 1, "label": "Search Index"},
            "decoder_id": {"type": "integer", "required": True, "min": 0, "max": DEC_MAX,
                           "label": "Assign ID", "help": "0 = auto-assign the next free ID."}},
            "help": "Adds the new decoder at this position in the last search's results "
                    "to the system, with the chosen ID (0 picks one automatically)."},
        "add_dev_reset": {"label": "Reset All Devices", "params": {},
                          "help": "Wipe all encoders/decoders/video walls/search from the system.",
                          "confirm": "Removes every encoder, decoder and video wall from the system, and the search results."},

        # ── GPIO ──
        "gpio_dir": {"label": "GPIO: Set Direction", "params": {
            "gpio": {"type": "enum", "values": ["1", "2", "3", "4"], "required": True},
            "direction": {"type": "enum", "values": ["IN", "OUT"], "required": True}},
            "help": "Sets one of the controller's rear-panel "
                    "IO ports (1-4) as an input or an output."},
        "gpio_level": {"label": "GPIO: Set Output Level", "params": {
            "gpio": {"type": "enum", "values": ["1", "2", "3", "4"], "required": True},
            "level": {"type": "enum", "values": ["Low", "High"], "required": True}},
            "help": "Drives one of the controller's IO ports low or "
                    "high. Works only on a port set as an output."},

        # ── Network ──
        "net_dhcp": {"label": "Network: DHCP", "params": {
            "lan": _lan(), "state": onoff},
            "help": "Turns DHCP on or off for the controller's Video LAN (LAN1) "
                    "or Control LAN (LAN2) port. Takes effect after Network: Reboot "
                    "NIC or a power cycle, and the port's address may change."},
        "net_static_ip": {"label": "Network: Static IP", "params": {
            "lan": _lan(), "ip": {"type": "string", "required": True}},
            "help": "Sets the static IP address of the controller's Video LAN (LAN1) "
                    "or Control LAN (LAN2) port. After Network: Reboot NIC or a "
                    "power cycle, the port answers at the new address."},
        "net_static_gateway": {"label": "Network: Static Gateway", "params": {
            "lan": _lan(), "gateway": {"type": "string", "required": True}},
            "help": "Sets the static gateway address of the controller's "
                    "Video LAN (LAN1) or Control LAN (LAN2) port. Takes "
                    "effect after Network: Reboot NIC or a power cycle."},
        "net_static_mask": {"label": "Network: Static Mask", "params": {
            "lan": _lan(), "mask": {"type": "string", "required": True}},
            "help": "Sets the static subnet mask of the controller's Video LAN (LAN1) or Control "
                    "LAN (LAN2) port. Takes effect after Network: Reboot NIC or a power cycle."},
        "net_reboot": {"label": "Network: Reboot NIC", "params": {},
            "help": "Restarts the controller's network ports and applies "
                    "any new network settings. Control drops until the "
                    "controller is back, at its new address if one was set."},
        "net_telnet": {"label": "Network: Telnet", "params": {"state": onoff},
            "help": "Turns Telnet access to the controller on or off. "
                    "Turning it off cuts this Telnet control connection.",
            "confirm": "OpenAVC controls this unit over Telnet. Turning Telnet off "
                       "disconnects it, and OpenAVC cannot turn it back on."},
        "net_telnet_port": {"label": "Network: Telnet Port", "params": {
            "port": {"type": "integer", "required": True, "min": 22, "max": 65535}},
            "help": "Changes the controller's Telnet port (default 23). "
                    "This control connection then has to use the new port.",
            "confirm": "OpenAVC is connected on the Telnet port. After the change, set "
                       "the same port in this device's settings, or it stays offline."},
        "net_ssh": {"label": "Network: SSH", "params": {"state": onoff},
            "help": "Turns SSH access to the controller on or off."},
        "net_ssh_port": {"label": "Network: SSH Port", "params": {
            "port": {"type": "integer", "required": True, "min": 22, "max": 65535}},
            "help": "Sets the controller's SSH port."},
        "net_https": {"label": "Network: HTTPS", "params": {"state": onoff},
            "help": "Turns HTTPS on or off for the controller's web interface."},
        "net_hostname": {"label": "Network: Hostname", "params": {
            "hostname": {"type": "string", "required": True}},
            "restarts_device_for": 60,
            "help": "Sets the controller's network name; it then answers as <name>.local. "
                    "The controller restarts to apply it, and control is lost until it is back."},
        "net_dns": {"label": "Network: DNS Servers", "params": {
            "mode": {"type": "enum", "values": ["0", "1"], "required": True,
                     "label": "DNS Mode", "help": "0:Auto 1:Manual"},
            "prefer": _ipparam("Preferred DNS"), "backup": _ipparam("Backup DNS"), "lan": _lan()},
            "help": "Sets how the controller gets DNS servers (auto or manual), the preferred "
                    "and backup servers, and which LAN port it uses for internet access."},

        # ── Date / time ──
        "set_date": {"label": "Set Date/Time", "params": {
            "datetime": {"type": "string", "required": True, "label": "YYYY-mm-dd HH:MM:SS"}},
            "help": "Sets the controller's date and time."},
        "set_ntp_server": {"label": "Set NTP Server", "params": {
            "address": {"type": "string", "required": True}},
            "help": "Sets the time server the controller syncs its clock from."},
    }
    return cmds


def _wall_id():
    return {"type": "child_id", "child_type": "video_wall", "required": True, "label": "Wall"}


def _group_id():
    return {"type": "child_id", "child_type": "group", "required": True, "label": "Group"}


def _event_id():
    return {"type": "child_id", "child_type": "event", "required": True, "label": "Event"}


def _schedule_id():
    return {"type": "child_id", "child_type": "schedule", "required": True, "label": "Schedule"}


def _media_id():
    return {"type": "child_id", "child_type": "media", "required": True, "label": "Media"}


def _dante_preset_id():
    return {"type": "child_id", "child_type": "dante_preset", "required": True, "label": "Preset"}


def _config_preset_id():
    return {"type": "child_id", "child_type": "config_preset", "required": True, "label": "Preset"}


def _preset():
    return {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Preset"}


def _cls():
    return {"type": "enum", "values": ["A", "B", "C", "D", "E", "F", "G"], "required": True,
            "label": "Class"}


def _lan():
    return {"type": "enum", "values": ["LAN1", "LAN2"], "required": True, "label": "LAN"}


def _devname():
    return {"type": "string", "required": True, "label": "Dante Device Name"}


def _flow():
    return {"type": "enum", "values": ["AUDIO", "VIDEO"], "required": True, "label": "Flow"}


def _ipparam(label="IP Address"):
    return {"type": "string", "required": True, "label": label, "help": "Dotted IPv4."}


def _ipmode_ds():
    return {"type": "enum", "values": ["DHCP", "STATIC"], "required": True, "label": "IP Mode"}


def _ipmode_012():
    return {"type": "enum", "values": ["0", "1", "2"], "required": True,
            "label": "IP Mode", "help": "0:AUTOIP 1:DHCP 2:STATIC"}


def _baud():
    return {"type": "enum", "values": [str(i) for i in range(10)], "required": True,
            "label": "Baud",
            "help": "0:300 1:600 2:1200 3:2400 4:4800 5:9600 6:19200 7:38400 8:57600 9:115200"}


ChazyControlProDriver.DRIVER_INFO["commands"] = _build_commands()

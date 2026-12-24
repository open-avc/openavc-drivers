"""
OpenAVC TurtleAV Chazy Control driver (standard, non-Pro).

The Chazy Control is the standard AV-over-IP matrix controller in the Chazy 4K
family. One controller orchestrates up to 762 video encoders (TX) and 762 video
decoders (RX) on a Video LAN, plus video walls. Each sub-unit is modelled as an
OpenAVC *child entity* of this one device (state keyed
``device.<id>.<type>.<padded_id>.<prop>``), so the whole matrix is driven
through a single OpenAVC device.

Relationship to the Pro driver:

This driver was forked from the Chazy Control Pro driver and then **re-based on
the standard Control's own API reference** (``Chazy-Control-API-.pdf``, FW
**1.00.17**). The Pro-only *modules* are gone (Media Player, decoder Groups,
Events, Scheduler, Configuration Presets, Dante Presets, Date/Time/NTP), and so
are the per-endpoint / Dante / network commands the Pro has but the FW 1.00.17
reference does **not** document — they were carried over by the fork and have
been **removed** rather than shipped on a guess (no standalone Control unit was
available to verify them, and on a genuine 1.00.17 unit they return ``[ERROR]``).
Removed: ``enc_usbmode``/``enc_source``/``enc_source_auto_priority``/``enc_fan``/
``enc_audio_stream``/``enc_lanmode``/``enc_lan2_*``/``enc_sendguest_*``;
``dec_audio_stream``/``dec_output_freeze``/``dec_ull``/``dec_dante_audio_source``/
``dec_hotkey``/``dec_hotkey_del``/``dec_lanmode``/``dec_lan2_*``/
``dec_sendguest_*``; the extended Dante verbs
(``dante_preferred``/``dante_aes67``/``dante_reboot``/``dante_clear_config``/
``dante_interface_*``/``dante_event_clear``); and
``net_ssh``/``net_ssh_port``/``net_telnet`` (the toggle — ``net_telnet_port``
stays). If a newer standard-Control API doc surfaces, add back exactly what it
documents (TurtleAV open-questions Q15).

The documented surface is matched to the reference: SWITCH routes are the seven
§3.3-3.9 types (no MEDIA), video-wall handles are [01..09], EDID/resolution help
ranges match §4.6/§3.14, the hostname setter is ``SET NETWORK DNS <name>`` (§9.8),
and the TX SS (secondary stream) module (§6) is supported whole.

Transport / protocol (framing shared with — and hardware-validated on — the
Control Pro; the standard Control is documented as using the same telnet API):

* On connect the controller sends Telnet IAC option negotiation followed by a
  welcome banner and a ``CONTROLLER> `` prompt. No login/auth is required. The
  driver strips all Telnet IAC sequences and never answers them.
* The interface is strictly request/response, one command per line terminated
  with CRLF. The controller **echoes** the command back, then emits the
  response, then re-prints the ``CONTROLLER> `` prompt — the definitive
  end-of-response marker.
* Most ``SET ...`` commands reply with a single ``[SUCCESS]<msg>.`` or
  ``[ERROR]<msg>.`` line. ``[ERROR]`` is a deterministic protocol rejection,
  surfaced to the caller, not retried.
* Status queries reply with multi-line fixed-width column banners. Columns are
  blank (space-filled) when a unit is offline, so banners are sliced by header
  word position, not whitespace. Numeric fields are zero-padded on the wire
  (IP ``192.168.004.188``); the driver normalises IPs back to ``192.168.4.188``.
* Every reply starts with the echo of the command it answers, and the
  controller copies every session's commands and replies to every other open
  telnet session. Seen on the Control Pro (FW 1.10.11): a second telnet
  client's traffic, and a rename made in the controller's own web page (which
  sends the same command line through ``/cgi-bin/submit``), both arrive in this
  session, echo and all. So the driver takes as the answer only the reply whose
  echo is the command it sent. Another client's traffic, a notification, and a
  reply that turns up after the driver stopped waiting for it are set aside,
  never read as the answer to the next question: reading them in order once put
  an encoder's name and address on a decoder, and shifted every name after it.
  Until a session has seen its own echo the next reply is taken as before, so a
  controller that does not echo still works.
* Replies never interleave, even with two sessions sending without pause (200+
  replies checked on the Pro): the controller handles one command at a time.
* A reply is checked before it is applied: a detail reply must be for the kind
  of endpoint and the ID asked about, and a list (the status roster, video
  walls) must carry its own title. Anything else changes nothing, so a stray
  reply can never rename an endpoint or empty the roster.

Child enumeration on connect: encoders and decoders are read from GET STATUS;
video walls already configured on the controller are enumerated from
GET WALL STATUS, so a wall built in the web GUI (or surviving an OpenAVC
restart) is discovered, not only the ones this driver creates. (Video wall is
the standard Control's only queryable non-encoder/decoder child type; the
Pro-only Group/Event/Dante-preset modules don't exist here.)

License: MIT.
"""

from __future__ import annotations

import asyncio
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

# End-of-response marker the controller prints after every reply (and after
# the connect banner). No trailing newline.
PROMPT = b"CONTROLLER> "

# How long to wait for the controller's connect banner before giving up on
# the session.
BANNER_TIMEOUT_S = 8.0

# How long to wait for the reply to one command.
REQUEST_TIMEOUT_S = 6.0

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

# The commands the whole controller restarts for. The Control Pro (FW 1.10.11)
# confirms each with a [SUCCESS] line and no prompt after it, so that line ends
# the reply.
_RESTART_COMMANDS = frozenset({"reboot_controller", "net_hostname"})

# After a change is seen (another client's, or this driver's own), what it
# touched is read again this long after the last change in a burst.
REFRESH_SETTLE_S = 0.3

# A change that is not one endpoint's own setting: the roster, walls and the
# rest are read again.
ROSTER = "roster"

# Commands that change nothing.
_READ_VERBS = frozenset({"GET", "HELP", "?", "SEARCH", "NO"})

_ENDPOINT_WORDS = {"ENC": "encoder", "DEC": "decoder"}

# Telnet IAC bytes.
_IAC = 0xFF
_SB = 0xFA
_SE = 0xF0
_NEGOTIATE = (0xFB, 0xFC, 0xFD, 0xFE)  # WILL / WONT / DO / DONT (+1 option byte)

ENC_MAX = 762
DEC_MAX = 762
HDL_MAX = 9  # video-wall handle range is [01..09] (FW 1.00.17 §7)

# SWITCH route signal types. The standard Control has no Media Player module, so
# MEDIA routing (a Pro-only signal) is not offered here (FW 1.00.17 §3.3-3.9).
SIGNAL_TYPES = ["ALL", "VIDEO", "AUDIO", "IR", "RS232", "USB", "CEC"]
# The signals a decoder can take from a source of their own.
_LOCKABLE_SIGNALS = ("video", "audio", "ir", "rs232", "usb", "cec")

# A decoder's Rotate column, which holds its flip as well.
_ROTATIONS = {"1": "90", "2": "180", "3": "270", "4": "HOR", "5": "VER"}
# The turns Output Rotate takes: the number sent, and the degrees the reading shows.
_ROTATE_CHOICES = [{"value": "0", "label": "0"},
                   *({"value": code, "label": _ROTATIONS[code]} for code in ("1", "2", "3"))]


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
        # Secondary-stream (SS) preview URLs — FW 1.00.17 §6 TX SS module.
        # Read-only, fetched via GET ENC [n] SS STATUS in the detail poll.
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
        "osd": {"type": "boolean", "label": "ID OSD"},
        "sac": {"type": "enum", "values": ["ARC", "CEC", "OFF"], "label": "Shared Audio Pin"},
        "osp": {"type": "integer", "label": "OSP", "cloud_priority": "low"},
        "guest_enabled": {"type": "boolean", "label": "Serial Guest", "cloud_priority": "low"},
        "guest_baud": {"type": "string", "label": "Guest Baud", "cloud_priority": "low"},
        "guest_framing": {"type": "string", "label": "Guest Framing", "cloud_priority": "low"},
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


class ChazyControlDriver(BaseDriver):
    """TurtleAV Chazy Control (standard) AV-over-IP matrix controller."""

    DRIVER_INFO = {
        "id": "chazy_control",
        "name": "TurtleAV Chazy Control",
        "manufacturer": "TurtleAV",
        "category": "switcher",
        "version": "1.4.14",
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
            "Controls a TurtleAV Chazy Control AV-over-IP matrix controller "
            "and the sub-units it manages: video encoders (TX), decoders (RX), "
            "and video walls. The standard Control's command set; for the "
            "Media Player, Groups, Events, Scheduler, Dante Presets, "
            "Configuration Presets and Date/Time modules, use the Chazy "
            "Control Pro driver."
        ),
        "source_url": "https://turtleav.com/portfolio/chazy-4k/",
        "tags": ["av-over-ip", "matrix", "encoder", "decoder", "video-wall", "dante"],
        "verified": False,
        "simulated": True,
        "protocols": ["chazy_telnet"],
        "ports": [23],
        "transport": "tcp",
        # A decoder is not one destination: it carries six independently
        # routable signals, and a Matrix control watches one of them. They all
        # go out on dec_route, which is told which by its signal parameter --
        # the one thing the property name cannot supply on its own.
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
            # A.5 resolved (2026-05-20): the standard Control and the Pro are
            # indistinguishable on the wire by hostname/port (both default to
            # controller.local on telnet 23) and the controller's only mDNS
            # service is the generic Audinate Dante one (no vendor string, not
            # a Chazy fingerprint). What distinguishes them is the telnet
            # connect banner model token: "CHAZY CONTROL" (standard) vs
            # "TAV-CHAZY-CLTPRO" (Pro). The tcp_probe below matches the standard
            # token so an UNINSTALLED standard Control identifies from the
            # catalog without colliding with the Pro or Darwin. The banner
            # follows Telnet IAC negotiation in a later TCP segment, which the
            # probe runner accumulates.
            # No standalone standard Control hardware is on hand: the banner
            # form is from the FW 1.00.17 reference, like the rest of this
            # driver.
            "tcp_probe": {
                "port": 23,
                # Standard model token "CHAZY CONTROL"; the trailing sentinel
                # keeps it from matching the Pro "TAV-CHAZY-CLTPRO" or a
                # "CHAZY CONTROL PRO" rebrand, and the Darwin tokens never
                # contain "CHAZY CONTROL".
                "expect_regex": r"(?i)Welcome To\s+CHAZY CONTROL\s+Terminal",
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
            # TurtleAV's IEEE MA-M block. No standard Control is on hand; the
            # Pro (18:66:96:11:11:e1) and the Darwin (18:66:96:11:11:48) read
            # off units fall in it.
            "oui": ["18:66:96:1"],
            "port_open": [23],
            "manufacturer_alias": ["turtleav", "chazy"],
        },
        "compatible_models": [
            {
                "manufacturer": "TurtleAV",
                "models": ["Chazy Control"],
                "confidence": "untested",
                "notes": (
                    "For the standard Chazy Control API on firmware 1.00.17. Use the Chazy Control Pro "
                    "driver for Pro features."
                ),
            },
        ],
        "help": {
            "overview": (
                "The Chazy Control orchestrates a Chazy 4K AV-over-IP system. "
                "Add it as one device; its encoders, decoders and video walls "
                "appear as child entities under the Child Entities tab. For "
                "Pro-only modules (media, groups, events, schedules, presets), "
                "use the Chazy Control Pro driver instead."
            ),
            "setup": (
                "1. Connect the controller's Control LAN to your network. The "
                "default address is 192.168.6.100; it also advertises as "
                "controller.local.\n"
                "2. Telnet on port 23 is enabled by default with no login.\n"
                "3. Enter the controller's IP in the device config; leave the "
                "port at 23.\n"
                "4. Encoders and decoders are discovered automatically on "
                "connect from GET STATUS. Use the Search command to find new "
                "TX/RX on the Video LAN, then Add Auto All to register them."
            ),
        },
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
                "description": "Chazy Control telnet API port (default 23).",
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
                    "(GET ENC/DEC [n] STATUS), batched. 0 disables detail "
                    "polling (roster-only)."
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
            # The FW 1.00.17 GET STATUS banner (§2.2) has no DNS-server block
            # (only a Domain Name line, parsed into `hostname`). No dns_mode/
            # dns_preferred/dns_alternate keys — they could never populate.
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
        # The controller refused to list every wall at once.
        self._walls_one_by_one = False
        self._refresh_targets: set[tuple[str, int] | str] = set()
        self._refresh_task: asyncio.Task | None = None
        self._cmd_lock = asyncio.Lock()
        self._poll_count = 0
        # Walls created here that the controller has not listed yet.
        self._unsized_walls: set[int] = set()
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
            self._reconcile_config_children(), "Initial video wall read"
        )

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
        self._walls_one_by_one = False
        self._refresh_targets.clear()
        self._unsized_walls.clear()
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
        """Accumulate bytes; emit one queue item per prompt-delimited unit."""
        self._rx_buffer += self._filter_telnet(data)
        while True:
            idx = self._rx_buffer.find(PROMPT)
            if idx == -1:
                break
            unit = self._rx_buffer[:idx]
            self._rx_buffer = self._rx_buffer[idx + len(PROMPT):]
            self._route_unit(unit.decode("latin-1", errors="replace"))
        self._take_restart_reply()

    def _take_restart_reply(self) -> None:
        """End the reply to a command the controller restarts for at its
        [SUCCESS] line: no prompt follows it (Control Pro FW 1.10.11), so
        waiting for one reported a restart that worked as a controller that did
        not answer. A refusal has its prompt, and is read like any other
        reply."""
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
        if "[SUCCESS]" in text:
            self._schedule_refresh(_change_target(first))
        elif "[ERROR]" not in text and "====" not in text:
            # Neither a reply nor a report: a notification, so re-read the
            # roster (link, signal and display state live there).
            self._schedule_refresh(ROSTER)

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

    def _line_to_send(self, wire: str) -> bytes:
        """The command line as it goes out. A line break in a value is
        refused: what follows it would run as a second command.
        """
        if "\r" in wire or "\n" in wire:
            raise CommandParamError("A name or value must be on one line. Take out the line break.")
        if not self.transport or not self.transport.connected:
            raise ConnectionError(f"[{self.device_id}] Not connected")
        return wire.encode("ascii", errors="replace")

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
        payload = self._line_to_send(wire)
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
                raise CommandRefusedError(ls[len("[ERROR]"):].strip().rstrip("."))
        return resp

    async def _exchange_restart(self, wire: str) -> str:
        """``_exchange`` for a command the controller restarts for; its
        confirmation is the whole reply (``_take_restart_reply``)."""
        self._restart_wire = self._line_to_send(wire).decode("ascii")
        try:
            return self._accepted(await self._exchange(wire))
        finally:
            self._restart_wire = None

    # ── Polling ──

    async def poll(self) -> None:
        await self._poll_status()
        detail_interval = self.config.get("detail_poll_interval", 60)
        poll_interval = self.config.get("poll_interval", 10) or 10
        self._poll_count += 1
        if detail_interval and detail_interval > 0:
            every = max(1, round(detail_interval / poll_interval))
            if self._poll_count % every == 0:
                await self.poll_children("encoder", self._fetch_encoder_detail)
                await self.poll_children("decoder", self._fetch_decoder_detail)
                await self._reconcile_config_children()

    # ── send_command dispatch ──

    async def send_command(
        self, command: str, params: dict[str, Any] | None = None
    ) -> Any:
        params = dict(params or {})
        self._coerce_child_ids(command, params)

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

        template = _COMMAND_TEMPLATES.get(command)
        if template is None:
            log.warning(f"[{self.device_id}] Unknown command: {command}")
            raise ValueError(f"Unknown command: {command}")
        return await self._send_wire(command, params, template.format(**params))

    async def _send_wire(self, command: str, params: dict[str, Any], wire: str) -> str:
        """Send a one-line command and show what it changed."""
        if command in _RESTART_COMMANDS:
            async with self._cmd_lock:
                return await self._exchange_restart(wire)
        resp = await self._send_set(wire)
        # Reflect device settings the controller has no GET read-back for into
        # child state, so the UI shows the commanded value instead of a blank.
        self._apply_post_set_state(command, params)
        # Read back what the command changed (a rename shows at once).
        self._schedule_refresh(_change_target(wire))
        return resp

    def _apply_post_set_state(self, command: str, params: dict[str, Any]) -> None:
        """Optimistically write a just-succeeded SET into child state for the
        decoder settings the controller doesn't report via GET DEC STATUS (OSD,
        ARP, eARC, freeze, ULL, Dante audio source), so the IDE doesn't show
        them permanently blank. No-op for any other command.
        """
        if command == "add_dev_reset":  # it deletes the walls too
            self._unsized_walls.clear()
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
            self._unsized_walls.add(lid)  # a wall is the only thing created here
        elif action == "deregister":
            lid = int(params[spec["id_param"]])
            self.deregister_child(ctype, lid)
        elif action == "renumber":
            old = int(params[spec["id_param"]])
            new = int(params[spec["new_id_param"]])
            if old != new and self.is_child_registered(ctype, old):
                prev = self.get_child_state(ctype, old)
                self.deregister_child(ctype, old)
                # Every declared value moves to the new id, label included: this
                # seed once dropped "label", so a renumber reset the user's name
                # (found reviewing the Control Pro driver, which shared the code).
                seed = {
                    k: v for k, v in prev.items()
                    if k in self.get_child_entity_types()[ctype]["state_variables"]
                }
                self.register_child(ctype, new, initial_state=seed or None)
        return resp

    async def _do_search(self) -> str:
        """Trigger a Video LAN device search and reconcile the result."""
        resp = await self._send_request("SEARCH", timeout=60.0)
        await self._poll_status()
        return resp

    async def _send_with_confirm(self, base: str) -> str:
        """Two-step confirmable command (factory resets). The controller
        replies to ``base`` with a 'Sure to RESET ...? Type "Yes" ...' question
        (terminated by the normal prompt), then we send ``Yes`` to proceed.
        Both go out under one hold of the lock: the controller takes whatever
        comes next as the answer (Control Pro FW 1.10.11), so a poll in between
        called the reset off.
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
        parsed ``net`` link state (encoders/decoders). Config-style children
        (video walls) have no link concept — if listed they exist, so ``online``
        is forced True.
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
        """Enumerate the standard Control's one queryable non-encoder/decoder
        child type — video walls — from GET WALL STATUS and reconcile the
        platform registry, so a wall already configured on the controller (web
        GUI, or surviving an OpenAVC restart) is discovered, not only the ones
        this driver creates. (The Pro-only group/event/dante-preset types don't
        exist on the standard Control.)
        """
        try:
            walls = await self._read_walls()
            if walls is not None:
                self._reconcile_children(
                    "video_wall", self._with_unsized_walls(walls), online_from_net=False
                )
        except Exception:
            log.debug(
                f"[{self.device_id}] video_wall enumeration failed", exc_info=True
            )

    async def _read_walls(self) -> dict[int, dict[str, Any]] | None:
        """Every wall on the controller, or None when it did not say.

        The Control Pro lists them all in one reply. FW 1.00.17 is documented
        only to report one wall at a time, so a controller that refuses the
        list is asked wall by wall for the rest of the session.
        """
        if not self._walls_one_by_one:
            resp = await self._send_request("GET WALL STATUS")
            if not resp.lstrip().startswith("[ERROR]"):
                return _reported_walls(resp)
            self._walls_one_by_one = True
        return await self._read_each_wall()

    async def _read_each_wall(self) -> dict[int, dict[str, Any]] | None:
        walls: dict[int, dict[str, Any]] = {}
        for n in range(1, HDL_MAX + 1):
            found = _reported_walls(await self._send_request(f"GET WALL {n} STATUS"))
            if found is None:
                return None
            walls |= found
        return walls

    def _with_unsized_walls(
        self, walls: dict[int, dict[str, Any]]
    ) -> dict[int, dict[str, Any]]:
        """The reported walls, plus any created here and not listed yet.

        A new wall may have no size, and the family's controllers can answer
        that such a wall does not exist (Darwin Control FW 1.50.02).
        Reading the walls back right after Create would drop the new wall
        before it could be picked to be sized, so it stays until it is listed.
        """
        known = set(self.list_children("video_wall"))
        self._unsized_walls = (self._unsized_walls & known) - walls.keys()
        return walls | {n: {} for n in self._unsized_walls}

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
        """The encoder's preview URLs (FW 1.00.17 §6), best-effort: SS STATUS
        may be absent on some shipping firmware, and a failure never drops the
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
# header word positions, not whitespace-split. These parsers are shared with
# (and hardware-validated on) the Chazy Control Pro family.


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
        elif s == "Domain Name":
            if i + 1 < n:
                system["hostname"] = lines[i + 1].strip()
            i += 2
            continue
        i += 1
    return {"system": system, "encoders": encoders, "decoders": decoders}


def _parse_gpio(text: str) -> dict[str, Any]:
    """Parse GET GPIO 0 STATUS into gpio{1..4}_dir / gpio{1..4}_level."""
    out: dict[str, Any] = {}
    for ln in text.split("\n"):
        parts = ln.split()
        if len(parts) >= 4 and parts[0].isdigit():
            n = int(parts[0])
            if 1 <= n <= 4:
                out[f"gpio{n}_dir"] = parts[1]
                get = parts[-1]
                out[f"gpio{n}_level"] = int(get) if get.lstrip("-").isdigit() else 0
    return out


def _parse_wall_status(text: str) -> dict[int, dict[str, Any]]:
    """Parse GET WALL STATUS. Each video wall is a ``VW Col Row CfgSel Name``
    header + a single data row, followed by an OutID grid and per-preset class
    detail (decoration the schema doesn't track). The device's ``NULL`` name
    sentinel (an unnamed wall) is normalised to an empty string. Shared with
    the Chazy Control Pro family.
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


def _parse_pin(values: list[str], out: dict[str, Any]) -> None:
    """Parse the >>Pin per-IO rows.

    Row layout per port: ``(N) IOVOL IODIR IODAT IRVOL RLY PHY``. Port 2 omits
    the IRVOL and PHY columns (e.g. ``(2) 12 Out 0 Open``), so fields are found
    by recognising their values rather than by fixed column index. Offline
    devices report a single ``NA`` (skipped).
    """
    for ln in values:
        toks = ln.split()
        if not toks or not toks[0].startswith("("):
            continue
        idx = toks[0].strip("()")
        if idx not in ("1", "2"):
            continue
        p = f"io{idx}_"
        for j, tok in enumerate(toks):
            if tok in ("In", "Out"):
                out[p + "dir"] = tok
                nxt = toks[j + 1] if j + 1 < len(toks) else ""
                if nxt.lstrip("-").isdigit():
                    out[p + "level"] = int(nxt)
            elif tok in ("Open", "Close"):
                out[p + "relay"] = tok
            elif tok in ("Copper", "Fiber"):
                out[p + "phy"] = tok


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
            _parse_pin(values, out)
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


def _derive_preview(mainstream_url: str, substream_url: str) -> tuple[str, str]:
    """Pick an encoder's preview stream and classify its format.

    Returns ``(preview_url, preview_format)`` for the generic preview-source
    convention (see ``creating-drivers.md`` / ``AGENTS.md``). Prefers the
    mainstream URL — on live Gen-2 4K hardware that is the MJPEG
    ``?action=stream`` form — and falls back to the substream (the Gen-1 RTSP
    variant). ``preview_format`` is ``rtsp`` for an ``rtsp://`` URL, else
    ``mjpeg``. Both empty when neither stream is present (offline / ``NA``).
    """
    url = (mainstream_url or "").strip() or (substream_url or "").strip()
    if not url:
        return "", ""
    return url, ("rtsp" if url.lower().startswith("rtsp") else "mjpeg")


def _reported_walls(resp: str) -> dict[int, dict[str, Any]] | None:
    """The walls in a wall report; none for a refusal (no such wall), None for
    a reply that is neither and so says nothing about the walls."""
    if resp.lstrip().startswith("[ERROR]"):
        return {}
    return _parse_wall_status(resp) if "Video Wall Info" in resp else None


def _parse_ss_status(text: str) -> dict[str, str]:
    """Parse ``GET ENC [n] SS STATUS`` into ``{mainstream_url, substream_url}``
    (FW 1.00.17 §6.1). The banner carries a ``>>MainStream URL`` /
    ``>>SubStream URL`` marker, each followed by the URL (or ``NA``) on the next
    line. ``NA`` (no stream of that kind on this generation) normalises to ``""``.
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
            tail = toks[6:]
            if len(tail) >= 1:
                out["multicast"] = tail[0] == "On"
            if len(tail) >= 2:
                out["video_output"] = tail[1] == "On"
            if len(tail) >= 3:
                out["video_mute"] = tail[2] == "On"
        elif ">>Sel" in label:
            for k, val in zip(sel_keys, _slash_ints(v0)):
                out[k] = val
        elif ">>SAC" in label:
            _parse_sac_guest(v0, out, with_osp=True)
        elif ">>Pin" in label:
            _parse_pin(values, out)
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
# are coerced to bare ints by _coerce_child_ids before formatting. This is the
# command surface the FW 1.00.17 Chazy Control API reference documents — the
# Pro-only modules and the Pro per-endpoint/Dante/network carryovers the
# reference does not list have been removed (see the module docstring).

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
    "enc_cec_send": "SET ENC {encoder_id} CEC SEND {data}",
    "enc_ir_send": "SET ENC {encoder_id} IR SEND {data}",
    "enc_guest_config": "SET ENC {encoder_id} GUEST {state} BR {baud} BIT {bits}",
    "enc_guest_start": "SET ENC {encoder_id} GUEST",
    "enc_ipmode": "SET ENC {encoder_id} IPMODE {mode}",
    "enc_static_ip": "SET ENC {encoder_id} STATIC IP {ip}",
    "enc_static_gateway": "SET ENC {encoder_id} STATIC GATEWAY {gateway}",
    "enc_static_mask": "SET ENC {encoder_id} STATIC MASK {mask}",
    "enc_network_reboot": "SET ENC {encoder_id} NETWORK REBOOT",
    "enc_preset_ipmode": "SET ENC PRESET IPMODE {mode}",
    "enc_preset_start_ip": "SET ENC PRESET START IP {ip}",
    "enc_preset_end_ip": "SET ENC PRESET END IP {ip}",
    "enc_preset_gw": "SET ENC PRESET GW {gateway}",
    "enc_preset_sm": "SET ENC PRESET SM {mask}",
    "enc_preset_apply": "SET ENC PRESET APPLY",
    "enc_reboot": "SET ENC {encoder_id} REBOOT",
    "enc_reset": "SET ENC {encoder_id} RESET",
    # Secondary (preview) stream
    "enc_ss_main": "SET ENC {encoder_id} SS MAINENCATTR E {codec} H {width} V {height} B {bitrate}",
    "enc_ss_sub": "SET ENC {encoder_id} SS SUBENCATTR E {codec} H {width} V {height} B {bitrate}",
    "enc_ss_workmode": "SET ENC {encoder_id} SS WORKMODE {mode}",
    "enc_ss_network": "SET ENC {encoder_id} SS NETWORK IP {ip} MASK {mask} GATEWAY {gateway}",
    "enc_ss_vlan_tag": "SET ENC {encoder_id} SS VLTAG ON {tag}",
    "enc_ss_vlan_tag_off": "SET ENC {encoder_id} SS VLTAG OFF",
    "enc_ss_reboot": "SET ENC {encoder_id} SS REBOOT",
    "enc_ss_reset": "SET ENC {encoder_id} SS RESET",
    # Decoder
    "dec_set_name": "SET DEC {decoder_id} NAME {name}",
    "dec_route": "SET DEC {decoder_id} SWITCH {encoder_id} {signal}",
    "dec_led": "SET DEC {decoder_id} LED {state}",
    "dec_led_timeout": "SET DEC {decoder_id} LED ON 90",
    "dec_multicast": "SET DEC {decoder_id} MULTICAST {state}",
    "dec_dante_bridge": "SET DEC {decoder_id} DANTE BRIDGE {state}",
    "dec_dante_vlan": "SET DEC {decoder_id} DANTE VLAN {state}",
    "dec_dante_vlan_tag": "SET DEC {decoder_id} DANTE VLAN TAG {tag}",
    "dec_output": "SET DEC {decoder_id} OUTPUT {state}",
    "dec_output_mute": "SET DEC {decoder_id} OUTPUT MUTE {state}",
    "dec_output_osd": "SET DEC {decoder_id} OUTPUT OSD {state}",
    "dec_output_resolution": "SET DEC {decoder_id} OUTPUT RESOLUTION {resolution}",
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
    "dec_guest_config": "SET DEC {decoder_id} GUEST {state} BR {baud} BIT {bits}",
    "dec_guest_start": "SET DEC {decoder_id} GUEST",
    "dec_ipmode": "SET DEC {decoder_id} IPMODE {mode}",
    "dec_static_ip": "SET DEC {decoder_id} STATIC IP {ip}",
    "dec_static_gateway": "SET DEC {decoder_id} STATIC GATEWAY {gateway}",
    "dec_static_mask": "SET DEC {decoder_id} STATIC MASK {mask}",
    "dec_network_reboot": "SET DEC {decoder_id} NETWORK REBOOT",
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
    # Dante (controller-level, addressed by Dante device name)
    "dante_set_name": "SET DANTE DEV {devname} NAME {name}",
    "dante_set_srate": "SET DANTE DEV {devname} SRATE {rate}",
    "dante_set_encoding": "SET DANTE DEV {devname} ENC {encoding}",
    "dante_set_latency": "SET DANTE DEV {devname} LATENCY {latency}",
    "dante_txchn_name": "SET DANTE DEV {devname} {flow} TXCHN {channel} NAME {name}",
    "dante_txflow_add": "SET DANTE DEV {devname} {flow} TXFLOW {name} ID {flow_id} SLOT {slot}",
    "dante_txflow_delete": "SET DANTE DEV {devname} {flow} TXFLOW {flow_id} DELETE",
    "dante_rxchn_name": "SET DANTE DEV {devname} {flow} RXCHN {channel} NAME {name}",
    "dante_rxchn_subscribe": (
        "SET DANTE DEV {devname} {flow} RXCHN {channel} SOURCE {txdev} CHN {src_channel}"
    ),
    "dante_search": "DANTE DEV SEARCH",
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
    "net_telnet_port": "SET NETWORK TELNET PORT {port}",
    "net_https": "SET NETWORK HTTPS {state}",
    # §9.8 "Modify the domain name": SET NETWORK DNS <hostname> (sets <name>.local,
    # restarts the controller). FW 1.00.17 has no DNS-server (MODE/PREFER/BACKUP)
    # command, so that form was removed (it would mis-set the hostname).
    "net_hostname": "SET NETWORK DNS {hostname}",
}

# Lifecycle commands: send the wire, then mutate the platform child registry.
# The standard Control's only create/delete child type beyond enc/dec is the
# video wall (Pro-only group/event/schedule/media/Dante-preset/config-preset
# lifecycle commands are not present).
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
}

# Destructive commands that require a 'Yes' confirmation (handled by
# _send_with_confirm). Mapped to their base wire command.
_RESET_CONFIRM: dict[str, str] = {
    "reset_system_confirm": "SET RESET",
    "reset_network_confirm": "SET RESET NETWORK",
    "reset_all_confirm": "SET RESET ALL",
}

# Decoder settings the controller accepts via SET but never reports in
# GET DEC STATUS. After a successful SET, optimistically write the commanded
# value into child state so the IDE reflects it (maps to (child_type, id_param,
# value-builder)).
_POST_SET_STATE: dict[str, tuple[str, str, Any]] = {
    "dec_output_osd": ("decoder", "decoder_id", lambda p: {"osd": p["state"] == "ON"}),
    "dec_arp": ("decoder", "decoder_id", lambda p: {"arp": p["path"]}),
    "dec_earc_downgrade": ("decoder", "decoder_id", lambda p: {"earc_downgrade": p["state"] == "ON"}),
}


# Telnet is the connection this driver controls the unit over.
_TELNET_PORT_WORDS = {
    "help": "Changes the controller's Telnet port (default 23). "
            "This control connection then has to use the new port.",
    "confirm": "OpenAVC is connected on the Telnet port. After the change, set "
               "the same port in this device's settings, or it stays offline.",
}


# The preview (secondary) stream's choices: the controller takes the position
# in the list, the person picks the word.
_SS_MAIN_BITRATES = ["1Mb", "2Mb", "4Mb", "6Mb", "8Mb", "10Mb", "12Mb", "16Mb", "20Mb"]
_SS_SUB_BITRATES = ["128kb", "256kb", "512kb", "1Mb", "2Mb"]
_GEN_1 = "Gen 1 encoders only."


def _ss_choice(label: str, words: list[str]) -> dict[str, Any]:
    return {"type": "enum", "required": True, "label": label,
            "values": [{"value": str(i), "label": w} for i, w in enumerate(words)]}


def _ss_size(label: str, low: int, high: int) -> dict[str, Any]:
    return {"type": "integer", "required": True, "min": low, "max": high,
            "label": label, "help": "An even number of pixels."}


def _wall_commands(enc_id, dec_id) -> dict[str, dict[str, Any]]:
    """The video wall commands' labels, params and help."""
    return {
        "wall_create": {"label": "Video Wall: Create", "params": {
            "wall_id": {"type": "integer", "required": True, "min": 1, "max": HDL_MAX, "label": "Wall"}},
            "help": "Creates a video wall with this ID. Set its size next: until then the "
                    "controller refuses its other settings."},
        "wall_delete": {"label": "Video Wall: Delete", "params": {
            "wall_id": {"type": "integer", "required": True, "min": 1, "max": HDL_MAX, "label": "Wall"}},
            "confirm": "Deletes the video wall from the controller."},
        "wall_set_name": {"label": "Video Wall: Set Name", "params": {
            "wall_id": _wall_id(), "name": {"type": "string", "required": True, "help": "Up to 16 characters."}}},
        "wall_set_size": {"label": "Video Wall: Set Size", "params": {
            "wall_id": _wall_id(), "columns": {"type": "integer", "required": True, "min": 1, "max": 9},
            "rows": {"type": "integer", "required": True, "min": 1, "max": 9}},
            "help": "Sets the wall's columns and rows. The controller starts the wall "
                    "over at the new size, so name it and set up its presets afterwards.",
            "confirm": "Starts the video wall over at this size, clearing its name and presets."},
        "wall_set_dec": {"label": "Video Wall: Place Decoder", "params": {
            "wall_id": _wall_id(), "decoder_id": dec_id("Decoder (0 = remove)"),
            "h": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Column"},
            "v": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Row"}}},
        "wall_create_preset": {"label": "Video Wall: Create Preset", "params": {
            "wall_id": _wall_id(), "preset": _preset()}},
        "wall_delete_preset": {"label": "Video Wall: Delete Preset", "params": {
            "wall_id": _wall_id(), "preset": _preset()},
            "confirm": "Deletes this video wall preset."},
        "wall_set_preset_name": {"label": "Video Wall: Set Preset Name", "params": {
            "wall_id": _wall_id(), "preset": _preset(), "name": {"type": "string", "required": True}}},
        "wall_apply_preset": {"label": "Video Wall: Apply Preset", "params": {
            "wall_id": _wall_id(), "preset": _preset()}},
        "wall_preset_class": {"label": "Video Wall: Preset Class Cell", "params": {
            "wall_id": _wall_id(), "preset": _preset(), "cls": _cls(),
            "h": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Column"},
            "v": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Row"}}},
        "wall_preset_class_source": {"label": "Video Wall: Preset Class Source", "params": {
            "wall_id": _wall_id(), "preset": _preset(), "cls": _cls(), "encoder_id": enc_id()}},
        "wall_preset_matrix": {"label": "Video Wall: Preset Matrix Cell", "params": {
            "wall_id": _wall_id(), "preset": _preset(),
            "h": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Column"},
            "v": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Row"}}},
        "wall_preset_matrix_source": {"label": "Video Wall: Preset Matrix Source", "params": {
            "wall_id": _wall_id(), "preset": _preset(),
            "h": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Column"},
            "v": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Row"},
            "encoder_id": enc_id()}},
        "wall_bezel_width": {"label": "Video Wall: Bezel Width", "params": {
            "wall_id": _wall_id(),
            "h": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Column"},
            "v": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Row"},
            "bw": {"type": "integer", "required": True, "min": 100, "max": 1000, "label": "Base Width"},
            "iw": {"type": "integer", "required": True, "min": 100, "max": 1000, "label": "Image Width"}}},
        "wall_bezel_height": {"label": "Video Wall: Bezel Height", "params": {
            "wall_id": _wall_id(),
            "h": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Column"},
            "v": {"type": "integer", "required": True, "min": 1, "max": 9, "label": "Row"},
            "bh": {"type": "integer", "required": True, "min": 100, "max": 1000, "label": "Base Height"},
            "ih": {"type": "integer", "required": True, "min": 100, "max": 1000, "label": "Image Height"}}},
    }


def _preview_commands(enc_id) -> dict[str, dict[str, Any]]:
    """The encoder preview (secondary) stream's commands: Gen 1 encoders only."""
    return {
        "enc_ss_main": {"label": "Encoder Preview: Main Stream", "params": {
            "encoder_id": enc_id(), "codec": _ss_choice("Codec", ["h264", "h265"]),
            "width": _ss_size("Width", 960, 1920), "height": _ss_size("Height", 540, 1080),
            "bitrate": _ss_choice("Bitrate", _SS_MAIN_BITRATES)},
            "help": "Sets how the encoder's main preview stream is encoded. " + _GEN_1},
        "enc_ss_sub": {"label": "Encoder Preview: Substream", "params": {
            "encoder_id": enc_id(), "codec": _ss_choice("Codec", ["h264", "h265"]),
            "width": _ss_size("Width", 320, 960), "height": _ss_size("Height", 180, 540),
            "bitrate": _ss_choice("Bitrate", _SS_SUB_BITRATES)},
            "help": "Sets how the encoder's preview substream is encoded. " + _GEN_1},
        "enc_ss_workmode": {"label": "Encoder Preview: Network Mode", "params": {
            "encoder_id": enc_id(), "mode": _ss_choice("Mode", ["Follow", "DHCP", "Static"])},
            "help": "Sets where the preview stream gets its network address. " + _GEN_1},
        "enc_ss_network": {"label": "Encoder Preview: Network Address", "params": {
            "encoder_id": enc_id(), "ip": _ipparam(), "mask": _ipparam("Subnet Mask"),
            "gateway": _ipparam("Gateway")},
            "help": "Sets the preview stream's own address. It takes effect only with the "
                    "network mode on DHCP or Static. " + _GEN_1},
        "enc_ss_vlan_tag": {"label": "Encoder Preview: VLAN Tag", "params": {
            "encoder_id": enc_id(),
            "tag": {"type": "integer", "required": True, "min": 1, "max": 4094, "label": "VLAN ID"}},
            "help": "Tags the preview stream with a VLAN ID. " + _GEN_1},
        "enc_ss_vlan_tag_off": {"label": "Encoder Preview: VLAN Tag Off", "params": {
            "encoder_id": enc_id()},
            "help": "Stops tagging the preview stream. " + _GEN_1},
        "enc_ss_reboot": {"label": "Encoder Preview: Reboot", "params": {"encoder_id": enc_id()},
                          "help": "Restarts the encoder's preview stream module. " + _GEN_1},
        "enc_ss_reset": {"label": "Encoder Preview: Factory Reset", "params": {
            "encoder_id": enc_id()},
            "help": "Returns the preview stream to its factory settings. " + _GEN_1,
            "confirm": "Returns the encoder's preview stream to its factory settings."},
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
        "reboot_controller": {"label": "Reboot Controller", "params": {},
                              # A Control Pro (FW 1.10.11) was back in 21 s.
                              "restarts_device_for": 60,
                              "help": "Reboot the controller."},
        "set_rs232_baud": {
            "label": "Set RS-232 Baud", "params": {
                "baud": {"type": "enum", "values": ["0", "1", "2", "3", "4"], "required": True,
                         "help": "0:115200 1:57600 2:38400 3:19200 4:9600"},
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
            "encoder_id": enc_id(), "state": onoff}},
        "enc_dante_vlan": {"label": "Encoder: Dante VLAN", "params": {
            "encoder_id": enc_id(), "state": onoff}},
        "enc_dante_vlan_tag": {"label": "Encoder: Dante VLAN Tag", "params": {
            "encoder_id": enc_id(), "tag": {"type": "integer", "required": True, "min": 1, "max": 4095}}},
        "enc_audio_input": {"label": "Encoder: Audio Input", "params": {
            "encoder_id": enc_id(), "source": {"type": "enum", "values": ["HDMI", "ANA"],
                                               "required": True}}},
        "enc_edid_copy": {"label": "Encoder: Copy EDID from Decoder", "params": {
            "encoder_id": enc_id(), "decoder_id": dec_id()}},
        "enc_edid_default": {"label": "Encoder: Set Default EDID", "params": {
            "encoder_id": enc_id(), "edid": {"type": "string", "required": True,
                                             "help": "EDID preset index (00-23 built-in; 25 = User EDID 1, 26 = User EDID 2)."}}},
        "enc_ir_vol": {"label": "Encoder: IR Voltage", "params": {
            "encoder_id": enc_id(), "voltage": {"type": "enum", "values": ["5V", "12V"],
                                                "required": True}}},
        "enc_io_vol": {"label": "Encoder: IO Voltage", "params": {
            "encoder_id": enc_id(), "voltage": {"type": "enum", "values": ["5V", "12V"],
                                                "required": True}}},
        "enc_io_dir": {"label": "Encoder: IO Direction", "params": {
            "encoder_id": enc_id(), "port": {"type": "enum", "values": ["1", "2"], "required": True},
            "direction": {"type": "enum", "values": ["IN", "OUT"], "required": True}}},
        "enc_io_out": {"label": "Encoder: IO Output Level", "params": {
            "encoder_id": enc_id(), "port": {"type": "enum", "values": ["1", "2"], "required": True},
            "level": {"type": "enum", "values": ["0", "1"], "required": True}}},
        "enc_relay": {"label": "Encoder: Relay", "params": {
            "encoder_id": enc_id(), "relay": {"type": "enum", "values": ["1", "2"], "required": True},
            "state": {"type": "enum", "values": ["OPEN", "CLOSE"], "required": True}}},
        "enc_sac": {"label": "Encoder: Shared Audio Pin", "params": {
            "encoder_id": enc_id(), "mode": {"type": "enum", "values": ["ARC", "CEC", "OFF"],
                                             "required": True}}},
        "enc_net": {"label": "Encoder: Network PHY", "params": {
            "encoder_id": enc_id(), "phy": {"type": "enum", "values": ["FIBER", "COPPER"],
                                            "required": True}}},
        "enc_cec_send": {"label": "Encoder: Send CEC", "params": {
            "encoder_id": enc_id(), "data": {"type": "string", "required": True,
                                             "help": "Hex bytes, e.g. '40 04'."}}},
        "enc_ir_send": {"label": "Encoder: Send IR", "params": {
            "encoder_id": enc_id(), "data": {"type": "string", "required": True,
                                             "help": "Hex IR data."}}},
        "enc_led_timeout": {"label": "Encoder: Flash LED (90s)", "params": {"encoder_id": enc_id()}},
        "enc_guest_config": {"label": "Encoder: Serial Guest Config", "params": {
            "encoder_id": enc_id(), "state": onoff, "baud": _baud(),
            "bits": {"type": "string", "required": True, "help": "Data/parity/stop, e.g. 8n1"}}},
        "enc_guest_start": {"label": "Encoder: Start Serial Guest", "params": {"encoder_id": enc_id()},
                            "help": "Enter interactive serial guest mode (exit with Exit Serial Guest)."},
        "enc_ipmode": {"label": "Encoder: IP Mode", "params": {
            "encoder_id": enc_id(), "mode": _ipmode_ds()}},
        "enc_static_ip": {"label": "Encoder: Static IP", "params": {
            "encoder_id": enc_id(), "ip": _ipparam()}},
        "enc_static_gateway": {"label": "Encoder: Static Gateway", "params": {
            "encoder_id": enc_id(), "gateway": _ipparam("Gateway")}},
        "enc_static_mask": {"label": "Encoder: Static Mask", "params": {
            "encoder_id": enc_id(), "mask": _ipparam("Subnet Mask")}},
        "enc_network_reboot": {"label": "Encoder: Reboot NIC", "params": {"encoder_id": enc_id()}},
        "enc_preset_ipmode": {"label": "Encoder Preset: IP Mode", "params": {"mode": _ipmode_012()}},
        "enc_preset_start_ip": {"label": "Encoder Preset: Start IP", "params": {"ip": _ipparam()}},
        "enc_preset_end_ip": {"label": "Encoder Preset: End IP", "params": {"ip": _ipparam()}},
        "enc_preset_gw": {"label": "Encoder Preset: Gateway", "params": {"gateway": _ipparam("Gateway")}},
        "enc_preset_sm": {"label": "Encoder Preset: Subnet Mask", "params": {"mask": _ipparam("Subnet Mask")}},
        "enc_preset_apply": {"label": "Encoder Preset: Apply", "params": {}},
        "enc_reboot": {"label": "Encoder: Reboot", "params": {"encoder_id": enc_id()}},
        "enc_reset": {"label": "Encoder: Factory Reset", "params": {"encoder_id": enc_id()},
                      "confirm": "Returns the encoder to its factory settings, erasing its configuration."},

        **_preview_commands(enc_id),

        # ── Decoder ──
        "dec_set_name": {"label": "Decoder: Set Name", "params": {
            "decoder_id": dec_id(), "name": {"type": "string", "required": True}}},
        "dec_set_id": {"label": "Decoder: Renumber", "params": {
            "decoder_id": dec_id(), "new_id": {"type": "integer", "required": True, "min": 1,
                                               "max": DEC_MAX, "label": "New ID"}}},
        "dec_delete": {"label": "Decoder: Delete", "params": {"decoder_id": dec_id()},
                       "confirm": "Removes the decoder from the system configuration."},
        "dec_route": {"label": "Decoder: Route Source", "params": {
            "decoder_id": dec_id(), "encoder_id": enc_id("Encoder (0 = clear/follow)"),
            "signal": {"type": "enum", "values": SIGNAL_TYPES, "required": True}},
            "help": "Routes the chosen encoder to the decoder, for every signal (ALL) or one "
                    "signal only. Video, audio, IR, RS-232, USB, or CEC routed alone stays on "
                    "that encoder when ALL is routed later; route it to encoder 0 to have it "
                    "follow ALL again. With ALL, encoder 0 clears the route."},
        "dec_led": {"label": "Decoder: Power LED Flash", "params": {
            "decoder_id": dec_id(), "state": onoff}},
        "dec_multicast": {"label": "Decoder: Multicast", "params": {
            "decoder_id": dec_id(), "state": onoff}},
        "dec_dante_bridge": {"label": "Decoder: Dante Bridge", "params": {
            "decoder_id": dec_id(), "state": onoff}},
        "dec_dante_vlan": {"label": "Decoder: Dante VLAN", "params": {
            "decoder_id": dec_id(), "state": onoff}},
        "dec_dante_vlan_tag": {"label": "Decoder: Dante VLAN Tag", "params": {
            "decoder_id": dec_id(), "tag": {"type": "integer", "required": True, "min": 1, "max": 4095}}},
        "dec_output": {"label": "Decoder: Output", "params": {
            "decoder_id": dec_id(), "state": onoff}, "help": "HDMI output on/off."},
        "dec_output_mute": {"label": "Decoder: Output Mute", "params": {
            "decoder_id": dec_id(), "state": onoff}},
        "dec_output_osd": {"label": "Decoder: ID OSD", "params": {
            "decoder_id": dec_id(), "state": onoff}},
        "dec_output_resolution": {"label": "Decoder: Output Resolution", "params": {
            "decoder_id": dec_id(), "resolution": {"type": "string", "required": True,
                                                   "help": "Resolution index (00-13)."}}},
        "dec_output_rotate": {"label": "Decoder: Output Rotate", "params": {
            "decoder_id": dec_id(), "rotate": {"type": "enum", "values": _ROTATE_CHOICES,
                                               "required": True, "help": "Degrees."}}},
        "dec_output_flip": {"label": "Decoder: Output Flip", "params": {
            "decoder_id": dec_id(), "flip": {"type": "enum", "values": ["HOR", "VER", "OFF"],
                                             "required": True}}},
        "dec_mode": {"label": "Decoder: Output Mode", "params": {
            "decoder_id": dec_id(), "mode": {"type": "enum", "values": ["MX", "VW"], "required": True}}},
        "dec_ir_vol": {"label": "Decoder: IR Voltage", "params": {
            "decoder_id": dec_id(), "voltage": {"type": "enum", "values": ["5V", "12V"],
                                                "required": True}}},
        "dec_io_vol": {"label": "Decoder: IO Voltage", "params": {
            "decoder_id": dec_id(), "voltage": {"type": "enum", "values": ["5V", "12V"],
                                                "required": True}}},
        "dec_io_dir": {"label": "Decoder: IO Direction", "params": {
            "decoder_id": dec_id(), "port": {"type": "enum", "values": ["1", "2"], "required": True},
            "direction": {"type": "enum", "values": ["IN", "OUT"], "required": True}}},
        "dec_io_out": {"label": "Decoder: IO Output Level", "params": {
            "decoder_id": dec_id(), "port": {"type": "enum", "values": ["1", "2"], "required": True},
            "level": {"type": "enum", "values": ["0", "1"], "required": True}}},
        "dec_relay": {"label": "Decoder: Relay", "params": {
            "decoder_id": dec_id(), "relay": {"type": "enum", "values": ["1", "2"], "required": True},
            "state": {"type": "enum", "values": ["OPEN", "CLOSE"], "required": True}}},
        "dec_arp": {"label": "Decoder: Audio Return Path", "params": {
            "decoder_id": dec_id(), "path": {"type": "enum", "values": ["ARC", "SPDIF"],
                                             "required": True}}},
        "dec_earc_downgrade": {"label": "Decoder: eARC Downgrade", "params": {
            "decoder_id": dec_id(), "state": onoff}},
        "dec_sac": {"label": "Decoder: Shared Audio Pin", "params": {
            "decoder_id": dec_id(), "mode": {"type": "enum", "values": ["ARC", "CEC", "OFF"],
                                             "required": True}}},
        "dec_net": {"label": "Decoder: Network PHY", "params": {
            "decoder_id": dec_id(), "phy": {"type": "enum", "values": ["FIBER", "COPPER"],
                                            "required": True}}},
        "dec_usb_data": {"label": "Decoder: USB Data", "params": {
            "decoder_id": dec_id(), "state": onoff}},
        "dec_cec_send": {"label": "Decoder: Send CEC", "params": {
            "decoder_id": dec_id(), "data": {"type": "string", "required": True}}},
        "dec_ir_send": {"label": "Decoder: Send IR", "params": {
            "decoder_id": dec_id(), "data": {"type": "string", "required": True}}},
        "dec_led_timeout": {"label": "Decoder: Flash LED (90s)", "params": {"decoder_id": dec_id()}},
        "dec_guest_config": {"label": "Decoder: Serial Guest Config", "params": {
            "decoder_id": dec_id(), "state": onoff, "baud": _baud(),
            "bits": {"type": "string", "required": True, "help": "Data/parity/stop, e.g. 8n1"}}},
        "dec_guest_start": {"label": "Decoder: Start Serial Guest", "params": {"decoder_id": dec_id()},
                            "help": "Enter interactive serial guest mode (exit with Exit Serial Guest)."},
        "dec_ipmode": {"label": "Decoder: IP Mode", "params": {
            "decoder_id": dec_id(), "mode": _ipmode_ds()}},
        "dec_static_ip": {"label": "Decoder: Static IP", "params": {
            "decoder_id": dec_id(), "ip": _ipparam()}},
        "dec_static_gateway": {"label": "Decoder: Static Gateway", "params": {
            "decoder_id": dec_id(), "gateway": _ipparam("Gateway")}},
        "dec_static_mask": {"label": "Decoder: Static Mask", "params": {
            "decoder_id": dec_id(), "mask": _ipparam("Subnet Mask")}},
        "dec_network_reboot": {"label": "Decoder: Reboot NIC", "params": {"decoder_id": dec_id()}},
        "dec_preset_ipmode": {"label": "Decoder Preset: IP Mode", "params": {"mode": _ipmode_012()}},
        "dec_preset_start_ip": {"label": "Decoder Preset: Start IP", "params": {"ip": _ipparam()}},
        "dec_preset_end_ip": {"label": "Decoder Preset: End IP", "params": {"ip": _ipparam()}},
        "dec_preset_gw": {"label": "Decoder Preset: Gateway", "params": {"gateway": _ipparam("Gateway")}},
        "dec_preset_sm": {"label": "Decoder Preset: Subnet Mask", "params": {"mask": _ipparam("Subnet Mask")}},
        "dec_preset_apply": {"label": "Decoder Preset: Apply", "params": {}},
        "dec_reboot": {"label": "Decoder: Reboot", "params": {"decoder_id": dec_id()}},
        "dec_reset": {"label": "Decoder: Factory Reset", "params": {"decoder_id": dec_id()},
                      "confirm": "Returns the decoder to its factory settings, erasing its configuration."},
        "exit_guest": {"label": "Exit Serial Guest Mode", "params": {},
                       "help": "Exit encoder/decoder RS-232 guest mode."},

        **_wall_commands(enc_id, dec_id),

        # ── Dante (routing / device management; Dante Presets are Pro-only) ──
        "dante_set_name": {"label": "Dante: Set Name", "params": {
            "devname": _devname(), "name": {"type": "string", "required": True}}},
        "dante_set_srate": {"label": "Dante: Set Sample Rate", "params": {
            "devname": _devname(), "rate": {"type": "string", "required": True}}},
        "dante_set_encoding": {"label": "Dante: Set Encoding", "params": {
            "devname": _devname(), "encoding": {"type": "string", "required": True}}},
        "dante_set_latency": {"label": "Dante: Set Latency", "params": {
            "devname": _devname(), "latency": {"type": "string", "required": True}}},
        "dante_txchn_name": {"label": "Dante: TX Channel Name", "params": {
            "devname": _devname(), "flow": _flow(),
            "channel": {"type": "integer", "required": True, "label": "Channel"},
            "name": {"type": "string", "required": True}}},
        "dante_txflow_add": {"label": "Dante: Add TX Flow", "params": {
            "devname": _devname(), "flow": _flow(), "name": {"type": "string", "required": True},
            "flow_id": {"type": "integer", "required": True, "label": "Flow ID"},
            "slot": {"type": "string", "required": True, "label": "Slots",
                     "help": "Transmit channel IDs, e.g. 1:2:3"}}},
        "dante_txflow_delete": {"label": "Dante: Delete TX Flow", "params": {
            "devname": _devname(), "flow": _flow(),
            "flow_id": {"type": "integer", "required": True, "label": "Flow ID"}},
            "confirm": "Deletes this multicast transmit flow from the Dante device."},
        "dante_rxchn_name": {"label": "Dante: RX Channel Name", "params": {
            "devname": _devname(), "flow": _flow(),
            "channel": {"type": "integer", "required": True, "label": "Channel"},
            "name": {"type": "string", "required": True}}},
        "dante_rxchn_subscribe": {"label": "Dante: Subscribe RX Channel", "params": {
            "devname": _devname(), "flow": _flow(),
            "channel": {"type": "integer", "required": True, "label": "Channel"},
            "txdev": {"type": "string", "required": True, "label": "Source Device"},
            "src_channel": {"type": "integer", "required": True, "label": "Source Channel"}}},
        "dante_search": {"label": "Dante: Search Devices", "params": {}},

        # ── Device management ──
        "search": {"label": "Search for Devices", "params": {},
                   "help": "Search the Video LAN for new encoders/decoders."},
        "search_reset": {"label": "Reset Search Results", "params": {}},
        "add_auto_all": {"label": "Add All New Devices", "params": {},
                         "help": "Add every newly-found encoder/decoder to the system."},
        "add_dev_enc": {"label": "Add Encoder from Search", "params": {
            "dev": {"type": "integer", "required": True, "min": 1, "label": "Search Index"},
            "encoder_id": {"type": "integer", "required": True, "min": 0, "max": ENC_MAX,
                           "label": "Assign ID", "help": "0 = auto-assign next free ID."}}},
        "add_dev_dec": {"label": "Add Decoder from Search", "params": {
            "dev": {"type": "integer", "required": True, "min": 1, "label": "Search Index"},
            "decoder_id": {"type": "integer", "required": True, "min": 0, "max": DEC_MAX,
                           "label": "Assign ID", "help": "0 = auto-assign next free ID."}}},
        "add_dev_reset": {"label": "Reset All Devices", "params": {},
                          "help": "Wipe all encoders/decoders/video walls/search from the system.",
                          "confirm": "Removes every encoder, decoder and video wall from the system, and the search results."},

        # ── GPIO ──
        "gpio_dir": {"label": "GPIO: Set Direction", "params": {
            "gpio": {"type": "enum", "values": ["1", "2", "3", "4"], "required": True},
            "direction": {"type": "enum", "values": ["IN", "OUT"], "required": True}}},
        "gpio_level": {"label": "GPIO: Set Output Level", "params": {
            "gpio": {"type": "enum", "values": ["1", "2", "3", "4"], "required": True},
            "level": {"type": "enum", "values": ["Low", "High"], "required": True}}},

        # ── Network ──
        "net_dhcp": {"label": "Network: DHCP", "params": {
            "lan": _lan(), "state": onoff}},
        "net_static_ip": {"label": "Network: Static IP", "params": {
            "lan": _lan(), "ip": {"type": "string", "required": True}}},
        "net_static_gateway": {"label": "Network: Static Gateway", "params": {
            "lan": _lan(), "gateway": {"type": "string", "required": True}}},
        "net_static_mask": {"label": "Network: Static Mask", "params": {
            "lan": _lan(), "mask": {"type": "string", "required": True}}},
        "net_reboot": {"label": "Network: Reboot NIC", "params": {}},
        "net_telnet_port": {"label": "Network: Telnet Port", "params": {
            "port": {"type": "integer", "required": True, "min": 22, "max": 65535}}, **_TELNET_PORT_WORDS},
        "net_https": {"label": "Network: HTTPS", "params": {"state": onoff}},
        # A Control Pro (FW 1.10.11) was back in 25 s.
        "net_hostname": {"label": "Network: Hostname", "restarts_device_for": 60, "params": {
            "hostname": {"type": "string", "required": True,
                         "help": "Sets <name>.local and restarts the controller."}}},
    }
    return cmds


def _wall_id():
    return {"type": "child_id", "child_type": "video_wall", "required": True, "label": "Wall"}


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


ChazyControlDriver.DRIVER_INFO["commands"] = _build_commands()

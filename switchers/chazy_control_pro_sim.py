"""
TurtleAV Chazy Control Pro — Simulator.

Stateful TCP simulator for the chazy_control_pro driver. It reproduces the
real controller's telnet API (TAV-CHAZY-CLTPRO FW 1.10.11):

  - On connect: Telnet IAC option negotiation, a welcome banner, and the
    ``CONTROLLER> `` prompt.
  - Strictly request/response: every command is echoed, the response body is
    emitted, then ``CONTROLLER> `` is re-printed (the prompt is the
    end-of-response marker the driver frames on). A command the controller
    restarts for has no prompt after its reply.
  - Status / detail banners are fixed-width column tables whose Type/Net/Ver/
    Name/Pin/LAN2 fields populate only when an endpoint is *online* (linked).
    A just-added (offline) endpoint shows blank columns.

Byte-exact ground truth is the real-hardware capture in
``tests/fixtures/chazy_control_pro_banners.py`` — NOT the API-doc examples
(the live firmware diverges from the docs). The render functions below
reproduce those captures byte for byte.

Seeded by default with one encoder (001, a TAV-CHAZY4K-TX) and one decoder
(001, a TAV-CHAZY4K-RX), both online — the state the captures were taken in.
Inject the ``endpoints_offline`` error mode to reproduce the just-added
(Net Off, blank-column) state.

Scope note: encoders and decoders are fully simulated (the captured surface),
as are the four child types the controller lists (groups, events, video walls,
Dante presets), whose GET ... STATUS banners follow
tests/fixtures/chazy_control_pro_child_banners.py. Media sources, schedules
and configuration presets are kept too, but have no GET ... STATUS, like the
real controller, which answers [ERROR]Unknown parameter for them. A setting no
report shows is acknowledged and not kept.

License: MIT.
"""

from __future__ import annotations

import re
import string
from typing import NamedTuple

from openavc.simulator.tcp_simulator import TCPSimulator

# End-of-response marker re-printed after the connect banner and every reply.
PROMPT = b"CONTROLLER> "

# Telnet IAC option negotiation sent at connect, as captured by a device audit
# (tests/fixtures/chazy_control_pro/connect_greeting.response.bin).
_IAC = 0xFF
_IAC_GREETING = bytes([
    _IAC, 0xFB, 0x03,   # IAC WILL SGA (suppress go-ahead)
    _IAC, 0xFB, 0x01,   # IAC WILL ECHO
    _IAC, 0xFE, 0x01,   # IAC DONT ECHO
    _IAC, 0xFD, 0x00,   # IAC DO BINARY
])

# Connect banner (post-IAC). Matches RAW_GREETING in the fixtures.
_GREETING_BODY = (
    "\r\n"
    "================================================================\r\n"
    "Welcome To TAV-CHAZY-CLTPRO Terminal Control System\r\n"
    "FW Version: 1.10.11\r\n"
    'Type "HELP" For More Information\r\n'
    "================================================================\r\n"
)

_SENTINEL = "=" * 64

# Dante-preset routing sub-block header (>>Dev @4, Type @38, Chn @44,
# SubDev @49, SubChn @81 — measured from the captured banner).
_DP_DEV_HEADER = (
    "    >>Dev                             "
    "Type  Chn  SubDev                          SubChn"
)

# The fixed top of GET STATUS, and its column headers, verbatim.
_STATUS_HEAD = [
    _SENTINEL,
    "              TAV-CHAZY-CLTPRO Status Info",
    "              FW Version: 1.10.11",
    "",
    "Power\tIR\tBaud",
]
_STATUS_ENC_HEADER = "ENC     Type                EDID    IP               NET/Sig"
_STATUS_DEC_HEADER = (
    "DEC     Type                From    IP               NET/HDMI  Res  Mode"
)
_LINE_ERR_CMD = "[ERROR]Command not found."
_LINE_ERR_PARAM = '[ERROR]Unknown parameter. Type "HELP" for more reference.'

# How a reply the controller restarts after begins: no prompt follows it.
_RESTART_REPLIES = ("[SUCCESS]System will ", "[SUCCESS]Set domain name to ")

_LINE_APPLY_LATER = (
    '\n\t Use "SET NETWORK REBOOT" command or repower device to apply new config!!!'
)
# The replies to commands that change nothing kept here.
_FIXED_REPLIES = {
    "SET REBOOT": "[SUCCESS]System will restart, please wait...",
    "SEARCH RESET": "[SUCCESS]Reset search info.",
    "SET DANTE EVENT CLEAR": "[SUCCESS]Clear events done.",
    "SET ENC PRESET APPLY": "[SUCCESS]Set encoder preset IP done.",
    "SET DEC PRESET APPLY": "[SUCCESS]Set decoder preset IP done.",
}
# What else is acknowledged without being kept.
_ACKNOWLEDGED = ("SET DANTE", "SET ENC", "SET DEC", "DANTE DEV", "ADD DEV", "SET MEDIA", "EXITGUEST")
_REPORT_LINE = re.compile(r"GET (GPIO|ENC|DEC) \S+( SS)? STATUS")
_CHANGE_VERBS = ("SET", "CREATE", "DELETE", "ADD", "APPLY", "SAVE")
_SETTING_NOUNS = ("GROUP", "EVENT", "SCHEDULE", "MEDIA", "ENC", "DEC", "GPIO", "WALL")

# The commands that are one fixed line, and the method that answers each.
_WHOLE_LINES = {
    "GET STATUS": "_render_status",
    "GET DATE": "_render_date",
    "GET NTP SERVER": "_render_ntp",
    "SEARCH": "_search",
    "GET SEARCH STATUS": "_render_search",
    "ADD AUTO ALL": "_add_auto_all",
}
_LAN_PARTS = {
    "STATIC IP": ("ip", "IP"),
    "STATIC GATEWAY": ("gateway", "gateway"),
    "STATIC MASK": ("subnet_mask", "subnet mask"),
}
_BAUD_RATES = ("115200", "57600", "38400", "19200", "9600")


class _Kind(NamedTuple):
    """One kind of numbered item the controller keeps."""

    noun: str          # as its replies write it
    top: int           # the highest number
    created: str       # its reply to a new one, and to a deleted one
    deleted: str
    default_name: str


# By the words that name it in a command.
_KINDS = {
    "GROUP": _Kind("Group", 256, "Create group handle {n}.", "Delete group {n}.", "Group {n}"),
    "EVENT": _Kind("Event", 256, "Create event handle {n}.", "Delete event {n}.", "Event {n}"),
    "SCHEDULE": _Kind("Schedule", 256, "Create schedule handle {n}.", "Delete schedule {n}.", "Schedule {n}"),
    "MEDIA": _Kind("Media", 762, "Add media handle {n}.", "Delete media {n}.", "Media {n}"),
    "DANTE PRESET": _Kind(
        "Dante preset", 256, "Create dante preset handle {n}.", "Delete dante preset {n}.", "Preset {n}"),
    "CONFIG PRESET": _Kind(
        "Configuration preset", 10, "Create configuration preset {n} done.",
        "Delete configuration preset {n} done.", "Preset {n}"),
}
_ITEM_LINE = re.compile(
    r"(CREATE|ADD|SAVE|DELETE|SET|APPLY) (GROUP|EVENT|SCHEDULE|MEDIA|DANTE PRESET|CONFIG PRESET)"
    r"( HANDLE)? (\d+)(?: (.*))?$",
    re.IGNORECASE,
)

_EVENT_TYPES = ("IR", "RS-232", "CEC", "TCP", "UDP", "HTTP GET", "HTTP POST", "HTTPS GET", "HTTPS POST")
# The ones sent to a port on the network, whose address needs PORT and DEV.
_NETWORK_EVENTS = _EVENT_TYPES[3:]
_EVENT_PORT = re.compile(r"PORT (\d+) DEV (CLAN|VLAN)", re.IGNORECASE)
_EVENT_LANS = {"CLAN": "Control LAN", "VLAN": "Video LAN"}

# The replies to the settings no report shows, by what follows the item's
# number. {n} is that number.
_UNREPORTED = {
    "SCHEDULE": (
        (r"COLOR (\d+)", "Set schedule {n} color to {color}."),
        (r"(TIME|WEEK) TYPE 0*(\d+).*", "Set schedule {n} {0} type to {1}."),
        (r"(DATE|TIME) S (\S+) E (\S+)", "Set schedule {n} {0} from {1} to {2}."),
        (r"(?:START|STOP)", "Start schedule {n}."),  # STOP answers Start too
    ),
    "MEDIA": (
        (r"TYPE 0*(\d+)", "Set media {n} type to {media}."),
        (r"ADDR (\S+) FILE (.*)", "Set media {n} address to {0} and file to {1}."),
        (r"USER (\S+) PWD (\S+) VER (\S+)",
         "Set media {n} user to {0} and password to {1} and version to {2}."),
        (r"TRANSPARENCY (ON|OFF).*", "Set media {n} transparency {0}."),
    ),
}
_COLORS = ("white", "gray", "black", "red", "maroon", "yellow", "olive", "lime",
           "green", "aqua", "teal", "blue", "navy", "fuchsia", "purple")
_MEDIA_TYPES = ("", "SAMBA", "NFS", "FTP")


# The endpoint settings kept here, by how the rest of the line starts, and the
# method that takes each. The first that fits wins.
_ENDPOINT_SETTINGS = {
    "DELETE": "_delete_endpoint",
    "ID ": "_renumber_endpoint",
    "NETWORK REBOOT": "_reboot_endpoint",
    "IO ": "_set_io",
    "SENDGUEST ": "_send_guest",
    "EDID ": "_set_edid",
}
_DECODER_SETTINGS = _ENDPOINT_SETTINGS | {
    "SWITCH ": "_switch_decoder",
    "OUTPUT RESOLUTION ": "_set_resolution",
    "OUTPUT COLORSPACE ": "_set_color_space",
    "MODE ": "_set_mode",
    "HOTKEY ": "_set_hotkey",
}
# The settings that are only taken and, where a report shows them, kept: the
# line, the reply, and what it changes. {who} is "encoder 001", {n} its number,
# {0} the first word matched. An IP reply calls a decoder an encoder too.
_REBOOTS = "the {kind} will reboot if setting changed."
_APPLY = '\n\t Use "SET {short} xx NETWORK REBOOT" command to apply new config!!!'
_PLAIN_SETTINGS = (
    (r"NAME (.+)", "Set {who} name:{0}.", lambda d, name: d.update(name=name)),
    (r"MULTICAST (ON|OFF)", "Set {who} multicast {0}.", lambda d, on: d.update(multicast=on == "ON")),
    (r"LED ON", "Flash power LED on {who}.", None),
    (r"LED ON 90", "Flash power LED on {who} and keep 90 seconds.", None),
    (r"LED OFF", "Disable flash power LED on {who}.", None),
    (r"DANTE BRIDGE (ON|OFF)", "Set {who} dante bridge {0}.", None),
    (r"DANTE VLAN (ON|OFF)", "Set {who} dante VLAN {0}.", None),
    (r"AUDIO STREAM NONE", "Set {who} audio stream none.", None),
    (r"AUDIO STREAM (DANTE|AES67)", "Set {who} audio stream {0!u}.", None),
    (r"IR VOL (5|12)V", "Set {who} IR voltage {0}V.", lambda d, volts: d["io1"].update(irvol=volts)),
    (r"IO VOL (5|12)V", "Set {who} io voltage {0}V.",
     lambda d, volts: (d["io1"].update(iovol=volts), d["io2"].update(iovol=volts))),
    (r"RELAY ([12]) (OPEN|CLOSE)", "Set {who} Relay {0} {1}.",
     lambda d, relay, way: d[f"io{relay}"].update(relay=way.capitalize())),
    (r"SAC (ARC|CEC)", "Set {who} select {0!u}, " + _REBOOTS, lambda d, sac: d.update(sac=sac)),
    (r"SAC (OFF)", "Set {who} disable CEC and ARC, " + _REBOOTS, lambda d, sac: d.update(sac=sac)),
    (r"(CEC|IR) SEND .+", "Send {0!u} data to {who} done.", None),
    (r"GUEST (ON|OFF) BR (\d+) BIT (\S+)", "Set serial guest mode config done.",
     lambda d, on, baud, bits: d.update(
         guest_sgen=on.capitalize(), guest_baud=baud, guest_framing=bits.lower())),
    (r"IPMODE (DHCP|STATIC)", "Set encoder {n} ip mode to {0}." + _APPLY,
     lambda d, mode: d.update(ip_mode={"DHCP": "DHCP"}.get(mode, "Static"))),
    (r"STATIC GATEWAY ([\d.]+)", "Set encoder {n} gateway to {0!i}." + _APPLY,
     lambda d, ip: d.update(gateway=_wide_ip(ip))),
    (r"STATIC MASK ([\d.]+)", "Set encoder {n} subnet mask to {0!i}." + _APPLY,
     lambda d, ip: d.update(subnet_mask=_wide_ip(ip))),
    (r"LANMODE ([12])", "Set {who} LAN mode to {0}.", lambda d, mode: d.update(lan2_num=mode)),
)
_ENCODER_PLAIN_SETTINGS = _PLAIN_SETTINGS + (
    (r"SWITCH 0+ ARC", "Set {who} ARC unselect input.", lambda d: d.update(arc_source=0)),
    (r"SWITCH (\d+) ARC", "Set {who} ARC select decoder {0!n}.", lambda d, n: d.update(arc_source=int(n))),
    (r"AUDIO INPUT HDMI", "Set {who} audio select hdmi.", lambda d: d.update(audio_input="HDMI")),
    (r"AUDIO INPUT ANA", "Set {who} audio select analog.", lambda d: d.update(audio_input="ANA")),
)
_DECODER_PLAIN_SETTINGS = _PLAIN_SETTINGS + (
    (r"OUTPUT (ON|OFF)", "Set {who} output {0}.", lambda d, on: d.update(video_output=on == "ON")),
    (r"OUTPUT MUTE (ON|OFF)", "Set {who} output mute {0}.", lambda d, on: d.update(video_mute=on == "ON")),
    (r"OUTPUT FREEZE (ON|OFF)", "Set {who} output freeze {0}.", None),
    (r"OUTPUT OSD ON", "Show OSD on {who}.", None),
    (r"OUTPUT OSD OFF", "Hide OSD on {who}.", None),
    (r"OUTPUT ROTATE ([0-3])", "Set {who} rotate {0!r} degree.", lambda d, turn: d.update(rotate=turn)),
    (r"OUTPUT FLIP (HOR|VER|OFF)", "Set {who} flip done.",
     lambda d, way: d.update(rotate={"HOR": "4", "VER": "5"}.get(way, "0"))),
    (r"ULL (ON|OFF)", "Set {who} ultra low latency mode {0}.", None),
    (r"DANTE AUDIO SOURCE (DANTE|NATIVE)", "Set {who} dante audio source {0}.", None),
    (r"ARP ARC", "Set {who} audio return path to ARC.", None),
    (r"ARP SPDIF", "Set {who} audio return path to S/PDIF.", None),
    (r"USB DATA (ON|OFF)", "Set {who} usb data {0}.", None),
)
# What is always refused here: what this model of encoder or decoder does not
# have, and what needs a display that is on.
_REFUSED_SETTINGS = (
    (r"(NET|LAN2) .+", "{Who} does not support this command."),
    (r"(USBMODE|SOURCE|FAN) .+", "The operation is not supported by {who}."),
    (r"RELAY \d+ (OPEN|CLOSE)", "IO number error."),
    (r"EARC DOWNGRADE (ON|OFF)", "TV do not support ARC."),
    (r"DANTE VLAN TAG (\d+)", "{Who} does not support this command.\n[SUCCESS]Set {who} dante VLAN tag to {0}."),
)
_EDIDS = [f"{size},{audio} SDR{depth}" for size, depth in (
    ("1080P", ""), ("1080I", ""), ("3D", ""), ("4K2K30_444", ""),
    ("4K2K60_420", " (10/12-bit)"), ("4K2K60_444", " (10/12-bit)"),
) for audio in ("Stereo Audio 2.0", "Dolby/DTS 5.1", "HD Audio 7.1")] + [
    f"4K2K60_444,{audio} HDR (10/12-bit)" for audio in ("Stereo Audio 2.0", "Dolby/DTS 5.1", "HD Audio 7.1")
] + [f"DVI {size}@60Hz, Audio None" for size in ("1280x1024", "1920x1080", "1920x1200")] + [
    f"{size}@60Hz,Stereo Audio 2.0 SDR" for size in ("2560x1440", "2560x1080", "3440x1440", "3840x1600")]
_RESOLUTIONS = ("Bypass", "1080p@50Hz", "1080p@60Hz", "720p@50Hz", "720p@60Hz", "2160p@24Hz",
                "2160p@30Hz", "2160p@50Hz", "2160p@60Hz", "1280x1024@60Hz", "1360x768@60Hz",
                "1440x900@60Hz", "1680x1050@60Hz", "1920x1200@60Hz", "2560x1440@60Hz",
                "2560x1080@60Hz", "3440x1440@60Hz", "3840x1600@60Hz")
_HOTKEY = re.compile(r"HOTKEY (\d+) (?:(DEL)|KEY (\d+) (\S+) ACTION (PULL|PUSH) SRC (\d+))")
_HOTKEY_CODES = {ord(c) for c in " ',-./0123456789;=[\\]`abcdefghijklmnopqrstuvwxyz"}
# What a decoder's reply says of a route, by signal: from a source, and from
# source 0. The rest of the signals go by their own names.
_ROUTE_WORDS = {
    "ALL": ("from encoder {source:03d}", "VARSUC unselect encoder"),
    "MEDIA": ("from media {source}", "media unselect encoder"),
} | {
    name: (f"{said} from encoder {{source:03d}}", f"unlocking {said} signals")
    for name, said in (("VIDEO", "video"), ("AUDIO", "audio"), ("IR", "IR"),
                       ("RS232", "RS232"), ("USB", "USB"), ("CEC", "CEC"))
}
_ENDPOINT_LINE = re.compile(r"SET (?:ENC|DEC) \d+ \S")
_ROUTE = re.compile(r"SWITCH (\d+)(?: (\S+))?")
# The ones the controller takes with the endpoint off the Video LAN.
_TAKEN_OFFLINE = ("DELETE", "NETWORK REBOOT", "OUTPUT ON", "OUTPUT OFF")
_COLOR_SPACES = {"00": "RGB", "01": "YUV444", "02": "YUV422", "03": "YUV420"}


class _Reply(string.Formatter):
    """A reply's words: as sent in lower case, or by {0!u} upper case, {0!i} as
    an address, {0!n} as an endpoint's number, {0!r} as degrees."""

    _SAID = {
        "u": str.upper, "i": lambda ip: _wide_ip(ip), "n": lambda n: f"{int(n):03d}",
        "r": lambda turn: str(int(turn) * 90),
    }

    def convert_field(self, value: str, conversion: str | None) -> str:
        return self._SAID[conversion](value) if conversion else value


def _wide_ip(ip: str) -> str:
    """An address as the reports write it: 192.168.004.188."""
    return ".".join(part.zfill(3) for part in ip.split("."))


def _plain_ip(ip: str) -> str:
    return ".".join(str(int(part)) if part.isdigit() else part for part in ip.split("."))


def _err_unknow_param(kind: str) -> str:
    """Live wording (FW 1.10.11) for a bad ENC/DEC sub-parameter — the
    firmware's 'unknow' misspelling is preserved."""
    return f'[ERROR]{kind.upper()} unknow param. Type "HELP" for more reference.'


# What each reset asks about before it is confirmed.
_RESETS = {
    "SET RESET": "system",
    "SET RESET NETWORK": "network config",
    "SET RESET ALL": "system and network",
}
_LINE_RESET_CANCELLED = "[SUCCESS]RESET process ignored."


def _line(*parts: tuple[int, str], width: int | None = None) -> str:
    """Build a fixed-column line by placing (start_index, text) pairs into a
    space buffer. Without ``width`` the line ends at the last placed char (no
    trailing pad); with ``width`` it is padded/truncated to that exact length
    (used where the firmware emits trailing spaces).
    """
    end = max((i + len(t) for i, t in parts), default=0)
    size = end if width is None else width
    buf = [" "] * size
    for i, t in parts:
        for k, ch in enumerate(t):
            if 0 <= i + k < size:
                buf[i + k] = ch
    return "".join(buf)


# The signals a decoder can take from a source of their own.
_SIGNALS = ("video", "audio", "ir", "rs232", "usb", "cec")


def _io_default() -> dict:
    return {"iovol": 12, "iodir": "Out", "iodat": 0, "irvol": 12,
            "relay": "Open", "phy": "Copper"}


def _io2_default() -> dict:
    return {"iovol": 12, "iodir": "Out", "iodat": 0, "relay": "Open"}


def _wrapped(cells: list[str], per_line: int, indent: int) -> list[str]:
    """Cells joined by spaces, a new indented line after every ``per_line``."""
    return [" " * indent + " ".join(cells[i:i + per_line])
            for i in range(0, len(cells), per_line)]


def _enc_mac(eid: int) -> str:
    return "18:66:96:11:0A:27" if eid == 1 else f"18:66:96:11:0A:{eid % 256:02X}"


def _dec_mac(did: int) -> str:
    return "18:66:96:11:08:C0" if did == 1 else f"18:66:96:11:08:{did % 256:02X}"


class ChazyControlProSimulator(TCPSimulator):

    SIMULATOR_INFO = {
        "driver_id": "chazy_control_pro",
        "name": "TurtleAV Chazy Control Pro Simulator",
        "category": "switcher",
        "transport": "tcp",
        "default_port": 23,
        # Drivers send CRLF-terminated command lines; respond with CRLF too.
        "delimiter": "\r\n",
        "initial_state": {
            "firmware": "1.10.11",
            "power": True,
            "ir": True,
            "rs232_baud": "57600",
            "encoder_count": 1,
            "decoder_count": 1,
            "lan1_dhcp": False,
            "lan1_ip": "169.254.8.100",
            "lan1_gateway": "169.254.8.1",
            "lan1_subnet_mask": "255.255.0.0",
            "lan1_mac": "18:66:96:11:11:E0",
            "lan2_dhcp": True,
            "lan2_ip": "192.168.4.188",
            "lan2_gateway": "192.168.4.1",
            "lan2_subnet_mask": "255.255.252.0",
            "lan2_mac": "18:66:96:11:11:E1",
            "telnet_port": "23",
            "ssh": False,
            "https": False,
            "hostname": "controller.local",
            "dns_mode": "Auto",
            "dns_preferred": "192.168.4.1",
            "dns_alternate": "160.40.198.190",
            "date": "2026-05-20 12:17:01",
            "ntp_server": "time.nist.gov",
            "gpio1_dir": "In", "gpio1_level": 1,
            "gpio2_dir": "In", "gpio2_level": 1,
            "gpio3_dir": "In", "gpio3_level": 1,
            "gpio4_dir": "In", "gpio4_level": 1,
        },
        "delays": {"command_response": 0.02},
        "error_modes": {
            "endpoints_offline": {
                "description": "All encoders/decoders report Net Off (unlinked)",
                "behavior": "endpoints_offline",
            },
            "no_response": {
                "description": "Controller stops responding to commands",
                "behavior": "no_response",
            },
        },
        "controls": [
            {"type": "indicator", "key": "firmware", "label": "Firmware"},
            {"type": "indicator", "key": "encoder_count", "label": "Encoders"},
            {"type": "indicator", "key": "decoder_count", "label": "Decoders"},
            {"type": "indicator", "key": "hostname", "label": "Hostname"},
        ],
    }

    def __init__(self, device_id: str, config: dict | None = None):
        super().__init__(device_id, config)
        self._encoders: dict[int, dict] = {1: self._make_encoder(1)}
        self._decoders: dict[int, dict] = {1: self._make_decoder(1)}
        # The numbered items, by the words that name their kind. Empty by
        # default (a fresh controller, the state the captures were taken
        # against); CREATE / ADD / SAVE fills them.
        self._items: dict[str, dict[int, dict]] = {words: {} for words in _KINDS}
        self._lan2_static = {"ip": "192.168.6.100", "gateway": "192.168.6.1",
                             "subnet_mask": "255.255.255.0"}
        self._walls: dict[int, dict] = {}
        # Physical TX/RX present on the Video LAN. assigned == 0 means the unit
        # is unassigned and will show up in SEARCH; otherwise it maps to the
        # enc/dec id it was added as.
        self._phys: list[dict] = [
            {"kind": "enc", "mac": "18:66:96:11:0A:27",
             "search_ip": "169.254.002.177", "assigned": 1},
            {"kind": "dec", "mac": "18:66:96:11:08:C0",
             "search_ip": "169.254.005.166", "assigned": 1},
        ]
        self._awaiting_reset = False
        self._sync_counts()

    # ── Endpoint factories (captured TX / RX profile) ──

    def _make_encoder(self, eid: int, online: bool = True) -> dict:
        return {
            "id": eid, "online": online,
            "model": "TAV-CHAZY4K-TX", "firmware": "1.10.03",
            "edid": "DF000", "signal_present": False,
            "audio_input": "HDMI", "multicast": True,
            "name": f"Encoder {eid:03d}",
            "arc_fix": 0, "arc_source": 0,
            "sac": "ARC", "guest_sgen": "Off", "guest_baud": "9",
            "guest_framing": "8n1",
            "io1": _io_default(), "io2": _io2_default(),
            "ip_mode": "Static", "mac": _enc_mac(eid),
            "ip": f"169.254.010.{eid:03d}",
            "gateway": "169.254.001.001", "subnet_mask": "255.255.000.000",
            "lan2_num": "1", "lan2_im": "DHCP",
        }

    def _make_decoder(self, did: int, online: bool = True) -> dict:
        return {
            "id": did, "online": online,
            "model": "TAV-CHAZY4K-RX", "firmware": "1.10.03",
            "hpd": False, "mode": "MX", "resolution": "02", "rotate": "0",
            "name": f"Decoder {did:03d}",
            "route": 1, "source_video": 1, "source_audio": 1, "source_ir": 1,
            "source_rs232": 1, "source_usb": 1, "source_cec": 1,
            "fix_video": 0, "fix_audio": 0, "fix_ir": 0,
            "fix_rs232": 0, "fix_usb": 0, "fix_cec": 0,
            "multicast": True, "video_output": True, "video_mute": False,
            "sac": "ARC", "osp": 4, "guest_sgen": "Off", "guest_baud": "9",
            "guest_framing": "8n1",
            "io1": _io_default(), "io2": _io2_default(),
            "ip_mode": "Static", "mac": _dec_mac(did),
            "ip": f"169.254.020.{did:03d}",
            "gateway": "169.254.001.001", "subnet_mask": "255.255.000.000",
            "lan2_num": "1", "lan2_im": "DHCP",
        }

    # ── Config-child factories ──

    @staticmethod
    def _make_item(words: str, n: int) -> dict:
        """A new item, with what its report shows of it before it is set."""
        item: dict = {"id": n, "name": _KINDS[words].default_name.format(n=n)}
        if words == "GROUP":
            item["decoders"] = []
        elif words == "EVENT":
            item.update(etype="", address="", port=0, interface="Control LAN",
                        data="", request="", resend_delay=0, resending=0)
        elif words == "DANTE PRESET":
            # (dev, type, chn, subdev, subchn) wire strings.
            item["routes"] = []
        return item

    @staticmethod
    def _make_wall(wid: int, columns: int = 2, rows: int = 2) -> dict:
        """A wall as CREATE or sizing leaves it: unnamed, one preset holding
        every screen."""
        return {
            "id": wid, "name": "", "columns": columns, "rows": rows, "cfgsel": 1,
            "cells": {}, "presets": {1: "Preset 1"},
        }

    def _sync_counts(self) -> None:
        self.set_state("encoder_count", len(self._encoders))
        self.set_state("decoder_count", len(self._decoders))

    def _online(self, dev: dict) -> bool:
        return dev.get("online", True) and not self.has_error_behavior(
            "endpoints_offline"
        )

    # ── Connection ──

    async def on_client_connected(self, client_id: str) -> bytes | None:
        return _IAC_GREETING + _GREETING_BODY.encode("latin-1") + PROMPT

    # ── Command dispatch ──

    def handle_command(self, data: bytes) -> bytes | None:
        text = data.decode("latin-1", errors="replace").strip()
        body = self._respond(text)
        if body is None:
            return None
        reply = self._frame(data, body)
        return reply.removesuffix(PROMPT) if body.startswith(_RESTART_REPLIES) else reply

    def _frame(self, echo: bytes, body: str) -> bytes:
        """Echo the command line, emit the response, re-print the prompt."""
        body_crlf = body.replace("\n", "\r\n")
        return echo + b"\r\n" + body_crlf.encode("latin-1") + b"\r\n" + PROMPT

    def _respond(self, text: str) -> str | None:
        """The reply's body; None where the unit gives none."""
        up = text.upper()
        if self._awaiting_reset:
            # Whatever comes after the question is the answer to it.
            self._awaiting_reset = False
            return "[SUCCESS]System will reset, please wait..." if up == "YES" else _LINE_RESET_CANCELLED
        if up in _RESETS:
            self._awaiting_reset = True
            return (
                f"Sure to RESET {_RESETS[up]} to default settings? "
                f'Type "Yes" after next prompt to confirm...'
            )
        if up in _FIXED_REPLIES:
            return _FIXED_REPLIES[up]
        if up in _WHOLE_LINES:
            return getattr(self, _WHOLE_LINES[up])()
        if _ITEM_LINE.match(text):
            return self._change_item(text)
        return self._first_answer(text.split(), up.split())

    def _first_answer(self, toks: list[str], upt: list[str]) -> str:
        """The first reply given by the parts of the controller that could take
        the line, else its refusal."""
        for answer in (
            self._render_one, self._render_config_get, self._set_endpoint,
            self._mutate_wall, self._set_controller, self._add_scanned,
            self._ping_media,
        ):
            reply = answer(toks, upt)
            if reply is not None:
                return reply
        return self._unmodelled(upt)

    def _render_one(self, toks: list[str], upt: list[str]) -> str | None:
        """GET GPIO / ENC / DEC <n> STATUS."""
        found = _REPORT_LINE.fullmatch(" ".join(upt))
        if found is None:
            return None
        if found[1] == "GPIO":
            return self._render_gpio()
        render = {
            "ENC": self._render_enc_detail, "DEC": self._render_dec_detail,
            "ENC SS": self._render_enc_ss,
        }.get(f"{found[1]}{found[2] or ''}")
        return render(toks[2]) if render else None

    def _render_date(self) -> str:
        return f"[SUCCESS]{self.get_state('date')} (Australia/Sydney)."

    def _render_ntp(self) -> str:
        return f"[SUCCESS]{self.get_state('ntp_server')}."

    def _search(self) -> str:
        return (
            "[SUCCESS]More device in network will take more time to finish search, "
            "please wait...done.\n" + self._render_search()
        )

    @staticmethod
    def _unmodelled(upt: list[str]) -> str:
        """A line nothing here keeps: acknowledged when the controller has such
        a command (the endpoint preset addresses, the Dante devices, the guest
        session), refused in its words when it does not."""
        if " ".join(upt[:2]) in _ACKNOWLEDGED:
            return "[SUCCESS]OK."
        if upt[0] not in _CHANGE_VERBS:
            return _LINE_ERR_PARAM if upt[0] == "GET" else _LINE_ERR_CMD
        noun = upt[1] if len(upt) > 1 else ""
        return _err_unknow_param(noun) if noun in _SETTING_NOUNS else _LINE_ERR_PARAM

    # ── GET STATUS ──

    def _render_status(self) -> str:
        lines = [*_STATUS_HEAD, f"On \tOn \t{self.get_state('rs232_baud'):<6}", ""]
        lines.append(_STATUS_ENC_HEADER)
        enc_ids = sorted(self._encoders)
        if enc_ids:
            lines += [self._status_enc_row(self._encoders[i]) for i in enc_ids]
        else:
            lines.append("NONE")
        lines.append("")
        lines.append(_STATUS_DEC_HEADER)
        dec_ids = sorted(self._decoders)
        if dec_ids:
            lines += [self._status_dec_row(self._decoders[i]) for i in dec_ids]
        else:
            lines.append("NONE")
        lines += self._status_tail()
        # A just-added endpoint links up by the next report.
        for dev in (*self._encoders.values(), *self._decoders.values()):
            dev["online"] = True
        return "\n".join(lines)

    def _status_tail(self) -> list[str]:
        """The controller's own network settings."""
        get = self.get_state
        lan2 = self._lan2_static
        ssh = get("ssh_port", "22").zfill(4) if get("ssh") else "Off"
        https = "On" if get("https") else "Off"
        return [
            "",
            "LAN     DHCP    IP              Gateway         SubnetMask",
            self._status_lan_row("01_POE", "lan1"),
            self._status_lan_row("02_CTRL", "lan2"),
            f"        (static:{_wide_ip(lan2['ip'])} {_wide_ip(lan2['gateway'])} "
            f"{_wide_ip(lan2['subnet_mask'])})",
            "",
            "Telnet  SSH     HTTPS   LAN01 MAC           LAN02 MAC",
            f"{get('telnet_port').zfill(4):<8}{ssh:<8}{https:<8}{get('lan1_mac'):<20}{get('lan2_mac')}",
            "",
            "DNS     Mode    LAN     Preferred           Alternate",
            f"        {get('dns_mode'):<8}02_CTRL {get('dns_preferred'):<20}{get('dns_alternate')}",
            "",
            "Domain Name",
            get("hostname"),
            _SENTINEL,
        ]

    def _status_lan_row(self, label: str, lan: str) -> str:
        dhcp = "On" if self.get_state(f"{lan}_dhcp") else "Off"
        ip, gateway, mask = (
            _wide_ip(self.get_state(f"{lan}_{part}")) for part in ("ip", "gateway", "subnet_mask")
        )
        return f"{label:<8}{dhcp:<8}{ip} {gateway} {mask}"

    def _status_enc_row(self, e: dict) -> str:
        online = self._online(e)
        eid = f"{e['id']:03d}"
        model = e["model"] if online else ""
        net = "On" if online else "Off"
        sig = "On" if e["signal_present"] else "Off"
        return f"{eid:<8}{model:<20}{e['edid']:<8}{e['ip']:<17}{net:<3}/{sig}"

    def _status_dec_row(self, d: dict) -> str:
        online = self._online(d)
        did = f"{d['id']:03d}"
        model = d["model"] if online else ""
        frm = f"{d['route']:03d}"  # the main route, whatever is locked
        net = "On" if online else "Off"
        hpd = "On" if d["hpd"] else "Off"
        nethdmi = f"{net:<3}/{hpd}"
        return (
            f"{did:<8}{model:<20}{frm:<8}{d['ip']:<17}"
            f"{nethdmi:<10}{d['resolution']:<5}{d['mode']}{self._wall_of(d)}"
        )

    def _wall_of(self, d: dict) -> str:
        """009 after the mode of a decoder that is showing its part of wall 9."""
        on = (w["id"] for w in self._walls.values() if d["id"] in w["cells"].values())
        return f"{next(on, 0):03d}" if d["mode"] == "VW" else ""

    # ── GET GPIO 0 STATUS ──

    def _render_gpio(self) -> str:
        lines = [
            _SENTINEL,
            "              TAV-CHAZY-CLTPRO GPIO Info",
            "              FW Version: 1.10.11",
            "",
            "GPIO   DIR    Set   Get",
        ]
        for n in range(1, 5):
            direction = self.get_state(f"gpio{n}_dir", "In")
            level = self.get_state(f"gpio{n}_level", 1)
            # With nothing wired to it, an output reads 1 whatever it drives.
            set_col, get_col = ("-", level) if direction == "In" else (level, 1)
            lines.append(_line((0, f"{n:02d}"), (7, direction),
                               (14, str(set_col)), (20, str(get_col))))
        lines.append(_SENTINEL)
        return "\n".join(lines)

    # ── GET ENC/DEC [n] STATUS ──

    def _render_enc_detail(self, raw_id: str) -> str:
        if not raw_id.isdigit():
            return _LINE_ERR_CMD
        n = int(raw_id)
        e = self._encoders.get(n)
        if e is None:
            return f"[ERROR]Encoder {n:03d} does not exist."
        online = self._online(e)
        lines = [
            _SENTINEL,
            "              TAV-CHAZY-CLTPRO Encoder Info",
            "              FW Version: 1.10.11",
            "",
            "ID      Type                Net    Sig   Ver      "
            "EDID   Aud   MCast   Name",
            self._enc_header_row(e, online),
        ]
        lines += self._enc_body(e, online)
        lines.append(_SENTINEL)
        return "\n".join(lines)

    def _render_enc_ss(self, raw_id: str) -> str:
        """GET ENC [n] SS STATUS — secondary-stream (MJPEG preview) URLs.

        Mirrors the live banner: Gen-2 TX exposes an MJPEG-over-HTTP mainstream
        derived from its IP and no substream (NA).
        """
        if not raw_id.isdigit():
            return _LINE_ERR_CMD
        n = int(raw_id)
        e = self._encoders.get(n)
        if e is None:
            return f"[ERROR]Encoder {n:03d} does not exist."
        online = self._online(e)
        ip = ".".join(str(int(p)) for p in e["ip"].split("."))
        msurl = f"http://{ip}:8080/?action=stream" if online else "NA"
        return "\n".join([
            _SENTINEL,
            "              TAV-CHAZY-CLTPRO Secondary Stream Info",
            "",
            "ID    WorkMode    Version",
            f"{n:03d}   NA",
            "    >>MainStream URL",
            f"      {msurl}",
            "    >>SubStream URL",
            "      NA",
            "",
            _SENTINEL,
        ])

    def _enc_header_row(self, e: dict, online: bool) -> str:
        eid = f"{e['id']:03d}"
        model = e["model"] if online else ""
        net = "On" if online else "Off"
        sig = "On" if e["signal_present"] else "Off"
        ver = e["firmware"] if online else ""
        mcast = "On" if e["multicast"] else "Off"
        name = e["name"] if online else ""
        return (
            f"{eid:<8}{model:<20}{net:<7}{sig:<6}{ver:<9}"
            f"{e['edid']:<7}{e['audio_input']:<6}{mcast:<8}{name}"
        )

    def _enc_body(self, e: dict, online: bool) -> list[str]:
        lines = ["      >>Fix    Arc "]
        lines.append(
            _line((15, f"{e['arc_fix']:03d}"), width=19) if online
            else _line((13, "NA"))
        )
        lines.append("      >>Sel    Arc ")
        lines.append(
            _line((15, f"{e['arc_source']:03d}"), width=19) if online
            else _line((15, "NA"))
        )
        lines.append("      >>SAC    SGEn/Br/Bit")
        lines.append(_line(
            (8, e["sac"]),
            (15, f"{e['guest_sgen']:<4}/{e['guest_baud']} /{e['guest_framing']}"),
        ))
        lines.append("      >>Pin    IOVOL/IODIR/IODAT IRVOL RLY   PHY")
        lines += self._pin_rows(e) if online else [_line((15, "NA"))]
        lines.append("      >>IM     MAC")
        lines.append(_line((8, e["ip_mode"]), (15, e["mac"])))
        lines.append("      >>IP               GW               SM")
        lines.append(_line((8, e["ip"]), (25, e["gateway"]),
                           (42, e["subnet_mask"])))
        if online:
            lines.append("      >>LAN2 Mode  IM")
            lines.append(_line((13, e["lan2_num"]), (19, e["lan2_im"]), width=25))
        return lines

    def _render_dec_detail(self, raw_id: str) -> str:
        if not raw_id.isdigit():
            return _LINE_ERR_CMD
        n = int(raw_id)
        d = self._decoders.get(n)
        if d is None:
            return f"[ERROR]Decoder {n:03d} does not exist."
        online = self._online(d)
        lines = [
            _SENTINEL,
            "              TAV-CHAZY-CLTPRO Decoder Info",
            "              FW Version: 1.10.11",
            "",
            "ID      Type                Net    HPD   Ver      "
            "Mode   Res   Rotate  Name",
            self._dec_header_row(d, online),
        ]
        lines += self._dec_body(d, online)
        lines.append(_SENTINEL)
        return "\n".join(lines)

    def _dec_header_row(self, d: dict, online: bool) -> str:
        did = f"{d['id']:03d}"
        model = d["model"] if online else ""
        net = "On" if online else "Off"
        hpd = "On" if d["hpd"] else "Off"
        ver = d["firmware"] if online else ""
        name = d["name"] if online else ""
        return (
            f"{did:<8}{model:<20}{net:<7}{hpd:<6}{ver:<9}"
            f"{d['mode']:<7}{d['resolution']:<6}{d['rotate']:<8}{name}"
        )

    def _dec_body(self, d: dict, online: bool) -> list[str]:
        mc = "On" if d["multicast"] else "Off"
        vo = "On" if d["video_output"] else "Off"
        vm = "On" if d["video_mute"] else "Off"
        lines = [
            "      >>Fix    Vid      /Aud     /IR      /Ser     "
            "/USB     /CEC     MCast Video Mute",
            _line((15, f"{d['fix_video']:03d}"), (24, f"/{d['fix_audio']:03d}"),
                  (33, f"/{d['fix_ir']:03d}"), (42, f"/{d['fix_rs232']:03d}"),
                  (51, f"/{d['fix_usb']:03d}"), (60, f"/{d['fix_cec']:03d}"),
                  (69, mc), (75, vo), (81, vm)),
            "      >>Sel    Vid      /Aud     /IR      /Ser     /USB     /CEC",
            _line((15, f"{d['source_video']:03d}"),
                  (24, f"/{d['source_audio']:03d}"),
                  (33, f"/{d['source_ir']:03d}"),
                  (42, f"/{d['source_rs232']:03d}"),
                  (51, f"/{d['source_usb']:03d}"),
                  (60, f"/{d['source_cec']:03d}"), width=69),
            "      >>SAC    OSP   SGEn/Br/Bit",
            _line((8, d["sac"]), (15, str(d["osp"])),
                  (21, f"{d['guest_sgen']:<4}/{d['guest_baud']} /{d['guest_framing']}")),
            "      >>Pin    IOVOL/IODIR/IODAT IRVOL RLY   PHY",
        ]
        lines += self._pin_rows(d) if online else [_line((15, "NA"))]
        lines.append("      >>IM     MAC")
        lines.append(_line((8, d["ip_mode"]), (15, d["mac"])))
        lines.append("      >>IP               GW               SM")
        lines.append(_line((8, d["ip"]), (25, d["gateway"]),
                           (42, d["subnet_mask"])))
        if online:
            lines.append("      >>LAN2 Mode  IM")
            lines.append(_line((13, d["lan2_num"]), (19, d["lan2_im"]), width=25))
        return lines

    def _pin_rows(self, dev: dict) -> list[str]:
        io1, io2 = dev["io1"], dev["io2"]
        return [
            _line((8, "(1)"), (15, str(io1["iovol"])), (21, io1["iodir"]),
                  (27, str(io1["iodat"])), (33, str(io1["irvol"])),
                  (39, io1["relay"]), (45, io1["phy"])),
            _line((8, "(2)"), (15, str(io2["iovol"])), (21, io2["iodir"]),
                  (27, str(io2["iodat"])), (39, io2["relay"])),
        ]

    # ── SEARCH / GET SEARCH STATUS ──

    def _render_search(self) -> str:
        lines = [_SENTINEL, "              Search Device Result Info", ""]
        lines.append("==New Encoder")
        lines += self._search_section("enc")
        lines.append("")
        lines.append("==New Decoder")
        lines += self._search_section("dec")
        lines.append(_SENTINEL)
        return "\n".join(lines)

    def _search_section(self, kind: str) -> list[str]:
        new = [p for p in self._phys if p["kind"] == kind and p["assigned"] == 0]
        if not new:
            return ["None"]
        rows = ["Index   IP               MAC                Assign"]
        for idx, p in enumerate(new, start=1):
            rows.append(_line((0, f"{idx:03d}"), (8, p["search_ip"]),
                              (25, p["mac"]), (44, f"ID:{p['assigned']:03d}")))
        return rows

    def _add_auto_all(self) -> str:
        lines = []
        for p in self._phys:
            if p["assigned"] == 0:
                nid = self._next_free(self._encoders if p["kind"] == "enc" else self._decoders)
                lines.append(self._add_found(p, nid, nid))
        return "\n".join(lines) if lines else "[SUCCESS]No new device add to system."

    def _add_scanned(self, toks: list[str], upt: list[str]) -> str | None:
        """ADD DEV i ENC|DEC n: one device the search found, by its place in
        the list. ID 0 takes the next free one."""
        if upt[:2] != ["ADD", "DEV"] or len(upt) != 5:
            return None
        index, kind, nid = int(toks[2]), upt[3].lower(), int(toks[4])
        store, word = self._endpoints(kind)
        found = [p for p in self._phys if p["kind"] == kind and p["assigned"] == 0]
        if not 1 <= index <= len(found):
            return f'[ERROR]No new {word} device, please execute "SEARCH" first.'
        if nid in store:
            return f"[ERROR]{word.capitalize()} {nid:03d} already exists."
        return self._add_found(found[index - 1], index, nid or self._next_free(store))

    def _add_found(self, found: dict, index: int, nid: int) -> str:
        if found["kind"] == "enc":
            word, self._encoders[nid] = "encoder", self._make_encoder(nid, online=False)
        else:
            word, self._decoders[nid] = "decoder", self._make_decoder(nid, online=False)
        found["assigned"] = nid
        self._sync_counts()
        return f"[SUCCESS]Add scan index {index:03d} device to {word} {nid:03d}."

    @staticmethod
    def _next_free(store: dict) -> int:
        n = 1
        while n in store:
            n += 1
        return n

    # ── GET GROUP / EVENT / WALL / DANTE PRESET [n] STATUS ──
    #
    # All four list banners are rendered byte-exact against
    # tests/fixtures/chazy_control_pro_child_banners.py. The all-form (no
    # handle) lists every instance; the per-handle form returns the same
    # single-instance view. FW 1.10.11 mislabels the GROUP and EVENT Info
    # header as "Dante Preset Info" (a firmware bug) — reproduced verbatim.

    def _render_config_get(self, toks: list[str], upt: list[str]) -> str | None:
        if upt[:1] != ["GET"] or upt[-1:] != ["STATUS"]:
            return None
        if upt[1:2] == ["GROUP"]:
            return self._render_group(self._handle_arg(toks, upt, 2))
        if upt[1:2] == ["EVENT"]:
            return self._render_event(self._handle_arg(toks, upt, 2))
        if upt[1:2] == ["WALL"]:
            return self._render_wall(self._handle_arg(toks, upt, 2))
        if upt[1:3] == ["DANTE", "PRESET"]:
            return self._render_dante_preset(self._handle_arg(toks, upt, 3))
        return None

    @staticmethod
    def _handle_arg(toks: list[str], upt: list[str], handle_idx: int) -> int | None:
        """Optional numeric handle between the type word(s) and STATUS.
        None means the all-form (``GET <TYPE> STATUS``).
        """
        if len(upt) == handle_idx + 1:
            return None
        if len(upt) == handle_idx + 2 and toks[handle_idx].isdigit():
            return int(toks[handle_idx])
        return None

    @staticmethod
    def _select(store: dict, handle: int | None) -> list[dict]:
        if handle is None:
            return [store[k] for k in sorted(store)]
        return [store[handle]] if handle in store else []

    @staticmethod
    def _child_banner(label: str, body: list[str], kept: dict, empty: str) -> str:
        """One list report. With none ``kept`` it says so, and only the wall
        report closes after that; asked for a number that is not there, the
        report is blank."""
        lines = [
            _SENTINEL,
            f"              TAV-CHAZY-CLTPRO {label}",
            "              FW Version: 1.10.11",
            "",
        ]
        if kept:
            return "\n".join([*lines, *body, _SENTINEL])
        return "\n".join([*lines, empty, *([_SENTINEL] if label == "Video Wall Info" else [])])

    def _render_group(self, handle: int | None) -> str:
        body: list[str] = []
        for g in self._select(self._items["GROUP"], handle):
            body.append(f"ID {g['id']:03d} Name: {g['name']}")
            body.append("       Decoders: " + "".join(f" {d}" for d in g["decoders"]))
        # FW header bug: groups are labelled "Dante Preset Info".
        return self._child_banner("Dante Preset Info", body, self._items["GROUP"], "No Group")

    def _render_event(self, handle: int | None) -> str:
        body: list[str] = []
        for e in self._select(self._items["EVENT"], handle):
            body.append(f"ID {e['id']:03d} Name: {e['name']}")
            body.append(f"       Type: {e['etype']}")
            body.append(f"       Address: {e['address']}")
            body.append(f"       Port: {e['port']}")
            body.append(f"       Interface: {e['interface']}")
            body.append(f"       Data: {e['data']}")
            body.append(f"       Request: {e['request']}")
            body.append(f"       Resend Delay: {e['resend_delay']}")
            body.append(f"       Resending: {e['resending']}")
        # FW header bug: events are also labelled "Dante Preset Info".
        return self._child_banner("Dante Preset Info", body, self._items["EVENT"], "No Event")

    def _render_wall(self, handle: int | None) -> str:
        # One blank line between walls, as the live unit answers.
        body: list[str] = []
        for w in self._select(self._walls, handle):
            body += [""] * bool(body) + self._wall_block(w)
        return self._child_banner("Video Wall Info", body, self._walls, "No Video Wall")

    def _wall_block(self, w: dict) -> list[str]:
        spots = [(h, v) for v in range(1, w["rows"] + 1) for h in range(1, w["columns"] + 1)]
        ids = [f"{w['cells'][s]:03d}" if s in w["cells"] else "---" for s in spots]
        lines = [
            "VW  Col    Row    CfgSel  Name",
            _line((0, f"{w['id']:02d}"), (4, f"{w['columns']:02d}"),
                  (11, f"{w['rows']:02d}"), (18, f"{w['cfgsel']:02d}"),
                  (26, w["name"] or "NULL")),
            "    OutID",
            *_wrapped(ids, 15, 4),
            "    Cfg    Name",
        ]
        screens = _wrapped([f"H{h:02d}V{v:02d}" for h, v in spots], 5, 26)
        for pid, name in sorted(w["presets"].items()):
            lines += [
                _line((4, f"{pid:02d}"), (11, name or "NULL")),
                "           Class  From    Screen",
                _line((11, "A"), (18, "001"), (26, screens[0].strip())),
                *screens[1:],
            ]
        return lines

    def _render_dante_preset(self, handle: int | None) -> str:
        body: list[str] = []
        for p in self._select(self._items["DANTE PRESET"], handle):
            body.append("ID    Name")
            body.append(_line((0, f"{p['id']:03d}"), (6, p["name"])))
            body.append(_DP_DEV_HEADER)
            for dev, rtype, chn, subdev, subchn in p["routes"]:
                body.append(_line((6, dev), (38, rtype), (44, chn),
                                  (49, subdev), (81, subchn)))
        return self._child_banner("Dante Preset Info", body, self._items["DANTE PRESET"], "No Dante Preset")

    # ── Mutations (SET / CREATE / DELETE / ADD) ──

    def _ping_media(self, toks: list[str], upt: list[str]) -> str | None:
        """SET MEDIA ADDR x PING: every address answers here."""
        if upt[:3] != ["SET", "MEDIA", "ADDR"] or upt[-1] != "PING":
            return None
        return f"[SUCCESS]{toks[3]} is reachable."

    # ── Video walls ──
    #
    # Replies, refusals and layout are the live unit's (FW 1.10.11): CREATE
    # makes a 2x2 wall with one preset, and SET WALL n C c R r starts the wall
    # over at the new size, its name and presets gone.

    def _mutate_wall(self, toks: list[str], upt: list[str]) -> str | None:
        """CREATE / DELETE / SET / APPLY WALL ...; None for anything else."""
        if upt[1:2] != ["WALL"] or len(toks) < 4:
            return None
        if upt[2] == "HANDLE":
            return self._wall_handle(upt[0], int(toks[3]))
        n = int(toks[2])
        if n not in self._walls:
            return "[ERROR]Create video wall failed." if upt[3] == "C" else f"[ERROR]Video wall {n} does not exist."
        if upt[3] == "C" and len(toks) >= 7:
            self._walls[n] = self._make_wall(n, int(toks[4]), int(toks[6]))
            return f"[SUCCESS]Create video wall {n}: NULL."
        return self._set_wall(upt[0], self._walls[n], toks[3:])

    def _wall_handle(self, verb: str, n: int) -> str:
        if verb == "CREATE":
            self._walls[n] = self._make_wall(n)
            return f"[SUCCESS]Create video wall {n}: NULL."
        if self._walls.pop(n, None) is None:
            return f"[ERROR]Video wall {n} does not exist."
        return f"[SUCCESS]Delete videowall {n}."

    def _set_wall(self, verb: str, wall: dict, words: list[str]) -> str:
        what = words[0].upper()
        if what == "PRESET":
            return self._wall_preset(verb, wall, int(words[1]), words[2:])
        if what == "NAME":
            wall["name"] = " ".join(words[1:])
            return f"[SUCCESS]Rename video wall {wall['id']}: {wall['name']}."
        if what == "DEC":
            return self._place_decoder(wall, int(words[1]), (int(words[3]), int(words[5])))
        return "[SUCCESS]Done."  # the bezels: no report shows them

    def _place_decoder(self, wall: dict, did: int, spot: tuple[int, int]) -> str:
        if did not in self._decoders:
            return f"[ERROR]Decoder {did:03d} does not exist."
        cells = {s: d for s, d in wall["cells"].items() if d != did}
        wall["cells"] = cells | {spot: did}
        return f"[SUCCESS]Assign decoder {did:03d} to video wall {wall['id']}."

    @staticmethod
    def _drop_preset(wall: dict, pid: int) -> str:
        """The deleted preset's name. The wall reports preset 0 once the one it
        shows is gone."""
        if wall["cfgsel"] == pid:
            wall["cfgsel"] = 0
        return wall["presets"].pop(pid)

    def _wall_preset(self, verb: str, wall: dict, pid: int, words: list[str]) -> str:
        presets = wall["presets"]
        if verb == "CREATE":
            if pid in presets:
                return "[ERROR]Create preset failed."
            presets[pid] = ""
            return f"[SUCCESS]Create preset {pid}: NULL."
        if pid not in presets:
            return f"[ERROR]Video wall preset {pid} does not exist."
        if verb == "DELETE":
            return f"[SUCCESS]Delete preset: {self._drop_preset(wall, pid) or 'NULL'}."
        if verb == "APPLY":
            wall["cfgsel"] = pid
            return f"[SUCCESS]Apply preset: {presets[pid] or 'NULL'}."
        if words[:1] and words[0].upper() == "NAME":
            presets[pid] = " ".join(words[1:])
            return f"[SUCCESS]Rename preset {pid}: {presets[pid]}."
        return "[SUCCESS]Done."  # which screens a class holds is not modelled

    # ── Numbered items: groups, events, schedules, media, presets ──
    #
    # Replies and refusals are the live unit's (FW 1.10.11), its spelling and
    # its "[SUCCESS}" included.

    def _change_item(self, text: str) -> str | None:
        verb, words, handle, number, rest = _ITEM_LINE.match(text).groups(default="")
        verb, words, n = verb.upper(), words.upper(), int(number)
        kind, items = _KINDS[words], self._items[words]
        if verb in ("SAVE", "CREATE") or f"{verb}{handle}" == "ADD HANDLE":
            return self._create_item(words, n, rest)
        if n not in items:
            return f"[ERROR]{kind.noun} {n} does not exist."
        if (verb, rest) == ("DELETE", "") or rest.upper() == "DELETE":
            del items[n]
            return "[SUCCESS]" + kind.deleted.format(n=n)
        if verb == "APPLY":
            return f"[SUCCESS]Apply {kind.noun.lower()} {n}."
        return self._set_item(words, items[n], verb, rest)

    def _create_item(self, words: str, n: int, rest: str) -> str:
        kind, items = _KINDS[words], self._items[words]
        if not 1 <= n <= kind.top:
            of = kind.noun if words == "CONFIG PRESET" else f"{kind.noun} ID"
            return f"[ERROR]{of} range: 1~{kind.top}."
        if n in items:
            return f"[ERROR]{kind.noun} {n} already exists."
        items[n] = self._make_item(words, n)
        if rest.upper().startswith("NAME "):
            items[n]["name"] = rest[5:]
        return "[SUCCESS]" + kind.created.format(n=n)

    def _set_item(self, words: str, item: dict, verb: str, rest: str) -> str | None:
        n, up = item["id"], rest.upper()
        if up.startswith("NAME "):
            item["name"] = rest[5:]
            return f"[SUCCESS]Set {words.lower()} {n} name:{item['name']}."
        if words == "GROUP":
            return self._set_group(item, verb, up.split())
        if words == "EVENT":
            return self._set_event(item, rest)
        if words == "SCHEDULE" and "ACTION" in up:
            return self._change_schedule_actions(n, verb, up)
        if words == "MEDIA" and up.startswith(("ID ", "RELOAD")):
            return self._renumber_media(n, int(up.split()[1])) if " " in up else ""
        return self._acknowledge(words, n, rest)

    def _change_schedule_actions(self, n: int, verb: str, up: str) -> str:
        """What the action is for has to exist; its source is not checked."""
        if verb == "DELETE":
            return f"[SUCCESS]Delete schedule {n} actions."
        found = re.match(r"ACTION (DEC|GROUP|EVENT|DANTE PRESET) (\d+)", up)
        if found is None:
            return _err_unknow_param("SCHEDULE")
        words, target = found[1], int(found[2])
        if words == "DEC":
            noun, known, number = "Decoder", self._decoders, f"{target:03d}"
        else:
            noun, known, number = _KINDS[words].noun, self._items[words], str(target)
        if target not in known:
            return f"[ERROR]{noun} {number} does not exist."
        return f"[SUCCESS]Add {noun.lower()} {target} to schedule {n} actions."

    def _renumber_media(self, n: int, new: int) -> str:
        items = self._items["MEDIA"]
        if new in items:
            return f"[ERROR]Media {new} already exists."
        items[new] = items.pop(n) | {"id": new}
        return f"[SUCCESS]Set media {n} ID to {new}."

    @staticmethod
    def _acknowledge(words: str, n: int, rest: str) -> str:
        """The reply to a setting no report shows."""
        for pattern, reply in _UNREPORTED.get(words, ()):
            found = re.fullmatch(pattern, rest, re.IGNORECASE)
            if found is None:
                continue
            args = found.groups()
            code = int(args[0]) if args and args[0].isdigit() else 0
            said = [a.lower() if a.isupper() else a for a in args]
            return "[SUCCESS]" + reply.format(
                *said, n=n, color=_COLORS[code % len(_COLORS)],
                media=_MEDIA_TYPES[code % len(_MEDIA_TYPES)],
            )
        return _err_unknow_param(words)

    def _set_group(self, group: dict, verb: str, words: list[str]) -> str | None:
        n, members = group["id"], group["decoders"]
        if words[:1] == ["SWITCH"] and len(words) == 3:
            return self._switch_group(group, int(words[1]), words[2])
        if words[:1] != ["DEC"] or len(words) != 2:
            return _err_unknow_param("GROUP")
        did = int(words[1])
        if did not in (self._decoders if verb == "ADD" else members):
            return f"[ERROR]Decoder {did:03d} does not exist."
        if verb == "DELETE":
            members.remove(did)
            return f"[SUCCESS]Delete decoder {did:03d} from group {n}."
        if did in members:
            return f"[SUCCESS]decoder {did:03d} already exists."
        members.append(did)
        return f"[SUCCESS]Add decoder {did:03d} to group {n}."

    def _switch_group(self, group: dict, source: int, signal: str) -> str | None:
        if signal not in ("ALL", "MEDIA"):
            return _err_unknow_param("GROUP")
        what, sources = (
            ("media", self._items["MEDIA"]) if signal == "MEDIA" else ("source", self._encoders)
        )
        if source and source not in sources:
            return None  # the unit's control software restarts, answering nothing
        if signal == "ALL":
            # A decoder given a new ID stays in the group under its old one.
            for did in filter(self._decoders.__contains__, group["decoders"]):
                self._route_decoder(self._decoders[did], source, "ALL")
        to = f"encoder {source:03d}" if source else "no source"
        return f"[SUCCESS}}Set the {what} of group {group['id']} to {to}."

    def _set_event(self, event: dict, rest: str) -> str:
        what, _, value = rest.partition(" ")
        change = {
            "TYPE": self._set_event_type, "ADDR": self._set_event_address,
            "DATA": self._set_event_data, "PARAMS": self._set_event_params,
            "REQUEST": self._set_event_request, "RESEND": self._set_event_resend,
        }.get(what.upper())
        if change is not None:
            return change(event, value)
        if what.upper() in ("START", "STOP"):
            return f"[SUCCESS]{what.capitalize()} event {event['id']}."
        return _err_unknow_param("EVENT")

    @staticmethod
    def _set_event_data(event: dict, value: str) -> str:
        event["data"] = value[4:] if value.upper().startswith("HEX ") else value
        return f"[SUCCESS]Set event {event['id']} data done."

    @staticmethod
    def _set_event_params(event: dict, value: str) -> str:
        event["data"] = value  # the report shows them in the same place
        return f"[SUCCESS]Set event {event['id']} parameters done."

    @staticmethod
    def _set_event_request(event: dict, value: str) -> str:
        event["request"] = value
        return f"[SUCCESS]Set event {event['id']} request to '{value}'."

    @staticmethod
    def _set_event_resend(event: dict, value: str) -> str:
        seconds = int(value.split()[-1])
        if not 0 <= seconds <= 100:
            return "[ERROR]Event resend delay range: 0~100."
        event["resend_delay"] = seconds
        return f"[SUCCESS]Set event {event['id']} resend delay to {seconds} seconds."

    @staticmethod
    def _set_event_type(event: dict, code: str) -> str:
        if not code.isdigit():
            return _err_unknow_param("EVENT")
        if not 1 <= int(code) <= len(_EVENT_TYPES):
            return f"[ERROR]Event type range: 1~{len(_EVENT_TYPES)}."
        event["etype"] = _EVENT_TYPES[int(code) - 1]
        return f"[SUCCESS]Set event {event['id']} type to {event['etype']}."

    @staticmethod
    def _set_event_address(event: dict, value: str) -> str:
        """A network event's address needs its port and LAN; the other types
        take the address alone, and drop a port sent with it."""
        address, _, tail = value.partition(" ")
        port, lan = 0, "Video LAN"
        said = ""
        if event["etype"] in _NETWORK_EVENTS:
            found = _EVENT_PORT.fullmatch(tail)
            if found is None:
                return _err_unknow_param("EVENT")
            port, lan = int(found[1]), _EVENT_LANS[found[2].upper()]
            said = f" and port to {port}"
        event.update(address=address, port=port, interface=lan)
        return f"[SUCCESS]Set event {event['id']} destination address to {address}{said}."

    # ── The controller's own settings ──

    def _set_controller(self, toks: list[str], upt: list[str]) -> str | None:
        """SET GPIO / RS232BAUDRATE / NETWORK / DATE / NTP; None for anything
        else."""
        if upt[0] != "SET" or len(upt) < 3:
            return None
        change = {
            "GPIO": self._set_gpio, "RS232BAUDRATE": self._set_baud_rate,
            "NETWORK": self._set_network, "DATE": self._set_date, "NTP": self._set_ntp,
        }.get(upt[1])
        return change(toks[2:]) if change else None

    def _set_baud_rate(self, toks: list[str]) -> str:
        if int(toks[0]) >= len(_BAUD_RATES):
            return "[ERROR]Index out of range."
        self.set_state("rs232_baud", _BAUD_RATES[int(toks[0])])
        return f"[SUCCESS]Set RS232 Baud Rate to {self.get_state('rs232_baud')}bps."

    def _set_date(self, toks: list[str]) -> str:
        self.set_state("date", " ".join(toks))
        return f"[SUCCESS]Set date {self.get_state('date')}."

    def _set_ntp(self, toks: list[str]) -> str:
        self.set_state("ntp_server", toks[-1])  # after the word SERVER
        return f"[SUCCESS]Set ntp server to {toks[-1]}."

    def _set_gpio(self, toks: list[str]) -> str:
        port, setting = int(toks[0]), " ".join(toks[1:]).upper()
        if not 1 <= port <= 4:
            return "[ERROR]Param range error."
        if setting in ("DIR IN", "DIR OUT"):
            way = setting.removeprefix("DIR ")
            self.set_state(f"gpio{port}_dir", way.capitalize())
            self.set_state(f"gpio{port}_level", 1)
            return f"[SUCCESS]Set GPIO {port:02d} as {way.lower()}put port."
        if setting not in ("LEVEL LOW", "LEVEL HIGH"):
            return _err_unknow_param("GPIO")
        level = int(setting == "LEVEL HIGH")
        if self.get_state(f"gpio{port}_dir") == "Out":
            self.set_state(f"gpio{port}_level", level)
        return f"[SUCCESS]Set GPIO {port:02d} output level {level}."

    def _set_network(self, toks: list[str]) -> str:
        words = [tok.upper() for tok in toks]
        what = words[0]
        if what in ("LAN1", "LAN2"):
            return self._set_lan(what.lower(), words[1:])
        if what == "REBOOT":
            return "[SUCCESS]Set network reboot and apply new config."
        change = {"HOSTNAME": self._set_hostname, "DNS": self._set_dns}.get(what)
        if change is not None:
            return change(toks[1:])
        return self._set_service(what, words[1:])

    def _set_hostname(self, toks: list[str]) -> str:
        self.set_state("hostname", f"{toks[0]}.local")
        return (
            f"[SUCCESS]Set domain name to {toks[0]}.local.\nit will take about 40 seconds,\n"
            "         and RS-232 will disable during this time, please wait..."
        )

    def _set_dns(self, toks: list[str]) -> str:
        """MODE 0|1 PREFER x BACKUP x DEV x: automatic, or these two servers."""
        manual = toks[1] == "1"
        self.set_state("dns_mode", "Manual" if manual else "Auto")
        if manual:
            self.set_state("dns_preferred", toks[3])
            self.set_state("dns_alternate", toks[5])
        return "[SUCCESS]Set dns server done."

    def _set_service(self, what: str, words: list[str]) -> str:
        """Telnet, SSH and HTTPS: on or off, and the port of the first two."""
        name = what.lower()
        if what not in ("TELNET", "SSH", "HTTPS") or not words:
            return "[ERROR]Need to specify config LAN1 or LAN2 in the command."
        if words[0] == "PORT" and len(words) == 2:
            self.set_state(f"{name}_port", words[1])
            return f"[SUCCESS]Set {name} port to {words[1].zfill(4)}."
        if what != "TELNET":
            self.set_state(name, words[0] == "ON")
        said = "web gui https" if what == "HTTPS" else name
        return f"[SUCCESS]Set {said} {words[0].lower()}."

    def _set_lan(self, lan: str, words: list[str]) -> str:
        """One LAN port's DHCP or static address. The report shows a static
        address at once; the port takes it at the next network reboot."""
        if words[:1] == ["DHCP"]:
            self.set_state(f"{lan}_dhcp", words[-1] == "ON")
            return f"[SUCCESS]Set {lan} DHCP to {words[-1].lower()}.{_LINE_APPLY_LATER}"
        part = _LAN_PARTS.get(" ".join(words[:2]))
        if part is None:
            return _err_unknow_param("NETWORK")
        if self.get_state(f"{lan}_dhcp"):
            return f"[ERROR]{lan} DHCP is on, can't config static IP/Gate/Mask, set DHCP off first."
        key, said = part
        self.set_state(f"{lan}_{key}", _plain_ip(words[2]))
        if lan == "lan2":
            self._lan2_static[key] = _plain_ip(words[2])
        return f"[SUCCESS]Set {lan} {said} address to {_wide_ip(words[2])}.{_LINE_APPLY_LATER}"

    # ── Encoders and decoders ──

    def _endpoints(self, kind: str) -> tuple[dict[int, dict], str]:
        """The encoders or the decoders, and what a reply calls one."""
        return (self._encoders, "encoder") if kind == "enc" else (self._decoders, "decoder")

    def _set_endpoint(self, toks: list[str], upt: list[str]) -> str | None:
        """SET ENC|DEC <n> ...; None for anything else."""
        if _ENDPOINT_LINE.match(" ".join(upt)) is None:
            return None
        kind, n, rest = upt[1].lower(), int(toks[2]), " ".join(upt[3:])
        refusal = self._endpoint_refusal(kind, n, rest)
        if refusal is not None:
            return refusal
        plain = self._plain_setting(kind, n, " ".join(toks[3:]))
        if plain is not None:
            return plain
        settings = _DECODER_SETTINGS if kind == "dec" else _ENDPOINT_SETTINGS
        change = next((name for words, name in settings.items() if rest.startswith(words)), None)
        return getattr(self, change)(kind, n, toks[3:]) if change else self._other_setting(kind, n, rest)

    def _plain_setting(self, kind: str, n: int, line: str) -> str | None:
        """A setting that is only taken, and kept where a report shows it."""
        store, word = self._endpoints(kind)
        for pattern, reply, keep in _DECODER_PLAIN_SETTINGS if kind == "dec" else _ENCODER_PLAIN_SETTINGS:
            found = re.fullmatch(pattern, line, re.IGNORECASE)
            if found is None:
                continue
            named = pattern.startswith("NAME")
            if keep is not None:
                keep(store[n], *(found.groups() if named else [g.upper() for g in found.groups()]))
            said = found.groups() if named else [g.lower() for g in found.groups()]
            return "[SUCCESS]" + _Reply().format(
                reply, *said, who=f"{word} {n:03d}", n=f"{n:03d}", kind=word, short=kind.upper())
        return None

    def _other_setting(self, kind: str, n: int, rest: str) -> str:
        who = f"{self._endpoints(kind)[1]} {n:03d}"
        for pattern, refusal in _REFUSED_SETTINGS:
            found = re.fullmatch(pattern, rest)
            if found is not None:
                return "[ERROR]" + refusal.format(*found.groups(), who=who, Who=who.capitalize())
        if rest.startswith("STATIC IP ") and _wide_ip(rest.split()[2]) in self._addresses():
            return "[ERROR]IP already exists in the system."
        # A new address and the guest session: taken and not kept.
        if re.fullmatch(r"STATIC IP \S+|GUEST|REBOOT|RESET", rest):
            return "[SUCCESS]OK."
        return _err_unknow_param(kind)

    def _addresses(self) -> set[str]:
        return {dev["ip"] for dev in (*self._encoders.values(), *self._decoders.values())}

    def _set_io(self, kind: str, n: int, toks: list[str]) -> str:
        """IO <port> DIR IN|OUT, or OUT 0|1 on a port that is an output."""
        dev, who = self._endpoints(kind)[0][n], f"{self._endpoints(kind)[1]} {n:03d}"
        port, what, value = toks[1], *(t.upper() for t in toks[2:4])
        if port not in ("1", "2"):
            return "[ERROR]IO number error."
        pin = dev[f"io{port}"]
        if what == "DIR" and value in ("IN", "OUT"):
            pin["iodir"] = value.capitalize()
            return f"[SUCCESS]Set {who} IO {port} as {value.lower()}put port."
        if what != "OUT" or value not in ("0", "1"):
            return _err_unknow_param(kind)
        if pin["iodir"] == "In":
            return f"[ERROR]{who.capitalize()} IO {port} used as input port."
        pin["iodat"] = value
        return f"[SUCCESS]Set {who} IO {port} output level {value}."

    def _send_guest(self, kind: str, n: int, _toks: list[str]) -> str:
        store, word = self._endpoints(kind)
        if store[n]["guest_sgen"] == "On":
            return f"[SUCCESS]Set {word} {n:03d} serial guest message success."
        short = kind.upper()
        return (f"[ERROR]Enable {word} {n:03d} serial guest mode first by "
                f'"SET {short} [{kind}] ON GUEST BR [br] BIT [bit]".')

    def _set_edid(self, kind: str, n: int, toks: list[str]) -> str:
        if kind != "enc" or toks[1].upper() not in ("COPY", "DEFAULT"):
            return _err_unknow_param(kind)
        if toks[1].upper() == "COPY":  # no display to copy from
            return f"[ERROR]Decoder {int(toks[2]):03d} not connect.\n"
        code = int(toks[2])
        if code >= len(_EDIDS):
            return '[ERROR]EDID param out of range. Type "HELP" for more reference.'
        self._encoders[n]["edid"] = f"DF{code:03d}"
        return f"[SUCCESS]Set encoder {n:03d} edid with default edid: {_EDIDS[code]}."

    def _endpoint_refusal(self, kind: str, n: int, rest: str) -> str | None:
        """Why the controller will not take a setting for this endpoint: it, or
        the source it is sent, is not there, or it is off the Video LAN."""
        store, word = self._endpoints(kind)
        if n not in store:
            return f"[ERROR]{word.capitalize()} {n:03d} does not exist."
        route = _ROUTE.match(rest)
        missing = self._missing_source(int(route[1]), route[2]) if route else None
        if missing is not None:
            return missing
        if self._online(store[n]) or rest.startswith(_TAKEN_OFFLINE):
            return None
        return f"[ERROR]{word.capitalize()} {n:03d} is offline."

    def _delete_endpoint(self, kind: str, n: int, _toks: list[str]) -> str:
        del self._endpoints(kind)[0][n]
        self._reassign_phys(kind, n, 0)
        self._sync_counts()
        return f"[SUCCESS]Delete {kind} {n:03d}."

    def _renumber_endpoint(self, kind: str, n: int, toks: list[str]) -> str:
        store, new = self._endpoints(kind)[0], int(toks[1])
        if new not in store:
            store[new] = store.pop(n) | {"id": new}
            self._reassign_phys(kind, n, new)
        return f"[SUCCESS]Set {self._endpoints(kind)[1]} {n:03d} ID to {new:03d}."

    def _reboot_endpoint(self, kind: str, n: int, _toks: list[str]) -> str:
        return f"[SUCCESS]Set {self._endpoints(kind)[1]} {n:03d} reboot and apply all the new config."

    def _switch_decoder(self, kind: str, n: int, toks: list[str]) -> str:
        source, signal = int(toks[1]), " ".join(toks[2:]).upper()
        if signal not in _ROUTE_WORDS:
            return _err_unknow_param(kind)
        self._route_decoder(self._decoders[n], source, signal)
        routed, cleared = _ROUTE_WORDS[signal]
        return f"[SUCCESS]Set decoder {n:03d} {(routed if source else cleared).format(source=source)}."

    def _set_resolution(self, _kind: str, n: int, toks: list[str]) -> str:
        code = int(toks[-1])
        if code >= len(_RESOLUTIONS):
            return '[ERROR]DEC param out of range. Type "HELP" for more reference.'
        self._decoders[n]["resolution"] = f"{code:02d}"
        return f"[SUCCESS]Set decoder {n:03d} resolution to {_RESOLUTIONS[code]}."

    def _set_mode(self, kind: str, n: int, toks: list[str]) -> str:
        mode = toks[1].upper()
        if mode not in ("MX", "VW"):
            return _err_unknow_param(kind)
        if mode == "VW" and not any(n in w["cells"].values() for w in self._walls.values()):
            return f"[ERROR]Decoder {n:03d} not assign to video wall."
        self._decoders[n]["mode"] = mode
        return f"[SUCCESS]Set decoder {n:03d} to {'matrix' if mode == 'MX' else 'video wall'} mode."

    def _set_hotkey(self, kind: str, n: int, toks: list[str]) -> str:
        """HOTKEY <number> DEL, or KEY <modifier> <ASCII code> ACTION ... SRC <id>."""
        found = _HOTKEY.fullmatch(" ".join(toks).upper())
        if found is None:
            return _err_unknow_param(kind)
        number = int(found[1])
        if not 1 <= number <= 20:
            return "[ERROR]Hotkey number range 1~20."
        if found[2]:
            return f"[SUCCESS]Delete decoder {n:03d} hotkey {number} done."
        return (
            self._hotkey_source_refusal(n, found[5], int(found[6]))
            or self._hotkey_key_refusal(found[3], found[4])
            or f"[SUCCESS]Set decoder {n:03d} hotkey {number} done."
        )

    def _hotkey_source_refusal(self, n: int, action: str, source: int) -> str | None:
        """PULL names an encoder, PUSH another decoder."""
        if action == "PUSH" and source == n:
            return "[ERROR]Source ID is the same as this decoder ID."
        store, word = self._endpoints("enc" if action == "PULL" else "dec")
        return None if source in store else f"[ERROR]{word.capitalize()} {source:03d} does not exist."

    @staticmethod
    def _hotkey_key_refusal(modifier: str, key: str) -> str | None:
        code = int(key) if key.isdigit() else None
        known = int(modifier) in range(1, 10) and code in _HOTKEY_CODES
        return None if known else "[ERROR]Key value error."

    def _set_color_space(self, _kind: str, n: int, toks: list[str]) -> str:
        code = toks[-1]
        if code not in _COLOR_SPACES:
            return '[ERROR]DEC param out of range. Type "HELP" for more reference.'
        # YUV420 only at a 4K50 or 4K60 output (resolution 07 / 08).
        if code == "03" and self._decoders[n].get("resolution") not in ("07", "08"):
            return "[ERROR]Only 4K50 and 4K60 support YUV420."
        return f"[SUCCESS]Set decoder {n:03d} color space to {_COLOR_SPACES[code]}."

    def _missing_source(self, source: int, signal: str | None) -> str | None:
        """The refusal of a route from a source that is not there, or None."""
        if signal == "MEDIA":
            known, said = self._items["MEDIA"], f"Media {source}"
        else:
            known, said = self._encoders, f"Encoder {source:03d}"
        return None if not source or source in known else f"[ERROR]{said} does not exist."

    @staticmethod
    def _route_decoder(dev: dict, src: int, signal: str) -> None:
        """ALL moves the main route. A signal routed on its own is locked to
        that source, and source 0 lets it follow the main route again."""
        key = "route" if signal == "ALL" else f"fix_{signal.lower()}"
        if key in dev:  # not MEDIA, which no report shows
            dev[key] = src
        for name in _SIGNALS:
            dev[f"source_{name}"] = dev[f"fix_{name}"] or dev["route"]

    def _reassign_phys(self, kind: str, old_id: int, new_id: int) -> None:
        for p in self._phys:
            if p["kind"] == kind and p["assigned"] == old_id:
                p["assigned"] = new_id

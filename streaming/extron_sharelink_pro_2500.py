"""Extron ShareLink Pro 2500 wireless presentation gateway.

Python handles SIS over SSH and reconciles a multi-line roster with live
connection and sharing notifications. Presenter IDs last for one connection.
"""

import asyncio
import json
import re

from openavc.core.connection_fault import ConnectionFaultError
from openavc.drivers.base import BaseDriver

try:
    from openavc.drivers.base import CommandRefusedError
except ImportError:
    CommandRefusedError = RuntimeError

ESC = "\x1b"
ERRORS = {
    "E10": "unknown command",
    "E11": "invalid preset",
    "E13": "invalid value",
    "E14": "unavailable in this configuration",
    "E17": "unsupported signal",
    "E22": "busy, try again",
    "E24": "sign in as an administrator",
    "E35": "account not found",
}
HDCP = ("Disconnected", "Unencrypted", "Encrypted")
MUTE = ("Visible", "Black", "Sync off")
SYNC = ("Active", "Counting down", "Disabled")
MODES = ("Mirror", "Extend")
ACCESS = ("Full control", "Moderated", "Run-time")
FULL_SCREEN = r"(?:SharF)?(?:0|([0-9]{10})\*1)"
MODEL = r"(?:Inf01\*(.+)|((?:Extron )?ShareLink.*))"
FIRMWARE = r"(?:Ver(?:0?1)?\*?)?(\d+\.\d+(?:\.[\w-]+)?)"

# Query, write template, tagged reply. Simple SIS queries for PIPS and
# volume can also return an untagged value, even in verbose mode.
SWITCHES = {
    "hdmi_window": (ESC + "PIPS", ESC + "{}PIPS", r"Pips"),
    "hdmi_passthrough": ("!", "{}!", r"In"),
    "freeze": ("1F", "1*{}F", r"Frz1\*"),
    "audio_mute": ("1Z", "1*{}Z", r"Amt1\*"),
    "auto_hdmi": (ESC + "AUSW", ESC + "{}AUSW", r"Ausw"),
    "hdmi_enabled": (ESC + "HMODE", ESC + "H{}MODE", r"ModeH\s*"),
    "airplay": (ESC + "A1SHAR", ESC + "A1*{}SHAR", r"SharA1\*"),
    "webshare": (ESC + "XSHAR", ESC + "X{}SHAR", r"SharX"),
    "panel_lock": ("X", "{}X", r"Exe"),
}
ACTIONS = {
    "full_screen": ("F{}*1", "sharing"),
    "stop_sharing": ("S{}", "sharing"),
    "disconnect_user": ("D{}", "connected"),
    "swap": ("W{}*{}", "sharing"),
    "approve_connection": ("C{}*1", "pending"),
    "reject_connection": ("C{}*0", "pending"),
    "approve_share": ("R{}*1", "approved"),
    "reject_share": ("R{}*0", "approved"),
    "restore_layout": ("F0", None),
    "stop_all": ("S0", None),
    "disconnect_all": ("D0", None),
}


def _rate(code):
    fixed = (
        "640x480",
        "800x600",
        "1024x768",
        "1280x768",
        "1280x800",
        "1280x1024",
        "1360x768",
        "1366x768",
        "1440x900",
        "1400x1050",
        "1600x900",
        "1680x1050",
        "1600x1200",
        "1920x1200",
    )
    if 10 <= code <= 23:
        return fixed[code - 10] + " @ 60 Hz"
    if 54 <= code <= 58:
        return ("2048x1200", "2048x1536", "2560x1080", "2560x1440", "2560x1600")[
            code - 54
        ] + " @ 60 Hz"
    hz = ("23.98", "24", "25", "29.97", "30", "50", "59.94", "60")
    for base, name, rates in (
        (24, "480p", hz[-2:]),
        (26, "576p", ("50",)),
        (29, "720p", hz[2:]),
        (35, "1080i", hz[-3:]),
        (38, "1080p", hz),
        (46, "2048x1080", hz),
        (59, "3840x2160", hz),
        (69, "4096x2160", hz),
    ):
        if base <= code < base + len(rates):
            return f"{name} @ {rates[code - base]} Hz"
    return f"Rate {code}"


def _valid_connection(uid):
    return bool(re.fullmatch("[0-9]{10}", uid)) and int(uid) != 0


def _position(values):
    names = ("left", "top", "width", "height")
    return {
        key: int(value) / 100 if value else None for key, value in zip(names, values)
    }


def _presenter(line):
    fields = line.split("*")
    if len(fields) != 12:
        raise ValueError("Incomplete presenter row")
    uid, name, stream, content, approved, x, y, w, h, age, port, friendly = fields
    if not _valid_connection(uid) or approved not in ("0", "1"):
        raise ValueError("Invalid connection")
    platform, client, kind = content.split(",")
    props = {
        "label": friendly or name or uid,
        "name": name,
        "platform": platform,
        "client": client,
        "content": kind,
        "approved": approved == "1",
        "sharing": bool(stream),
        "stream_id": stream,
        "age": int(age),
        "video_port": port,
    }
    props.update(_position((x, y, w, h)))
    return uid, props


def _eligible(user, group):
    return {
        "connected": True,
        "sharing": user["sharing"],
        "approved": user["approved"],
        "pending": not user["approved"],
    }[group]


def _choice(value, choices, label):
    if value not in choices:
        raise CommandRefusedError(f"Choose a valid {label}.")
    return choices.index(value)


def _check_reply(requested, reported):
    if requested is not None and requested != reported:
        raise CommandRefusedError(
            "The ShareLink reported a different value. Check the current mode."
        )


def _number(raw, low, high, label):
    if re.fullmatch(r"-?[0-9]{1,4}", str(raw)) and low <= int(raw) <= high:
        return int(raw)
    raise CommandRefusedError(f"Choose a {label} from {low} to {high}.")


class ExtronShareLinkPro2500(BaseDriver):
    DRIVER_INFO = {
        "id": "extron_sharelink_pro_2500",
        "name": "Extron ShareLink Pro 2500",
        "manufacturer": "Extron",
        "category": "streaming",
        "version": "1.0.0",
        "min_platform_version": "0.36.0",
        "author": "OpenAVC",
        "source_url": "https://media.extron.com/public/download/files/userman/slp_2500_68-3824-01_B.pdf",
        "description": "Manage wireless presenters, switch to wired HDMI and control two displays. Monitor signal, content protection and audio.",
        "ports": [22023],
        "protocols": ["extron_sis"],
        "tags": ["wireless-presentation", "screen-sharing", "hdmi", "sis"],
        "verified": False,
        "simulated": True,
        "compatible_models": [
            {
                "manufacturer": "Extron",
                "models": ["ShareLink Pro 2500"],
                "confidence": "untested",
                "notes": "SIS over SSH. Tested in simulation only.",
            }
        ],
        "transport": "ssh",
        "default_config": {
            "host": "",
            "port": 22023,
            "username": "admin",
            "poll_interval": 15,
            "ssh_auth_method": "password",
        },
        "config_schema": {
            "host": {"type": "string", "label": "ShareLink address", "default": ""},
            "port": {
                "type": "integer",
                "label": "SIS over SSH port",
                "default": 22023,
                "min": 1,
                "max": 65535,
            },
            "username": {"type": "string", "label": "SSH username", "default": "admin"},
            "password": {
                "type": "string",
                "label": "SSH password",
                "secret": True,
                "description": "Enter the current administrator password. New units use the case-sensitive serial number until the password changes.",
            },
            "poll_interval": {
                "type": "integer",
                "label": "Status refresh (seconds)",
                "default": 15,
                "min": 0,
                "description": "Set to zero to keep notifications and manual refresh only. OpenAVC still checks the connection.",
            },
        },
        "help": {
            "overview": "Show HDMI alongside wireless presentations or take over the displays with HDMI. Choose a presenter by name to go full screen, stop sharing or manage access.",
            "setup": "Enter the ShareLink address and administrator login. The default SIS over SSH port is 22023. Connect the primary display to HDMI 1 before using HDMI 2. Open the web interface to commission wireless sharing.",
            "connection": "Read status to check the model, HDMI signal and both displays. Presenter IDs change on reconnection. Use the current list for moderation. The receiver signals a change for share requests without identifying the requester. Confirm the name with the presenter before granting access.",
        },
        "discovery": {
            "port_open": [22023],
            "oui": ["00:05:a6"],
            "hostname": ["(?i)^sharelink-?pro(?:-?2500)?(?:-|$)"],
            "manufacturer_alias": ["extron"],
        },
        "web_ui": True,
        "state_variables": {
            "model": {"type": "string", "label": "Reported model"},
            "part_number": {"type": "string", "label": "Part number"},
            "firmware": {"type": "string", "label": "Firmware version"},
            "hostname": {"type": "string", "label": "Unit name"},
            "hdmi_rate": {"type": "string", "label": "Detected HDMI input rate"},
            "full_screen_id": {"type": "string", "label": "Full-screen connection ID"},
            "full_screen_name": {"type": "string", "label": "Full-screen presenter"},
            "read_error": {"type": "string", "label": "Last status read problem"},
            "presenter_changes": {
                "type": "integer",
                "label": "Presenter change notices",
                "min": 0,
                "help": "Increases when someone starts or stops sharing or requests access. Use changes to alert a moderator. The notice does not identify the person.",
            },
            "connected_count": {
                "type": "integer",
                "label": "Connected users",
                "min": 0,
                "max": 64,
                "cloud_priority": "high",
            },
            "sharing_count": {
                "type": "integer",
                "label": "Users sharing",
                "min": 0,
                "max": 64,
                "cloud_priority": "high",
            },
            "pending_count": {
                "type": "integer",
                "label": "Pending connections",
                "min": 0,
                "max": 64,
                "cloud_priority": "high",
            },
            "temperature": {
                "type": "number",
                "label": "Internal temperature",
                "unit": "°C",
                "cloud_priority": "low",
            },
            "hdmi_signal": {
                "type": "boolean",
                "label": "HDMI signal present",
                "cloud_priority": "high",
            },
            "hdmi_format": {
                "type": "enum",
                "label": "HDMI input format",
                "values": ["No signal", "DVI", "HDMI"],
            },
            "hdmi_hdcp": {
                "type": "enum",
                "label": "HDMI input protection",
                "values": ["Disconnected", "Unencrypted", "Encrypted"],
            },
            "full_screen": {
                "type": "boolean",
                "label": "Full screen active",
                "cloud_priority": "high",
            },
            "active_access": {
                "type": "enum",
                "label": "Access in effect",
                "values": ["Full control", "Moderated"],
            },
            "layout_number": {
                "type": "integer",
                "label": "Current layout number",
                "min": 1,
                "max": 25,
            },
            "connected_options": {
                "type": "string",
                "label": "Connected users for selection",
                "cloud_priority": "low",
            },
            "approved_options": {
                "type": "string",
                "label": "Approved users for selection",
                "cloud_priority": "low",
            },
            "pending_options": {
                "type": "string",
                "label": "Pending connections for selection",
                "cloud_priority": "low",
            },
            "sharing_options": {
                "type": "string",
                "label": "Active presenters for selection",
                "cloud_priority": "low",
            },
            "hdmi_window": {"type": "boolean", "label": "HDMI window", "control": True},
            "hdmi_passthrough": {
                "type": "boolean",
                "label": "HDMI pass-through",
                "control": True,
            },
            "freeze": {"type": "boolean", "label": "Output freeze", "control": True},
            "audio_mute": {"type": "boolean", "label": "Audio mute", "control": True},
            "volume": {
                "type": "integer",
                "label": "Analog volume",
                "control": True,
                "min": -100,
                "max": 0,
                "step": 1,
                "unit": "dB",
            },
            "display_mode": {
                "type": "enum",
                "label": "Display mode",
                "control": True,
                "values": ["Mirror", "Extend"],
            },
            "layout_group": {
                "type": "integer",
                "label": "Layout group",
                "control": True,
                "min": 1,
                "max": 11,
            },
            "access_mode": {
                "type": "enum",
                "label": "Access mode",
                "control": True,
                "values": ["Full control", "Moderated", "Run-time"],
            },
            "auto_hdmi": {
                "type": "boolean",
                "label": "Automatic HDMI selection",
                "control": True,
            },
            "hdmi_enabled": {"type": "boolean", "label": "HDMI input", "control": True},
            "airplay": {
                "type": "boolean",
                "label": "Apple screen mirroring",
                "control": True,
            },
            "webshare": {"type": "boolean", "label": "WebShare", "control": True},
            "panel_lock": {
                "type": "boolean",
                "label": "Front panel lock",
                "control": True,
            },
        },
        "child_entity_types": {
            "output": {
                "label": "HDMI output",
                "label_plural": "HDMI outputs",
                "id_format": {"type": "integer", "min": 1, "max": 2},
                "state_variables": {
                    "video_mute": {
                        "type": "enum",
                        "label": "Video mute",
                        "values": ["Visible", "Black", "Sync off"],
                        "control": True,
                    },
                    "hdcp": {
                        "type": "enum",
                        "label": "Content protection",
                        "values": ["Disconnected", "Unencrypted", "Encrypted"],
                    },
                    "sync": {
                        "type": "enum",
                        "label": "Output sync timer",
                        "values": ["Active", "Counting down", "Disabled"],
                    },
                    "rate": {"type": "string", "label": "Output rate"},
                },
                "summary_fields": ["video_mute", "hdcp", "rate"],
            },
            "user": {
                "label": "Presenter",
                "label_plural": "Presenters",
                "id_format": {"type": "string", "max_length": 10},
                "state_variables": {
                    "name": {"type": "string", "label": "User name"},
                    "platform": {"type": "string", "label": "Platform"},
                    "client": {"type": "string", "label": "Sharing method"},
                    "content": {"type": "string", "label": "Content type"},
                    "stream_id": {"type": "string", "label": "Stream ID"},
                    "video_port": {"type": "string", "label": "Video port ID"},
                    "approved": {"type": "boolean", "label": "Connection approved"},
                    "sharing": {"type": "boolean", "label": "Sharing"},
                    "age": {
                        "type": "integer",
                        "label": "Time connected",
                        "unit": "s",
                        "min": 0,
                    },
                    "left": {"type": "number", "label": "Window left", "unit": "%"},
                    "top": {"type": "number", "label": "Window top", "unit": "%"},
                    "width": {"type": "number", "label": "Window width", "unit": "%"},
                    "height": {"type": "number", "label": "Window height", "unit": "%"},
                },
                "summary_fields": ["sharing", "approved", "client"],
            },
        },
        "device_settings": {
            "access_mode": {
                "type": "enum",
                "label": "Access mode",
                "values": [
                    {"value": "Full control", "label": "Full control"},
                    {"value": "Moderated", "label": "Moderated"},
                    {"value": "Run-time", "label": "Run-time"},
                ],
                "help": "Choose who controls presentations. Run-time allows the access mode to change during a session.",
                "state_key": "access_mode",
                "default": "Run-time",
                "setup": False,
            },
            "auto_hdmi": {
                "type": "boolean",
                "label": "Automatic HDMI selection",
                "help": "Default to the wired input when a signal appears.",
                "state_key": "auto_hdmi",
                "default": True,
                "setup": False,
            },
            "hdmi_enabled": {
                "type": "boolean",
                "label": "HDMI input",
                "help": "Allow presentations from a wired HDMI source.",
                "state_key": "hdmi_enabled",
                "default": True,
                "setup": False,
            },
            "airplay": {
                "type": "boolean",
                "label": "Apple screen mirroring",
                "help": "Allow Apple devices to present using AirPlay.",
                "state_key": "airplay",
                "default": True,
                "setup": False,
            },
            "webshare": {
                "type": "boolean",
                "label": "WebShare",
                "help": "Allow browser-based sharing.",
                "state_key": "webshare",
                "default": True,
                "setup": False,
            },
            "panel_lock": {
                "type": "boolean",
                "label": "Front panel lock",
                "help": "Prevent local changes from the receiver front panel.",
                "state_key": "panel_lock",
                "default": False,
                "setup": False,
            },
        },
        "commands": {
            "read_status": {
                "label": "Read status",
                "help": "Refresh both displays, input signal, audio, settings and presenters.",
                "query_for": "hdmi_signal",
            },
            "refresh_users": {
                "label": "Refresh presenters",
                "help": "Read the connected users, active streams and full-screen selection.",
                "query_for": "connected_count",
            },
            "set_hdmi_window": {
                "label": "Set HDMI window",
                "help": "Include or remove the wired input in the presentation layout.",
                "params": {
                    "enabled": {
                        "type": "boolean",
                        "label": "HDMI window",
                        "required": True,
                    }
                },
                "sets": {"hdmi_window": "{enabled}"},
            },
            "set_hdmi_passthrough": {
                "label": "Set HDMI pass-through",
                "help": "Show the wired source directly. Turn off to return to the presentation layout.",
                "params": {
                    "enabled": {
                        "type": "boolean",
                        "label": "HDMI pass-through",
                        "required": True,
                    }
                },
                "sets": {"hdmi_passthrough": "{enabled}"},
            },
            "set_freeze": {
                "label": "Set output freeze",
                "help": "Hold the current picture or resume live video.",
                "params": {
                    "enabled": {
                        "type": "boolean",
                        "label": "Output freeze",
                        "required": True,
                    }
                },
                "sets": {"freeze": "{enabled}"},
            },
            "set_audio_mute": {
                "label": "Set audio mute",
                "help": "Mute or restore HDMI and analog audio together.",
                "params": {
                    "enabled": {
                        "type": "boolean",
                        "label": "Audio mute",
                        "required": True,
                    }
                },
                "sets": {"audio_mute": "{enabled}"},
            },
            "set_volume": {
                "label": "Set analog volume",
                "help": "Adjust the analog output in decibels.",
                "params": {
                    "level": {
                        "type": "integer",
                        "label": "Analog volume",
                        "required": True,
                        "min": -100,
                        "max": 0,
                    }
                },
                "sets": {"volume": "{level}"},
            },
            "volume_up": {
                "label": "Volume up",
                "help": "Raise analog audio by one step.",
            },
            "volume_down": {
                "label": "Volume down",
                "help": "Lower analog audio by one step.",
            },
            "set_display_mode": {
                "label": "Set display mode",
                "help": "Mirror the primary display or extend the presentation across the two displays.",
                "params": {
                    "mode": {
                        "type": "enum",
                        "label": "Display mode",
                        "required": True,
                        "values": ["Mirror", "Extend"],
                    }
                },
                "sets": {"display_mode": "{mode}"},
            },
            "set_layout_group": {
                "label": "Set layout group",
                "help": "Choose a layout group for the current display mode. The defaults are 1 for Mirror and 6 for Extend.",
                "params": {
                    "group": {
                        "type": "integer",
                        "label": "Layout group",
                        "required": True,
                        "min": 1,
                        "max": 11,
                    }
                },
                "sets": {"layout_group": "{group}"},
            },
            "set_video_mute": {
                "label": "Set video mute",
                "help": "Select a display and show the picture, blank it to black or turn off sync.",
                "params": {
                    "output": {
                        "type": "child_id",
                        "label": "HDMI output",
                        "child_type": "output",
                        "required": True,
                    },
                    "mode": {
                        "type": "enum",
                        "label": "Video mute",
                        "values": ["Visible", "Black", "Sync off"],
                        "required": True,
                    },
                },
                "sets": {"video_mute": "{mode}"},
            },
            "read_output": {
                "label": "Read display status",
                "help": "Check mute, output rate, sync timer and content protection on this display.",
                "params": {
                    "output": {
                        "type": "child_id",
                        "label": "HDMI output",
                        "child_type": "output",
                        "required": True,
                    }
                },
                "query_for": "video_mute",
            },
            "set_access_mode": {
                "label": "Set access mode",
                "help": "Choose who controls presentations. Run-time allows the access mode to change during a session.",
                "params": {
                    "mode": {
                        "type": "enum",
                        "label": "Access mode",
                        "required": True,
                        "values": ["Full control", "Moderated", "Run-time"],
                    }
                },
                "sets": {"access_mode": "{mode}"},
            },
            "full_screen": {
                "label": "Show full screen",
                "help": "Enlarge one active presentation.",
                "params": {
                    "user": {
                        "type": "string",
                        "label": "Presenter",
                        "required": True,
                        "options_state": "sharing_options",
                        "help": "Choose a current connection by name. Each new connection gets its own ID.",
                    }
                },
                "sets": {"full_screen_id": "{user}"},
            },
            "stop_sharing": {
                "label": "Stop sharing",
                "help": "Remove this presentation and leave the user connected.",
                "params": {
                    "user": {
                        "type": "string",
                        "label": "Presenter",
                        "required": True,
                        "options_state": "sharing_options",
                        "help": "Choose a current connection by name. Each new connection gets its own ID.",
                    }
                },
            },
            "disconnect_user": {
                "label": "Disconnect user",
                "help": "End one connection and remove its content.",
                "params": {
                    "user": {
                        "type": "string",
                        "label": "Presenter",
                        "required": True,
                        "options_state": "connected_options",
                        "help": "Choose a current connection by name. Each new connection gets its own ID.",
                    }
                },
            },
            "approve_connection": {
                "label": "Approve connection",
                "help": "In Moderated mode, admit a waiting user.",
                "params": {
                    "user": {
                        "type": "string",
                        "label": "Presenter",
                        "required": True,
                        "options_state": "pending_options",
                        "help": "Choose a current connection by name. Each new connection gets its own ID.",
                    }
                },
            },
            "reject_connection": {
                "label": "Reject connection",
                "help": "In Moderated mode, decline a waiting user.",
                "params": {
                    "user": {
                        "type": "string",
                        "label": "Presenter",
                        "required": True,
                        "options_state": "pending_options",
                        "help": "Choose a current connection by name. Each new connection gets its own ID.",
                    }
                },
            },
            "approve_share": {
                "label": "Approve sharing",
                "help": "In Moderated mode, grant this user's request to present.",
                "params": {
                    "user": {
                        "type": "string",
                        "label": "Presenter",
                        "required": True,
                        "options_state": "approved_options",
                        "help": "Choose a current connection by name. Each new connection gets its own ID.",
                    }
                },
            },
            "reject_share": {
                "label": "Reject sharing",
                "help": "In Moderated mode, decline this user's request to present.",
                "params": {
                    "user": {
                        "type": "string",
                        "label": "Presenter",
                        "required": True,
                        "options_state": "approved_options",
                        "help": "Choose a current connection by name. Each new connection gets its own ID.",
                    }
                },
            },
            "swap": {
                "label": "Swap presentations",
                "help": "Exchange the positions of two active presentations.",
                "params": {
                    "user": {
                        "type": "string",
                        "label": "First presenter",
                        "required": True,
                        "options_state": "sharing_options",
                        "help": "Choose a current connection by name. Each new connection gets its own ID.",
                    },
                    "other": {
                        "type": "string",
                        "label": "Second presenter",
                        "required": True,
                        "options_state": "sharing_options",
                        "help": "Choose a current connection by name. Each new connection gets its own ID.",
                    },
                },
            },
            "restore_layout": {
                "label": "Restore layout",
                "help": "Return from full screen to the shared layout.",
                "sets": {"full_screen": False},
            },
            "stop_all": {
                "label": "Stop all sharing",
                "help": "Clear presentations while keeping everyone connected.",
                "confirm": "Stop all presentations and leave users connected?",
            },
            "disconnect_all": {
                "label": "Disconnect everyone",
                "help": "End all user connections and clear their content.",
                "confirm": "End every connection and remove all presentations?",
            },
        },
        "actions": [
            {"id": "read_status"},
            {"id": "refresh_users"},
            {"id": "volume_up"},
            {"id": "volume_down"},
            {"id": "restore_layout"},
            {"id": "stop_all"},
            {"id": "disconnect_all"},
        ],
        "quick_actions": [
            "read_status",
            "refresh_users",
            "set_hdmi_passthrough",
            "set_audio_mute",
        ],
    }

    HEALTH_INTERVAL_S = 45
    HEALTH_TIMEOUT_S = 7
    HEALTH_MAX_FAILURES = 2
    HEALTH_FAULT_MESSAGE = "The ShareLink stopped answering SIS queries."

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._wire = asyncio.Lock()
        self._sync = asyncio.Lock()
        self._rx = b""
        self._pending = None
        self._users = {}
        self._dirty = set()
        self._worker = None
        self._ready = False
        self._issues = {}
        self._changes = 0

    def _resolve_delimiter(self):
        # Keep blank lines. A second CRLF terminates the list of connections.
        return None

    async def _pre_connect(self):
        if (self.config.get("transport") or "ssh") == "ssh":
            if not self.config.get("password"):
                raise ConnectionFaultError(
                    "Enter the ShareLink administrator password.", code="auth_failed"
                )
            self.config.setdefault("username", "admin")
            self.config["ssh_auth_method"] = "password"

    async def _post_connect(self):
        self._rx = b""
        self._issues.clear()
        await self._ask(ESC + "0ECHO", r"Echo0")
        await self._ask(ESC + "3CV", r"Vrb0?3")
        answer = await self._ask("1I", MODEL)
        model = (answer[1] or answer[2]).strip()
        if not re.fullmatch(r"(?:Extron )?ShareLink[ -]*Pro[ -]*2500", model, re.I):
            raise ConnectionFaultError(
                "This address did not report a ShareLink Pro 2500. Check the model and address.",
                code="invalid_config",
            )
        self.set_states({"model": model, "presenter_changes": self._changes})
        for output in (1, 2):
            self.register_child("output", output)
            if not self.get_child_state("output", output).get("label"):
                self.set_child_state("output", output, "label", f"HDMI {output}")
        self._ready = True

    async def _initial_sync(self):
        await self.poll()

    async def _close_session(self):
        self._ready = False
        if self._pending and not self._pending[1].done():
            self._pending[1].set_exception(ConnectionError("ShareLink disconnected."))
        if self._worker:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None
        self._dirty.clear()
        self._rx = b""
        self._publish({}, None, known=False)

    async def _liveness_probe(self):
        try:
            await self._single("firmware", "*Q", FIRMWARE)
        except CommandRefusedError:
            # A refusal is still a reply on the live SSH connection.
            return

    async def _ask(self, cmd, pattern, *, roster=False):
        async with self._wire:
            if self.transport is None:
                raise ConnectionError("ShareLink is offline.")
            future = asyncio.get_running_loop().create_future()
            self._pending = re.compile(pattern, re.I), future, ([] if roster else None)
            try:
                await self.transport.send((cmd + "\r").encode("ascii"))
                return await asyncio.wait_for(future, 3)
            finally:
                self._pending = None
                future.cancel()

    async def on_data_received(self, data):
        self._rx += data
        while b"\n" in self._rx:
            raw, _, self._rx = self._rx.partition(b"\n")
            line = raw.strip(b"\r").decode("utf-8", "replace")
            if not self._answer(line):
                self._notice(line)
        if len(self._rx) > 16384:
            self._rx = b""

    def _answer(self, line):
        if not self._pending:
            return False
        pattern, future, rows = self._pending
        if future.done():
            return False
        if re.fullmatch(r"E\d\d", line):
            reason = ERRORS.get(line, "device error")
            future.set_exception(
                CommandRefusedError(
                    f"ShareLink refused the command ({line}, {reason})."
                )
            )
            return True
        if rows is not None:
            return self._roster_line(line, rows, future)
        if match := pattern.fullmatch(line):
            future.set_result(match)
            return True
        return False

    @staticmethod
    def _roster_line(line, rows, future):
        if not line:
            future.set_result(rows)
        elif line.startswith("SharL") or re.match(r"[0-9]+\*", line):
            if len(rows) >= 64:
                future.set_exception(
                    CommandRefusedError("Too many ShareLink connections in the reply.")
                )
            else:
                rows.append(line.removeprefix("SharL"))
        else:
            return False
        return True

    def _notice(self, line):
        if not self._ready:
            return
        if re.fullmatch(r"UserChg|SharK\d+|Shar[SDWCRF][0-9*]+", line, re.I):
            if line.lower() == "userchg":
                self._changes += 1
                self.set_state("presenter_changes", self._changes)
            self._schedule("users")
        elif re.fullmatch(
            r"Reconfig|Hplg[01]O|Hdcp[01]\*[012]|In00\s+[01]|Vtyp1\*[012]", line, re.I
        ):
            self._schedule("video")
        elif match := re.fullmatch(r"Vmt([01])\*([012])", line, re.I):
            self.set_child_state(
                "output", int(match[1]) + 1, "video_mute", MUTE[int(match[2])]
            )
        elif match := re.fullmatch(r"Vol(-?\d{1,3})", line, re.I):
            self.set_state("volume", int(match[1]))
        else:
            self._switch_notice(line)

    def _switch_notice(self, line):
        for key, (_, _, tag) in SWITCHES.items():
            if match := re.fullmatch(tag + "([01])", line, re.I):
                self.set_state(key, match[1] == "1")
                break

    def _schedule(self, group):
        self._dirty.add(group)
        if not self._worker or self._worker.done():
            spawn = getattr(self, "spawn_task", asyncio.create_task)
            self._worker = spawn(self._refresh_notices())

    async def _refresh_notices(self):
        while self._dirty and self._ready:
            await asyncio.sleep(0.1)
            async with self._sync:
                groups, self._dirty = self._dirty, set()
                try:
                    if "users" in groups:
                        await self._optional("Presenters", self._read_users)
                    if "video" in groups:
                        await self._video()
                except (ConnectionError, OSError, asyncio.TimeoutError):
                    self.set_state(
                        "read_error", "ShareLink did not answer a status update."
                    )
                    return

    async def _optional(self, key, read, *args):
        try:
            await read(*args)
            self._issues.pop(key, None)
        except CommandRefusedError as error:
            self._issues[key] = f"{key} — {error}"
        self.set_state("read_error", " ".join(self._issues.values()))

    async def _single(self, key, query, pattern, decode=str):
        answer = await self._ask(query, pattern)
        self.set_state(key, decode(answer[1]))

    async def _switch(self, key, value=None):
        query, write, tag = SWITCHES[key]
        if value is None:
            pattern = r"(?:Pips)?" if key == "hdmi_window" else tag
            return await self._single(
                key, query, pattern + "([01])", lambda v: v == "1"
            )
        if not isinstance(value, bool):
            raise CommandRefusedError("Choose on or off.")
        await self._ask(write.format(int(value)), tag + str(int(value)))
        self.set_state(key, value)

    async def _access(self, value=None):
        code = "" if value is None else str(1 + _choice(value, ACCESS, "access mode"))
        m = await self._ask(ESC + f"M{code}SHAR", r"SharM\s*([123])\*([12])")
        self.set_states(
            {
                "access_mode": ACCESS[int(m[1]) - 1],
                "active_access": ACCESS[int(m[2]) - 1],
            }
        )

        _check_reply(value, ACCESS[int(m[1]) - 1])

    async def _display(self, value=None):
        code = "" if value is None else str(1 + _choice(value, MODES, "display mode"))
        m = await self._ask(ESC + f"D{code}OMOD", r"OmodD([12])")
        self.set_state("display_mode", MODES[int(m[1]) - 1])
        await self._layout()
        _check_reply(value, MODES[int(m[1]) - 1])

    async def _layout(self, group=None):
        prefix = "E" if self.get_state("display_mode") == "Extend" else ""
        code = "" if group is None else str(_number(group, 1, 11, "layout group"))
        m = await self._ask(ESC + f"{prefix}{code}OMOD", rf"Omod{prefix}(\d+)\*(\d+)")
        self.set_states({"layout_group": int(m[1]), "layout_number": int(m[2])})
        if code:
            _check_reply(int(code), int(m[1]))

    async def _volume(self, value=""):
        await self._single("volume", f"{value}V", r"(?:Vol)?(-?\d{1,3})", int)
        if isinstance(value, int):
            _check_reply(value, self.get_state("volume"))

    async def _video(self):
        await self._optional(
            "HDMI signal",
            self._single,
            "hdmi_signal",
            ESC + "0LS",
            r"In00\s+([01])",
            lambda v: v == "1",
        )
        await self._optional(
            "HDMI input rate", self._single, "hdmi_rate", ESC + "1LS", r"In01\s+(.+)"
        )
        await self._optional(
            "HDMI format",
            self._single,
            "hdmi_format",
            "1*\\",
            r"Vtyp1\*([012])",
            lambda v: ("No signal", "DVI", "HDMI")[int(v)],
        )
        await self._optional(
            "HDMI protection",
            self._single,
            "hdmi_hdcp",
            ESC + "I1HDCP",
            r"HdcpI1\*([012])",
            lambda v: HDCP[int(v)],
        )
        for output in (1, 2):
            await self._optional(f"HDMI {output}", self._output, output)

    async def _mute(self, output, value=None):
        # SIS numbers the primary output 0 and secondary 1.
        index = output - 1
        code = "" if value is None else f"*{_choice(value, MUTE, 'video mute mode')}"
        m = await self._ask(f"{index}{code}B", rf"Vmt{index}\*([012])")
        self.set_child_state("output", output, "video_mute", MUTE[int(m[1])])
        _check_reply(value, MUTE[int(m[1])])

    async def _output(self, output):
        index = output - 1
        await self._mute(output)
        hdcp = await self._ask(ESC + f"O{index}HDCP", rf"HdcpO{index}\*([012])")
        sync = await self._ask(ESC + f"S{index}SSAV", rf"SsavS{index}\*([012])")
        rate = await self._ask(ESC + f"{index}RATE", rf"Rate{index}\*(\d+)")
        self.set_child_state_batch(
            "output",
            output,
            {
                "hdcp": HDCP[int(hdcp[1])],
                "sync": SYNC[int(sync[1])],
                "rate": _rate(int(rate[1])),
            },
        )

    async def poll(self):
        async with self._sync:
            await self._optional("Firmware", self._single, "firmware", "*Q", FIRMWARE)
            await self._optional(
                "Part number", self._single, "part_number", "N", r"Pno\s*(\S+)"
            )
            await self._optional(
                "Unit name", self._single, "hostname", ESC + "CN", r"Ipn\s+(.+)"
            )
            await self._optional(
                "Temperature",
                self._single,
                "temperature",
                ESC + "20STAT",
                r"20Stat(-?\d+(?:\.\d+)?)",
                float,
            )
            await self._optional("Access", self._access)
            await self._optional("Presenters", self._read_users)
            for key in SWITCHES:
                await self._optional(
                    self.DRIVER_INFO["state_variables"][key]["label"], self._switch, key
                )
            await self._optional("Volume", self._volume)
            await self._optional("Displays", self._display)
            await self._video()

    async def _snapshot(self, count):
        if not count:
            return {}
        rows = await self._ask(ESC + "L0SHAR", "", roster=True)
        users = dict(_presenter(row) for row in rows if row)
        if len(users) != count or len(users) != len(rows):
            raise ValueError("The ShareLink roster changed during the read")
        return users

    async def _read_users(self):
        # A join or departure can race the two queries. Never expose a
        # partially received list, or use the old IDs after a failed refresh.
        for attempt in range(2):
            try:
                count = await self._ask(ESC + "KSHAR", r"SharK(\d{1,2})")
                users = await self._snapshot(int(count[1]))
                full = await self._ask(ESC + "FSHAR", FULL_SCREEN)
                self._publish(users, full[1] or "")
                return
            except ValueError:
                if attempt:
                    self._publish({}, None, known=False)
                    raise CommandRefusedError(
                        "Could not read the complete presenter list. Refresh presenters."
                    ) from None
            except (CommandRefusedError, OSError, asyncio.TimeoutError):
                self._publish({}, None, known=False)
                raise

    def _publish(self, users, full, known=True):
        for uid in set(self.list_children("user")).difference(users):
            self.deregister_child("user", uid)
        for uid, user in users.items():
            self.register_child("user", uid)
            self.set_child_state_batch("user", uid, user)
        self._users = users
        state = {
            "full_screen": bool(full) if known else None,
            "full_screen_id": full,
            "full_screen_name": users.get(full, {}).get("label", ""),
        }
        for group in ("connected", "sharing", "pending", "approved"):
            options = [
                {"value": uid, "label": f"{user['label']} ({uid})"}
                for uid, user in users.items()
                if _eligible(user, group)
            ]
            state[group + "_options"] = json.dumps(options, ensure_ascii=False)
            if group != "approved":
                state[group + "_count"] = len(options) if known else None
        self.set_states(state)

    async def refresh_children(self):
        async with self._sync:
            await self._read_users()
            await self._video()
        return {
            "user": self.list_children("user"),
            "output": self.list_children("output"),
        }

    def _user_id(self, raw, group):
        # Zero in a single-user command would affect everyone.
        uid = str(raw)
        if uid not in self._users or not _eligible(self._users[uid], group):
            raise CommandRefusedError(
                "Choose an available presenter from the current list."
            )
        return uid

    async def _presentation(self, command, params):
        template, group = ACTIONS[command]
        if group:
            await self._read_users()
            uid = self._user_id(params.get("user"), group)
            other = None
            if command == "swap":
                other = self._user_id(params.get("other"), group)
                if uid == other:
                    raise CommandRefusedError("Select two different presenters.")
            template = template.format(uid, other)
        await self._ask(ESC + template + "SHAR", "Shar" + re.escape(template))
        await self._read_users()

    async def set_device_setting(self, key, value):
        if key not in self.DRIVER_INFO["device_settings"] or value is None:
            raise CommandRefusedError("Choose a ShareLink setting and value.")
        async with self._sync:
            if key == "access_mode":
                await self._access(value)
                await self._access()
            else:
                await self._switch(key, value)
                await self._switch(key)
            if self.get_state(key) != value:
                raise CommandRefusedError("The receiver reported a different setting.")
        return True

    async def _control(self, command, params):
        key = command.removeprefix("set_")
        if key in SWITCHES:
            return await self._switch(key, params["enabled"])
        if command in ACTIONS:
            return await self._presentation(command, params)
        if command in ("read_output", "set_video_mute"):
            output = _number(params.get("output"), 1, 2, "display number")
            if command == "read_output":
                return await self._output(output)
            return await self._mute(output, params["mode"])
        if command == "set_volume":
            return await self._volume(_number(params.get("level"), -100, 0, "volume"))
        handler, args = {
            "volume_up": (self._volume, ("+",)),
            "volume_down": (self._volume, ("-",)),
            "set_display_mode": (self._display, (params.get("mode"),)),
            "set_layout_group": (self._layout, (params.get("group"),)),
            "set_access_mode": (self._access, (params.get("mode"),)),
            "refresh_users": (self._read_users, ()),
        }[command]
        return await handler(*args)

    async def send_command(self, command, params=None):
        spec = self.DRIVER_INFO["commands"].get(command)
        if not spec:
            raise CommandRefusedError("Unknown ShareLink command.")
        params = params or {}
        for key, definition in spec.get("params", {}).items():
            if params.get(key) is None:
                raise CommandRefusedError(f"Choose a value for {definition['label']}.")
        if command == "read_status":
            return await self.poll()
        async with self._sync:
            return await self._control(command, params)

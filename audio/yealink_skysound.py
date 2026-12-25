"""Network control of a single Yealink SkySound device.

Python matches replies while unsolicited events share the TCP stream, binds
device channel IDs to mutable names and reconciles model-specific rosters.
An echoed write can also indicate failure. Check readable values separately.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import re

from openavc.drivers.base import BaseDriver, ConnectionFaultError

try:
    from openavc.drivers.base import CommandRefusedError
except ImportError:  # OpenAVC before 0.37.1
    CommandRefusedError = RuntimeError


class Refused(CommandRefusedError):
    """A rejected operation or an unusable device reply."""


_AP = {"AP08"}
_CM50 = {"CM50"}
_MICS = {"CM20", "CM50"}
_AUDIO = _AP | _MICS | {"AVBridge"}
_PROCESSING = _AP | _MICS
_LIGHTS = _MICS | {"CS10", "CS10-D", "CLS120"}
_MODELS = _AUDIO | _LIGHTS
_SETTINGS = {
    "led_enabled": "set_led",
    "mute_color": "set_mute_color",
    "unmute_color": "set_unmute_color",
    "pickup_fence": "set_pickup_fence",
    "amplifier_fence": "set_amplifier_fence",
}
_INFO = "system get sys-info"
_EVENTS = "system get support-notify-event"
_SUB = "system set subscribe"
_UNSUB = "system set unsubscribe"
_NOTIFY = "system notify event"
_ROOMS = "division-room get config"
_CHANNELS = "audio get channel info"
_PRESETS = "audio get preset"
_LED = "system get led-preset enable"
_COLOR = "system get led-preset config"
_FENCE = "audio get mic-area-config"
_MUTE = "audio get mute"
_CALL = "call get state"
_GPIO = "system get hardware"
_AUTH = "The SkySound device requires the correct Command String password."
_ARRAYS = {
    "volume": ("channel volume", "arr_gain_info"),
    "gain": ("channel gain", "arr_gain_info"),
    "mute": ("channel mute", "channel_mute"),
    "noise": ("noise-reduction", "noise_reduction"),
    "bypass": ("noise-reduction-bypass", "noise_bypass"),
}
_LIMITS = {"gain": (-60, 20), "volume": (0, 100)}
_LEVELS = {"close", "low", "middle", "high"}
_METERS = ("pre_level", "post_level", "pre_peak", "post_peak", "pre_rms", "post_rms")
_CHANNEL_EVENTS = {
    "channel-mute": "channel_mute",
    "channel-volume": "arr_gain_info",
    "channel-signal": "channel_signal",
}
_EVENT_MODELS = {
    ("audio", "mute"): _MODELS,
    ("audio", "division-room"): _AP,
    ("audio", "channel-mute"): _AUDIO,
    ("audio", "channel-volume"): _AUDIO,
    ("audio", "channel-signal"): _AUDIO,
    ("device", "call"): {"AP08", "AVBridge"},
    ("device", "usb"): {"AP08", "AVBridge"},
}


_COMMAND_MODELS = {
    **dict.fromkeys(
        (
            "get_channels",
            "get_channel_volume",
            "set_channel_volume",
            "adjust_channel_volume",
            "get_channel_gain",
            "set_channel_gain",
            "adjust_channel_gain",
            "get_channel_mute",
            "mute_channel",
            "unmute_channel",
            "toggle_channel_mute",
            "read_channels",
            "read_selected",
            "get_presets",
            "recall_preset",
            "batch_volume",
            "batch_gain",
            "batch_mute",
        ),
        _AUDIO,
    ),
    **dict.fromkeys(
        (
            "get_layout",
            "set_layout",
            "combine_all",
            "divide_all",
            "apply_room_preset",
            "get_gpio",
            "get_bypass",
            "set_bypass",
            "batch_bypass",
        ),
        _AP,
    ),
    **dict.fromkeys(("get_noise", "set_noise", "batch_noise"), _PROCESSING),
    **dict.fromkeys(("get_led", "set_led"), _LIGHTS),
    **dict.fromkeys(("get_mute_color", "set_mute_color", "get_unmute_color", "set_unmute_color"), _MICS),
    **dict.fromkeys(
        ("get_pickup_fence", "set_pickup_fence", "get_amplifier_fence", "set_amplifier_fence", "get_lobes"),
        _CM50,
    ),
}


def _require(condition, message):
    if not condition:
        raise Refused(message)


def _text(value):
    _require(isinstance(value, str) and bool(value.strip()), "Expected a nonempty name.")
    return value


def _integer(value, low=-2147483648, high=2147483647):
    _require(re.fullmatch(r"-?[0-9]{1,10}", str(value)), "Expected a whole number.")
    number = int(value)
    _require(low <= number <= high, f"Choose a value from {low} to {high}.")
    return number


def _bool(value):
    word = str(value).lower()
    _require(word in ("on", "off", "1", "0", "true", "false"), "Expected on or off.")
    return word in ("on", "1", "true")


def _switch(value):
    return "on" if _bool(value) else "off"


def _one(value, allowed):
    _require(isinstance(value, str) and value in allowed, "Choose a supported value.")
    return value


def _json(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _decode(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError, RecursionError) as exc:
        raise Refused("Expected valid JSON.") from exc


def _records(data, key):
    rows = data.get(key)
    _require(isinstance(rows, list) and all(isinstance(r, dict) for r in rows), f"Missing or invalid {key}.")
    return rows


def _frame(verb, body=None):
    return (verb + (" " + _json(body) if body else "") + "\r\n").encode()


def _reply(line, verb):
    header, brace, payload = line.partition("{")
    _require(header.strip() == verb and brace, f"No data for {verb}.")
    data = _decode(brace + payload)
    _require(isinstance(data, dict) and "error-code" not in data, f"The device refused {verb}.")
    return data


def _profile(data):
    model = _text(data.get("model")).strip()
    keys = {name.upper(): name for name in _MODELS}
    key = model.upper().removeprefix("YEALINK ").removeprefix("SKYSOUND ")
    _require(key in keys, "Check the address. Expected a SkySound device.")
    return keys[key]


def _commands(base, model):
    commands = {k: v for k, v in base["commands"].items() if model in _COMMAND_MODELS.get(k, _MODELS)}
    actions = [v for v in base["actions"] if v["id"] in commands]
    settings = {k: v for k, v in base["device_settings"].items() if _SETTINGS[k] in commands}
    return {**base, "commands": commands, "actions": actions, "device_settings": settings}


def _event_keys(data):
    return {(_text(r.get("module")), _text(r.get("event"))) for r in _records(data, "notify-event")}


def _options(choices):
    return _json([{"label": name, "value": name} for name in choices])


def _partition(groups):
    _require(isinstance(groups, list) and groups, "Missing room groups.")
    result = []
    for group in groups:
        _require(isinstance(group, list) and group, "A room group cannot be empty.")
        result.append(sorted(_integer(v, 1, 4) for v in group))
    rooms = [n for group in result for n in group]
    _require(len(rooms) == len(set(rooms)), "A room appears more than once.")
    return sorted(result)


def _layout(groups):
    return " | ".join("+".join(str(n) for n in group) for group in groups)


def _layouts(rooms):
    # Generate all partitions of the rooms actually present, including
    # nonadjacent groups. The device decides which the design permits.
    if not rooms:
        return [[]]
    first, *rest = rooms
    result = []
    for groups in _layouts(rest):
        result.append([[first], *groups])
        for i, group in enumerate(groups):
            result.append(sorted([[first, *group], *groups[:i], *groups[i + 1 :]]))
    return result


def _target_layout(op, params, rooms):
    _require(rooms, "Read the AP08 room layout first.")
    if op == "combine_all":
        return [rooms]
    if op == "divide_all":
        return [[n] for n in rooms]
    groups = _partition(
        [[n.strip() for n in group.split("+")] for group in _text(params.get("layout")).split("|")]
    )
    _require(
        sorted(itertools.chain.from_iterable(groups)) == rooms, "Include every reported room exactly once."
    )
    return groups


def _color(value):
    color = _text(value).strip().lower()
    _require(
        color in ("red", "green", "orange") or re.fullmatch(r"#[a-f0-9]{6}(?:[a-f0-9]{2})?", color),
        "Enter red, green, orange or a hexadecimal color.",
    )
    return color


def _names(rows):
    names = [_text(row.get("name")) for row in rows]
    _require(len(names) == len(set(names)), "Channel names must be unique.")
    return names


def _block_id(name, mode):
    # Use a stable, punctuation-safe identifier even if the roster is reordered.
    return mode + "_" + hashlib.sha256(name.encode()).hexdigest()[:24]


def _read_value(kind, row):
    if kind == "mute":
        return _bool(row.get("value"))
    if kind == "bypass":
        return _bool(row.get("bypass"))
    if kind == "noise":
        return _one(row.get("level"), _LEVELS)
    return _integer(row.get("value"), *_LIMITS[kind])


def _channel_update(event, row):
    kind = "mute" if event == "channel-mute" else _one(row.get("type"), _LIMITS)
    return {"muted" if kind == "mute" else kind: _read_value(kind, row)}


def _checked_pins(value):
    if not value:
        return list(range(8))
    return sorted({_integer(v.strip(), 0, 7) for v in _text(value).split(",")})


def _read_group(data):
    return _partition([r.get("room_id") for r in _records(data, "room_info")])


class YealinkSkySoundDriver(BaseDriver):
    """One independently addressed SkySound endpoint."""

    DRIVER_INFO = {  # noqa: RUF012 - the catalog reads this literal
        "id": "yealink_skysound",
        "name": "Yealink SkySound",
        "manufacturer": "Yealink",
        "category": "audio",
        "version": "1.2.1",
        "verified": False,
        "author": "OpenAVC",
        "transport": "tcp",
        "ports": [6024],
        "protocols": ["tcp"],
        "discovery": {
            # Only probe on platforms that check for a login prompt first.
            "requires": "0.38.0",
            "tcp_probe": {
                "port": 6024,
                "send_ascii": "system get sys-info\r\n",
                "expect_regex": (
                    r'(?im)^system get sys-info\s*\{(?![^{}\r\n]*"error-code")[^{}\r\n]*"model"\s*:\s*"'
                    r'\s*(?:Yealink )?(?:SkySound )?(?:AP08|AVBridge|CM20|CM50|CS10(?:-D)?|CLS120)\s*"[^{}\r\n]*\}'
                ),
                "extract_manufacturer": "Yealink",
                "extract": {
                    "model": {"regex": r'"model"\s*:\s*"([^"]+)"'},
                    "firmware": {"regex": r'"firmware"\s*:\s*"([^"]+)"'},
                },
                "timeout_ms": 1500,
            },
            "port_open": [6024],
            "oui": [
                "00:15:65", "24:9a:d8", "34:97:d7", "44:db:d2", "64:4f:56", "80:5e:0c",
                "80:5e:c0", "b0:61:a9", "c4:fc:22", "ec:1d:a9", "f0:16:53",
            ],
            "hostname": [r"(?:^|[-_.])(?:sky[-_]?sound|av[-_]?bridge|ap08|cm[25]0|cs10(?:-d)?|cls120)(?:[-_.]|$)"],
            "manufacturer_alias": ["Yealink"],
        },
        "web_ui": False,
        "description": "Control SkySound room audio. Combine or separate rooms on an AP08, adjust "
        "channels, recall presets and follow live feedback from compatible processors, "
        "bridges, microphones and speakers.",
        "source_url": "https://support.yealink.com/docs/ap08/yealink-skysound-3rd-party-control-api/aa35f0c5086d4f7588cabad9c39ffb2a",
        "tags": [
            "skysound",
            "sky-sound",
            "dsp",
            "dante",
            "divisible-room",
            "microphone",
            "speaker",
            "room-designer",
            "audio-processor",
            "ap08",
            "avbridge",
            "cm20",
            "cm50",
            "cs10",
            "cs10-d",
            "cls120",
        ],
        "help": {
            "overview": "Add one device per address. Refresh loads the available channels and "
            "presets. Device mute and channel mutes are independent. Use Set layout and "
            "recall preset to change audio groups before applying an AP08 preset. Use "
            "the reported values to check changes. Locate, restart, reset and preset "
            "recall have no direct status check. In a room with a MeetingBar, choose one "
            "device to trigger call actions. Check Call status available before using In call.",
            "setup": "In Yealink Room Designer, open Device Manager, select the device, then turn on "
            "Command String under Settings → System → Service. Enter its IP address and TCP "
            "port 6024. Use a trusted AV network because commands and passwords travel in "
            "plain text. Enter the control password only when required. Check the model and "
            "available events after connection. USB and signal readings need live events.",
        },
        "compatible_models": [
            {
                "manufacturer": "Yealink",
                "models": ["AP08"],
                "confidence": "untested",
                "notes": "Room division, GPIO readings, audio channels, presets, "
                "traditional noise reduction and AI bypass.",
            },
            {
                "manufacturer": "Yealink",
                "models": ["AVBridge"],
                "confidence": "untested",
                "notes": "Channel controls, presets and call and USB events.",
            },
            {
                "manufacturer": "Yealink",
                "models": ["CM20"],
                "confidence": "untested",
                "notes": "Channel controls, noise reduction, presets and LED colors.",
            },
            {
                "manufacturer": "Yealink",
                "models": ["CM50"],
                "confidence": "untested",
                "notes": "Also reports pickup channels and supports acoustic fence "
                "control. Check available areas on your firmware.",
            },
            {
                "manufacturer": "Yealink",
                "models": ["CS10", "CS10-D", "CLS120"],
                "confidence": "untested",
                "notes": "Device mute, status, event light, identification and system "
                "controls. No individual channel API.",
            },
        ],
        "default_config": {
            "host": "",
            "port": 6024,
            "password": "",
            "profile": "Auto",
            "poll_interval": 15,
            "meter_interval": 200,
            "monitor": [],
            "gpio_inputs": "",
            "gpio_outputs": "",
            "same_source": True,
        },
        "config_schema": {
            "host": {
                "type": "string",
                "label": "Device address",
                "required": True,
                "description": "Use the address of the SkySound device with Command String enabled.",
            },
            "port": {
                "type": "integer",
                "label": "Command String port",
                "min": 1,
                "max": 65535,
                "default": 6024,
            },
            "password": {
                "type": "string",
                "label": "Control password",
                "secret": True,
                "default": "",
                "description": "Only needed when the device prompts for a "
                "password. Use a trusted AV network. TCP sends this "
                "in plain text.",
            },
            "profile": {
                "type": "enum",
                "label": "Model",
                "values": ["Auto", "AP08", "AVBridge", "CM20", "CM50", "CS10", "CS10-D", "CLS120"],
                "default": "Auto",
                "description": "Auto reads the model on connection. Choose a "
                "specific model for offline programming or "
                "simulation. A different model stops the "
                "connection.",
            },
            "poll_interval": {
                "type": "integer",
                "label": "Refresh interval (seconds)",
                "min": 1,
                "max": 3600,
                "default": 15,
                "description": "Check readings even when events are enabled. "
                "Channel lists and presets reload every fourth "
                "check.",
            },
            "meter_interval": {
                "type": "integer",
                "label": "Signal interval (ms)",
                "min": 0,
                "max": 60000,
                "default": 200,
                "advanced": True,
                "description": "Use 200 for live meters or 1000 for less "
                "traffic. Set 0 to skip signal "
                "subscriptions.",
            },
            "monitor": {
                "type": "table",
                "label": "Channels to monitor",
                "default": [],
                "advanced": True,
                "row_label": "name",
                "description": "Leave empty for all channels. Enter exact Room "
                "Designer names to limit channel mute, volume and "
                "signal events. Other channels still refresh "
                "periodically.",
                "columns": {"name": {"type": "string", "label": "Channel name", "required": True}},
            },
            "gpio_inputs": {
                "type": "string",
                "label": "AP08 inputs to monitor",
                "default": "",
                "advanced": True,
                "description": "Optional GPIO pin numbers, 0 through 7. "
                "Separate pins with commas. For example, enter "
                "1,2 for two partition sensors.",
            },
            "gpio_outputs": {
                "type": "string",
                "label": "AP08 outputs to monitor",
                "default": "",
                "advanced": True,
                "description": "Optional output pin numbers, 0 through 7. Use "
                "the direction already configured on the AP08. "
                "Output levels are read only.",
            },
            "same_source": {
                "type": "boolean",
                "label": "Report local mute changes",
                "default": True,
                "advanced": True,
                "description": "Request device mute notices even for changes made by this connection.",
            },
        },
        "state_variables": {
            "model": {"type": "string", "label": "Model"},
            "muted": {
                "type": "boolean",
                "label": "Device muted",
                "control": True,
                "cloud_priority": "high",
                "help": "Applies to the device independently of individual channel mutes.",
            },
            "call_state": {
                "type": "enum",
                "label": "Call state",
                "values": ["idle", "incoming", "talk"],
                "cloud_priority": "high",
                "help": "Last valid reading. Check Call status available before using it.",
            },
            "call_status_available": {
                "type": "boolean",
                "label": "Call status available",
                "cloud_priority": "high",
                "help": "The last call reading on this connection was valid. If unavailable, "
                "use Get call state before changing the room.",
            },
            "call_active": {
                "type": "boolean",
                "label": "Call active",
                "cloud_priority": "high",
                "help": "True while ringing or connected.",
            },
            "in_call": {
                "type": "boolean",
                "label": "In call",
                "cloud_priority": "high",
                "help": "True only after the call connects.",
            },
            "room_layout": {
                "type": "string",
                "label": "Room layout",
                "control": True,
                "cloud_priority": "high",
                "help": "A plus joins rooms. A vertical bar separates groups.",
            },
            "rooms_combined": {"type": "boolean", "label": "All rooms combined"},
            "room_count": {"type": "integer", "label": "Room count"},
            "usb_1": {
                "type": "boolean",
                "label": "USB 1 connected",
                "help": "Reported by USB events only. Unknown until the first event on this connection.",
            },
            "usb_2": {
                "type": "boolean",
                "label": "USB 2 connected",
                "help": "Reported by USB events only. Unknown until the first event on this connection.",
            },
            "usb_ports": {"type": "string", "label": "USB port readings"},
            "encrypted": {
                "type": "boolean",
                "label": "Device encryption active",
                "help": "The setting reported by the device. The Command String "
                "connection itself uses plain TCP.",
            },
            "led_enabled": {"type": "boolean", "label": "Event LED enabled", "control": True},
            "mute_color": {"type": "string", "label": "Muted LED color"},
            "unmute_color": {"type": "string", "label": "Unmuted LED color"},
            "pickup_fence": {"type": "boolean", "label": "Pickup area fence", "control": True},
            "amplifier_fence": {"type": "boolean", "label": "Amplifier area fence", "control": True},
            "lobe_count": {"type": "integer", "label": "Maximum pickup channels"},
            "channel_count": {"type": "integer", "label": "Audio channels"},
            "feedback_enabled": {"type": "boolean", "label": "Live feedback requested"},
            "firmware": {"type": "string", "label": "Firmware", "cloud_priority": "low"},
            "hardware": {"type": "string", "label": "Hardware revision", "cloud_priority": "low"},
            "serial_number": {"type": "string", "label": "Serial number", "cloud_priority": "low"},
            "mac_address": {"type": "string", "label": "MAC address", "cloud_priority": "low"},
            "vendor": {"type": "string", "label": "Vendor", "cloud_priority": "low"},
            "control_version": {"type": "string", "label": "Control API version", "cloud_priority": "low"},
            "network": {"type": "string", "label": "Network interfaces", "cloud_priority": "low"},
            "dante_name": {"type": "string", "label": "Dante name", "cloud_priority": "low"},
            "presets": {"type": "string", "label": "Preset details", "cloud_priority": "low"},
            "preset_options": {"type": "string", "label": "Available presets", "cloud_priority": "low"},
            "layout_options": {"type": "string", "label": "Available room layouts", "cloud_priority": "low"},
            "supported_events": {
                "type": "string",
                "label": "Available notifications",
                "cloud_priority": "low",
            },
            "requested_events": {
                "type": "string",
                "label": "Requested notifications",
                "cloud_priority": "low",
            },
            "received_events": {"type": "string", "label": "Notifications received", "cloud_priority": "low"},
            "feedback_issue": {"type": "string", "label": "Live feedback issue", "cloud_priority": "low"},
            "last_error": {"type": "string", "label": "Last command error"},
            "refresh_issue": {"type": "string", "label": "Refresh issue"},
        },
        "child_entity_types": {
            "channel": {
                "label": "Channel",
                "label_plural": "Channels",
                "id_format": {"type": "integer", "min": 0, "max": 2147483647},
                "state_variables": {
                    "name": {"type": "string", "label": "Channel name"},
                    "usage": {"type": "string", "label": "Processing block"},
                    "volume": {
                        "type": "integer",
                        "label": "Volume",
                        "min": 0,
                        "max": 100,
                        "step": 1,
                        "control": True,
                    },
                    "gain": {
                        "type": "integer",
                        "label": "Gain",
                        "min": -60,
                        "max": 20,
                        "step": 1,
                        "control": True,
                    },
                    "muted": {"type": "boolean", "label": "Muted", "control": True, "cloud_priority": "high"},
                    "pre_level": {"type": "integer", "label": "Input level (raw)", "cloud_priority": "low"},
                    "pre_peak": {"type": "integer", "label": "Input peak", "cloud_priority": "low"},
                    "pre_rms": {"type": "integer", "label": "Input RMS", "cloud_priority": "low"},
                    "post_level": {"type": "integer", "label": "Output level (raw)", "cloud_priority": "low"},
                    "post_peak": {"type": "integer", "label": "Output peak", "cloud_priority": "low"},
                    "post_rms": {"type": "integer", "label": "Output RMS", "cloud_priority": "low"},
                },
                "summary_fields": ["volume", "muted"],
            },
            "noise": {
                "label": "Noise reduction block",
                "label_plural": "Noise reduction blocks",
                "id_format": {"type": "string", "max_length": 64},
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "mode": {"type": "enum", "label": "Processing mode", "values": ["traditional", "ai"]},
                    "level": {
                        "type": "enum",
                        "label": "Reduction",
                        "values": ["close", "low", "middle", "high"],
                        "control": True,
                    },
                },
                "summary_fields": ["level", "mode"],
            },
            "bypass": {
                "label": "AI noise reduction block",
                "label_plural": "AI noise reduction blocks",
                "id_format": {"type": "string", "max_length": 64},
                "state_variables": {
                    "name": {"type": "string", "label": "Name"},
                    "bypassed": {"type": "boolean", "label": "Bypassed", "control": True},
                },
                "summary_fields": ["bypassed"],
            },
            "gpio": {
                "label": "GPIO pin",
                "label_plural": "GPIO pins",
                "id_format": {"type": "integer", "min": 0, "max": 7},
                "state_variables": {
                    "mode": {"type": "enum", "label": "Direction", "values": ["input", "output"]},
                    "high": {"type": "boolean", "label": "High"},
                },
                "summary_fields": ["mode", "high"],
            },
            "lobe": {
                "label": "Pickup channel",
                "label_plural": "Pickup channels",
                "id_format": {"type": "integer", "min": 1, "max": 128},
                "state_variables": {
                    "enabled": {"type": "boolean", "label": "Enabled"},
                    "active": {"type": "boolean", "label": "Active"},
                },
                "summary_fields": ["enabled", "active"],
            },
        },
        "device_settings": {
            "led_enabled": {"type": "boolean", "label": "Event LED enabled", "default": True, "setup": False},
            "pickup_fence": {
                "type": "boolean",
                "label": "Pickup area fence",
                "default": False,
                "setup": False,
            },
            "amplifier_fence": {
                "type": "boolean",
                "label": "Amplifier area fence",
                "default": False,
                "setup": False,
            },
            "mute_color": {
                "type": "string",
                "label": "Muted LED color",
                "default": "red",
                "setup": False,
                "help": "Use red, green, orange or a hexadecimal color beginning with #.",
            },
            "unmute_color": {
                "type": "string",
                "label": "Unmuted LED color",
                "default": "green",
                "setup": False,
                "help": "Use red, green, orange or a hexadecimal color beginning with #.",
            },
        },
        "commands": {
            "refresh": {
                "label": "Refresh",
                "help": "Read supported controls and reload device lists. A partial refresh keeps "
                "valid readings and reports the failure. Use Stop on Error in a macro that "
                "depends on these readings.",
            },
            "get_mute": {
                "label": "Get device mute",
                "help": "Read the overall mute, which is separate from individual channels.",
                "query_for": "muted",
            },
            "mute_on": {
                "label": "Mute device",
                "help": "Change the overall mute and check the result. Individual "
                "channel mute settings stay separate.",
                "sets": {"muted": True},
            },
            "mute_off": {
                "label": "Unmute device",
                "help": "Change the overall mute and check the result. Individual "
                "channel mute settings stay separate.",
                "sets": {"muted": False},
            },
            "toggle_mute": {
                "label": "Toggle device mute",
                "help": "Read overall mute, switch it and check the result.",
            },
            "get_call_state": {
                "label": "Get call state",
                "help": "Read idle, incoming or talk. Call active includes ringing.",
                "query_for": "call_state",
            },
            "get_channels": {
                "label": "Get channels",
                "help": "Reload channel names, identifiers, audio levels and mutes from Room Designer.",
                "query_for": "channel_count",
            },
            "get_channel_volume": {
                "label": "Get channel volume",
                "help": "Read one channel. Use Read all channels to refresh the entire mix.",
                "params": {
                    "channel": {
                        "type": "child_id",
                        "label": "Channel",
                        "required": True,
                        "child_type": "channel",
                    }
                },
                "query_for": "volume",
            },
            "set_channel_volume": {
                "label": "Set channel volume",
                "help": "Set the absolute volume and read it back. The "
                "returned level may differ by one step.",
                "sets": {"volume": "{value}"},
                "params": {
                    "channel": {
                        "type": "child_id",
                        "label": "Channel",
                        "required": True,
                        "child_type": "channel",
                    },
                    "value": {"type": "integer", "label": "Volume", "required": True, "min": 0, "max": 100},
                },
            },
            "adjust_channel_volume": {
                "label": "Adjust channel volume",
                "help": "Enter a positive change to raise the level or a "
                "negative one to lower it. Stops at the limits. "
                "The returned level may differ by one step.",
                "params": {
                    "channel": {
                        "type": "child_id",
                        "label": "Channel",
                        "required": True,
                        "child_type": "channel",
                    },
                    "delta": {
                        "type": "integer",
                        "label": "Change",
                        "required": True,
                        "min": -100,
                        "max": 100,
                    },
                },
            },
            "get_channel_gain": {
                "label": "Get channel gain",
                "help": "Read one channel. Use Read all channels to refresh the entire mix.",
                "params": {
                    "channel": {
                        "type": "child_id",
                        "label": "Channel",
                        "required": True,
                        "child_type": "channel",
                    }
                },
                "query_for": "gain",
            },
            "set_channel_gain": {
                "label": "Set channel gain",
                "help": "Set the absolute gain and read it back.",
                "sets": {"gain": "{value}"},
                "params": {
                    "channel": {
                        "type": "child_id",
                        "label": "Channel",
                        "required": True,
                        "child_type": "channel",
                    },
                    "value": {"type": "integer", "label": "Gain", "required": True, "min": -60, "max": 20},
                },
            },
            "adjust_channel_gain": {
                "label": "Adjust channel gain",
                "help": "Enter a positive change to raise the level or a "
                "negative one to lower it. Stops at the limits.",
                "params": {
                    "channel": {
                        "type": "child_id",
                        "label": "Channel",
                        "required": True,
                        "child_type": "channel",
                    },
                    "delta": {"type": "integer", "label": "Change", "required": True, "min": -80, "max": 80},
                },
            },
            "get_channel_mute": {
                "label": "Get channel mute",
                "help": "Read one channel. Use Read all channels to refresh the entire mix.",
                "params": {
                    "channel": {
                        "type": "child_id",
                        "label": "Channel",
                        "required": True,
                        "child_type": "channel",
                    }
                },
                "query_for": "muted",
            },
            "mute_channel": {
                "label": "Mute channel",
                "help": "Set this channel independently of device mute and verify the result.",
                "sets": {"muted": True},
                "params": {
                    "channel": {
                        "type": "child_id",
                        "label": "Channel",
                        "required": True,
                        "child_type": "channel",
                    }
                },
            },
            "unmute_channel": {
                "label": "Unmute channel",
                "help": "Set this channel independently of device mute and verify the result.",
                "sets": {"muted": False},
                "params": {
                    "channel": {
                        "type": "child_id",
                        "label": "Channel",
                        "required": True,
                        "child_type": "channel",
                    }
                },
            },
            "toggle_channel_mute": {
                "label": "Toggle channel mute",
                "help": "Read and reverse this channel’s mute.",
                "params": {
                    "channel": {
                        "type": "child_id",
                        "label": "Channel",
                        "required": True,
                        "child_type": "channel",
                    }
                },
            },
            "read_channels": {
                "label": "Read all channels",
                "help": "Refresh volume, gain and mute for all named audio channels.",
            },
            "read_selected": {
                "label": "Read selected channels",
                "help": "Read a group in one request. Enter channel names as a "
                "JSON array. For noise reduction and bypass use objects "
                "with name and mode.",
                "params": {
                    "reading": {
                        "type": "enum",
                        "label": "Reading",
                        "required": True,
                        "values": ["volume", "gain", "mute", "noise", "bypass"],
                    },
                    "channels": {
                        "type": "string",
                        "label": "Channel list",
                        "required": True,
                        "help": '["Dante Input-1","Dante Input-2"] '
                        'or [{"name":"AEC (Dante '
                        'Input-1)","mode":"traditional"}]',
                    },
                },
            },
            "get_presets": {
                "label": "List presets",
                "help": "Read custom and built-in preset names and identifiers.",
                "query_for": "presets",
            },
            "recall_preset": {
                "label": "Recall audio preset",
                "help": "Load a preset by name and refresh audio. The device does "
                "not identify the active preset.",
                "confirm": "Recall this preset and change room audio settings?",
                "params": {
                    "preset": {
                        "type": "string",
                        "label": "Audio preset",
                        "required": True,
                        "options_state": "preset_options",
                    }
                },
            },
            "get_layout": {
                "label": "Get room layout",
                "help": "Read which rooms the AP08 currently groups together.",
                "query_for": "room_layout",
            },
            "set_layout": {
                "label": "Set room layout",
                "help": "Group the rooms and verify the resulting layout.",
                "confirm": "Change room audio groups? Microphones and speakers may be shared between rooms.",
                "params": {
                    "layout": {
                        "type": "string",
                        "label": "Room layout",
                        "required": True,
                        "options_state": "layout_options",
                        "help": "Choose a layout or enter groups such "
                        "as 1+2 | 3. Include every room exactly "
                        "once.",
                    }
                },
            },
            "combine_all": {
                "label": "Combine all rooms",
                "help": "Join every room reported by the AP08.",
                "confirm": "Change room audio groups? Microphones and speakers may be shared between rooms.",
            },
            "divide_all": {
                "label": "Separate all rooms",
                "help": "Give each room its own audio group.",
                "confirm": "Change room audio groups? Microphones and speakers may be shared between rooms.",
            },
            "apply_room_preset": {
                "label": "Set layout and recall preset",
                "help": "Check both choices, change and verify the layout, "
                "then recall the preset. A failed recall leaves the "
                "layout in place.",
                "confirm": "Change room audio groups? Microphones and speakers may be shared between rooms.",
                "params": {
                    "layout": {
                        "type": "string",
                        "label": "Room layout",
                        "required": True,
                        "options_state": "layout_options",
                        "help": "Choose a layout or enter groups "
                        "such as 1+2 | 3. Include every "
                        "room exactly once.",
                    },
                    "preset": {
                        "type": "string",
                        "label": "Audio preset",
                        "required": True,
                        "options_state": "preset_options",
                    },
                },
            },
            "get_gpio": {
                "label": "Read GPIO",
                "help": "Read one or more AP08 pins in the chosen direction. Omit the "
                "pin list for all eight.",
                "params": {
                    "mode": {
                        "type": "enum",
                        "label": "Direction",
                        "required": True,
                        "values": ["input", "output"],
                    },
                    "pins": {
                        "type": "string",
                        "label": "Pins",
                        "help": "Enter pin numbers 0 to 7 separated by commas, for example 1,2.",
                    },
                },
            },
            "get_noise": {
                "label": "Read noise reduction",
                "help": "Read all available processing blocks and levels.",
            },
            "set_noise": {
                "label": "Set noise reduction",
                "help": "Select a reported block. Close turns reduction off. AI level "
                "applies only to CM20 and CM50.",
                "sets": {"level": "{level}"},
                "params": {
                    "block": {
                        "type": "child_id",
                        "label": "Processing block",
                        "required": True,
                        "child_type": "noise",
                    },
                    "level": {
                        "type": "enum",
                        "label": "Reduction",
                        "required": True,
                        "values": ["close", "low", "middle", "high"],
                    },
                },
            },
            "get_bypass": {
                "label": "Read AI noise reduction bypass",
                "help": "Read whether each AP08 AI block is bypassed.",
            },
            "set_bypass": {
                "label": "Set AI noise reduction bypass",
                "help": "Turn bypass on to skip AI processing, or off to use it.",
                "sets": {"bypassed": "{bypassed}"},
                "params": {
                    "block": {
                        "type": "child_id",
                        "label": "AI block",
                        "required": True,
                        "child_type": "bypass",
                    },
                    "bypassed": {"type": "boolean", "label": "Bypass", "required": True},
                },
            },
            "batch_volume": {
                "label": "Set multiple volumes",
                "help": "Send several changes together and verify each. Use the "
                "exact device names. Mode can be assign or adjust.",
                "confirm": "Apply these changes to all listed channels?",
                "params": {
                    "changes": {
                        "type": "string",
                        "label": "Changes (JSON array)",
                        "required": True,
                        "help": '[{"name":"Dante Input-1","value":50,"mode":"assign"}]',
                    }
                },
            },
            "batch_gain": {
                "label": "Set multiple gains",
                "help": "Send several changes together and verify each. Use the exact "
                "device names. Mode can be assign or adjust.",
                "confirm": "Apply these changes to all listed channels?",
                "params": {
                    "changes": {
                        "type": "string",
                        "label": "Changes (JSON array)",
                        "required": True,
                        "help": '[{"name":"USB Input-1","value":-3,"mode":"adjust"}]',
                    }
                },
            },
            "batch_mute": {
                "label": "Set multiple channel mutes",
                "help": "Send several changes together and verify each. Use the exact device names. ",
                "confirm": "Apply these changes to all listed channels?",
                "params": {
                    "changes": {
                        "type": "string",
                        "label": "Changes (JSON array)",
                        "required": True,
                        "help": '[{"name":"USB Input-1","value":"on"}]',
                    }
                },
            },
            "batch_noise": {
                "label": "Set multiple noise reduction levels",
                "help": "Send several changes together and verify each. Use the exact device names. ",
                "confirm": "Apply these changes to all listed channels?",
                "params": {
                    "changes": {
                        "type": "string",
                        "label": "Changes (JSON array)",
                        "required": True,
                        "help": '[{"name":"AEC (Dante Input-1)","mode":"traditional","level":"middle"}]',
                    }
                },
            },
            "batch_bypass": {
                "label": "Set multiple AI bypasses",
                "help": "Send several changes together and verify each. Use the exact device names. ",
                "confirm": "Apply these changes to all listed channels?",
                "params": {
                    "changes": {
                        "type": "string",
                        "label": "Changes (JSON array)",
                        "required": True,
                        "help": '[{"name":"AI NR (Mix Out 1)","mode":"ai","bypass":"off"}]',
                    }
                },
            },
            "get_led": {
                "label": "Read event LED",
                "help": "Check whether the event light is enabled.",
                "query_for": "led_enabled",
            },
            "set_led": {
                "label": "Set event LED",
                "help": "Enable or disable the event light.",
                "sets": {"led_enabled": "{enabled}"},
                "params": {"enabled": {"type": "boolean", "label": "Enabled", "required": True}},
            },
            "get_mute_color": {
                "label": "Read muted LED color",
                "help": "Read the event color for this microphone.",
                "query_for": "mute_color",
            },
            "set_mute_color": {
                "label": "Set muted LED color",
                "help": "Use red, green, orange or a hexadecimal color beginning with #.",
                "sets": {"mute_color": "{color}"},
                "params": {"color": {"type": "string", "label": "Color", "required": True, "color_form": "code"}},
            },
            "get_unmute_color": {
                "label": "Read unmuted LED color",
                "help": "Read the event color for this microphone.",
                "query_for": "unmute_color",
            },
            "set_unmute_color": {
                "label": "Set unmuted LED color",
                "help": "Use red, green, orange or a hexadecimal color beginning with #.",
                "sets": {"unmute_color": "{color}"},
                "params": {"color": {"type": "string", "label": "Color", "required": True, "color_form": "code"}},
            },
            "get_pickup_fence": {
                "label": "Read pickup fence",
                "help": "Check this acoustic fence on a CM50 that reports it.",
                "query_for": "pickup_fence",
            },
            "set_pickup_fence": {
                "label": "Set pickup fence",
                "help": "Change this acoustic fence only if the CM50 reports the area.",
                "sets": {"pickup_fence": "{enabled}"},
                "params": {"enabled": {"type": "boolean", "label": "Enabled", "required": True}},
            },
            "get_amplifier_fence": {
                "label": "Read amplifier fence",
                "help": "Check this acoustic fence on a CM50 that reports it.",
                "query_for": "amplifier_fence",
            },
            "set_amplifier_fence": {
                "label": "Set amplifier fence",
                "help": "Change this acoustic fence only if the CM50 reports the area.",
                "sets": {"amplifier_fence": "{enabled}"},
                "params": {"enabled": {"type": "boolean", "label": "Enabled", "required": True}},
            },
            "get_lobes": {
                "label": "Read pickup channels",
                "help": "Check enabled and active microphone pickup areas.",
                "query_for": "lobe_count",
            },
            "get_info": {
                "label": "Get device information",
                "help": "Check model, serial number, hardware and firmware.",
                "query_for": "model",
            },
            "get_network": {
                "label": "Get network interfaces",
                "help": "Read interface details and the Dante name where available.",
                "query_for": "network",
            },
            "get_encryption": {
                "label": "Get encryption status",
                "help": "Check the device encryption flag. The control connection uses plain TCP.",
                "query_for": "encrypted",
            },
            "get_events": {
                "label": "List supported events",
                "help": "Read the live notifications offered by this firmware.",
                "query_for": "supported_events",
            },
            "resume_feedback": {
                "label": "Resume live feedback",
                "help": "Reload available events and request live feedback for this connection.",
            },
            "pause_feedback": {
                "label": "Pause live feedback",
                "help": "Unsubscribe on this connection until resumed or "
                "reconnected. Periodic readings continue.",
            },
            "locate": {
                "label": "Locate device",
                "help": "Turn the device location indicator on or off. Check it on the unit.",
                "params": {"enabled": {"type": "boolean", "label": "Identify device", "required": True}},
            },
            "restart": {
                "label": "Restart device",
                "help": "Request a restart. The device can go offline for several minutes.",
                "confirm": "Restart the device and interrupt audio?",
                "restarts_device_for": 180,
            },
            "factory_reset": {
                "label": "Factory reset",
                "help": "Erase device settings. Enter the reported serial number "
                "to authorize the operation. The network address may "
                "change.",
                "confirm": "Erase the device configuration and restore factory "
                "defaults? You may lose network access.",
                "restarts_device_for": 300,
                "params": {
                    "serial_number": {"type": "string", "label": "Device serial number", "required": True}
                },
            },
        },
        "actions": [
            {"id": "mute_on", "kind": "command"},
            {"id": "mute_off", "kind": "command"},
            {"id": "set_channel_volume", "kind": "command"},
            {"id": "mute_channel", "kind": "command"},
            {"id": "unmute_channel", "kind": "command"},
            {"id": "recall_preset", "kind": "command"},
            {"id": "set_layout", "kind": "command"},
            {"id": "locate", "kind": "command"},
            {"id": "refresh", "kind": "command"},
        ],
        "min_platform_version": "0.36.0",
    }

    def __init__(self, device_id, config, state, events):
        super().__init__(device_id, config, state, events)
        self._io = asyncio.Lock()
        self._banner = asyncio.Event()
        self._greeting = ""
        self._pending = None
        self._expected = ""
        self._model = self.config.get("profile", "Auto")
        self._retry_events = False
        if self._model in _MODELS:
            self.DRIVER_INFO = _commands(type(self).DRIVER_INFO, self._model)
        self._by_name = {}
        self._by_usage = {}
        self._blocks = {"noise": {}, "bypass": {}}
        self._rooms = []
        self._presets = set()
        self._offered = set()
        self._watching = ()
        self._subscription_issue = ""
        self._requested = set()
        self._seen = set()
        self._ports = {}
        self._paused = False
        self._ticks = 0

    def _transport_kwargs(self, transport_type, kwargs):
        # A bare CRLF is a negative response. Split at LF to retain the
        # CR until on_data_received, since empty frames are discarded.
        kwargs.update(delimiter=b"\n", ssl=False)
        return kwargs

    async def _pre_connect(self):
        self.set_state("call_status_available", False)
        self._banner.clear()
        self._greeting = ""
        self._paused = False
        self._ticks = 0
        self._seen.clear()
        self._requested.clear()
        self._offered.clear()
        self._watching = ()
        self._ports.clear()
        self._retry_events = False
        try:
            self._interval = _integer(self.config.get("meter_interval", 200), 0, 60000)
            self._monitor = _names(self.config.get("monitor") or [])
            self._local = int(_bool(self.config.get("same_source", True)))
            self._pins = {
                mode: _checked_pins(self.config["gpio_" + mode + "s"])
                for mode in ("input", "output")
                if self.config.get("gpio_" + mode + "s")
            }
            _require(
                not set(self._pins.get("input", [])).intersection(self._pins.get("output", [])),
                "Conflicting GPIO directions.",
            )
        except (Refused, AttributeError, TypeError) as exc:
            raise ConnectionFaultError(
                "Check the monitored channel names, GPIO pins and signal interval.", code="invalid_config"
            ) from exc

    async def on_data_received(self, data):
        line = data.decode("utf-8", "replace").strip()
        if line.startswith(_NOTIFY):
            self._notice(line)
            return
        if line and not self._banner.is_set():
            self._greeting = line
            self._banner.set()
        self._deliver_response(line)

    def _deliver_response(self, line):
        if not self._pending or self._pending.done():
            return
        header = line.partition("{")[0].strip()
        failure = header.startswith("subscribe-fail") or line in ("", "Password:")
        if failure or self._expected in ("", header):
            self._pending.set_result(line)

    async def _exchange(self, verb, data):
        if self.transport is None:
            raise ConnectionError("SkySound is disconnected.")
        self._expected = verb
        self._pending = asyncio.get_running_loop().create_future()
        try:
            await self.transport.send(data)
            return await asyncio.wait_for(self._pending, 5)
        except (TimeoutError, asyncio.CancelledError):
            # A late reply cannot be distinguished from the next response.
            self._force_disconnect()
            raise
        finally:
            self._pending = None

    async def _ask(self, verb, body=None):
        line = await self._exchange(verb, _frame(verb, body))
        if line == "Password:":
            raise ConnectionFaultError(_AUTH, code="auth_failed")
        _require("subscribe-fail" not in line.partition("{")[0], f"Subscription rejected for {verb}.")
        response = _reply(line, verb)
        if " set " in verb:
            _require(response == body, f"Unexpected echo for {verb}. Check the device.")
        return response

    async def _sign_in(self):
        try:
            await asyncio.wait_for(self._banner.wait(), 1.5)
        except TimeoutError:
            return
        if self._greeting != "Password:":
            return
        password = self.config.get("password")
        if not isinstance(password, str) or not re.fullmatch(r"[^\r\n]+", password):
            raise ConnectionFaultError(_AUTH, code="auth_failed")
        reply = await self._exchange("", _frame(password))
        if reply.lower().replace(" ", "").rstrip(".") != "welcomeyealinkcentralcontrol":
            raise ConnectionFaultError(_AUTH, code="auth_failed")

    async def _post_connect(self):
        async with self._io:
            await self._sign_in()
            try:
                await self._identity()
            except Refused as exc:
                raise ConnectionFaultError(str(exc), code="invalid_config") from exc

    async def _identity(self):
        data = await self._ask(_INFO)
        model = _profile(data)
        requested = self.config.get("profile", "Auto")
        _require(requested in ("Auto", model), f"Expected {requested}. The device reports {model}.")
        self._model = model
        self.DRIVER_INFO = _commands(type(self).DRIVER_INFO, model)
        self.set_states(
            {
                "model": model,
                "firmware": data.get("firmware"),
                "hardware": data.get("hardware"),
                "control_version": data.get("cc-version"),
                "mac_address": data.get("macaddress"),
                "serial_number": data.get("serialnumber"),
                "vendor": data.get("vendor"),
            }
        )
        return data

    async def _close_session(self):
        if self._pending and not self._pending.done():
            self._pending.set_exception(ConnectionError("SkySound connection closed."))
        self._requested.clear()
        self.set_states(
            {
                "call_status_available": False,
                "usb_1": None,
                "usb_2": None,
                "usb_ports": "",
                "feedback_enabled": False,
                "feedback_issue": "",
                "requested_events": "",
                "received_events": "",
            }
        )
        self._clear_meters()

    async def _liveness_probe(self):
        async with self._io:
            await self._ask(_INFO)

    def _child(self, kind, key, label, fields):
        self.register_child(kind, key)
        old = self.get_child_state(kind, key)
        if not old.get("label") or old["label"] == old.get("name"):
            fields = {**fields, "label": label}
        self.set_child_state_batch(kind, key, fields)

    def _prune(self, kind, keep):
        for key in set(self.list_children(kind)) - set(keep):
            self.deregister_child(kind, key)

    async def _channels(self):
        rows = _records(await self._ask(_CHANNELS), "channel_name")
        names = _names(rows)
        ids = [_integer(r.get("channel_id"), 0) for r in rows]
        _require(len(ids) == len(set(ids)), "Duplicate channel IDs. Refresh the channel list.")
        self._by_name = dict(zip(names, ids))
        self._by_usage = {}
        for row, key in zip(rows, ids):
            usage = str(row.get("usage", ""))
            self._child("channel", key, row["name"], {"name": row["name"], "usage": usage})
            self._by_usage[usage] = key if usage not in self._by_usage else None
        self._prune("channel", ids)
        self.set_state("channel_count", len(ids))
        return names

    async def _audio(self, kind, names=None):
        suffix, field = _ARRAYS[kind]
        wanted = names
        if (kind, names) == ("volume", None):
            # Without explicit names the device returns gain instead of volume.
            wanted = list(self._by_name)
        if wanted == []:
            return {}
        body = {field: wanted} if wanted else None
        rows = _records(await self._ask("audio get " + suffix, body), field)
        if kind in self._blocks:
            return self._processors(kind, rows, not wanted)
        _names(rows)
        values = {r["name"]: _read_value(kind, r) for r in rows}
        prop = "muted" if kind == "mute" else kind
        updates = [
            ("channel", self._by_name[n], {prop: value}) for n, value in values.items() if n in self._by_name
        ]
        self.set_children_state_batch(updates)
        _require(
            not wanted or set(wanted) <= values.keys(), f"Missing {kind} feedback. Refresh the channel list."
        )
        return values

    def _processors(self, kind, rows, full=True):
        entries = {}
        values = {}
        for row in rows:
            name = _text(row.get("name"))
            mode = _one(row.get("mode"), ("ai", "traditional"))
            key = _block_id(name, mode)
            entries[key] = (name, mode)
            values[(name, mode)] = _read_value(kind, row)
        for key, (name, mode) in entries.items():
            value = values[name, mode]
            fields = {"mode": mode, "level": value} if kind == "noise" else {"bypassed": value}
            self._child(kind, key, name + " (" + mode + ")", {"name": name, **fields})
        if full:
            self._blocks[kind] = entries
            self._prune(kind, entries)
        else:
            self._blocks[kind].update(entries)
        return values

    def _division(self, data):
        groups = _read_group(data)
        self._rooms = sorted(itertools.chain.from_iterable(groups))
        self.set_states(
            {
                "room_layout": _layout(groups),
                "rooms_combined": len(groups) == 1,
                "room_count": len(self._rooms),
                "layout_options": _options(map(_layout, _layouts(self._rooms))),
            }
        )
        return groups

    def _call(self, state):
        if state not in ("idle", "incoming", "talk"):
            self.set_state("call_status_available", False)
            raise Refused("Invalid call status. Check the call on the device.")
        self.set_states(
            {
                "call_state": state,
                "call_active": state != "idle",
                "in_call": state == "talk",
                "call_status_available": True,
            }
        )
        return state

    async def _selected(self, p):
        kind = _one(p.get("reading"), _ARRAYS)
        entries = _decode(p.get("channels"))
        _require(isinstance(entries, list) and entries, "Enter a nonempty list.")
        if kind not in self._blocks:
            names = [_text(name) for name in entries]
            _require(set(names) <= self._by_name.keys(), "Choose channels listed by the device.")
            return await self._audio(kind, names)
        _require("get_" + kind in self.DRIVER_INFO["commands"], "This model does not offer that reading.")
        selectors = [
            (_text(r.get("name")), _text(r.get("mode"))) for r in _records({"items": entries}, "items")
        ]
        _require(set(selectors) <= set(self._blocks[kind].values()), "Choose reported blocks and modes.")
        values = await self._audio(kind, [{"name": n, "mode": m} for n, m in selectors])
        _require(set(selectors) <= values.keys(), "Incomplete processing block readings.")
        return [{"name": n, "mode": m, "value": values[n, m]} for n, m in selectors]

    async def _list_presets(self):
        rows = _records(await self._ask(_PRESETS), "preset_info")
        names = [_text(r.get("preset_name")) for r in rows]
        self._presets = set(names)
        self.set_states({"presets": _json(rows), "preset_options": _options(names)})
        return rows

    async def _network(self):
        data = await self._ask("network get info")
        ports = _records(data, "network-list")
        self.set_states({"network": _json(ports), "dante_name": data.get("dante-name", "")})
        return ports

    async def _gpio(self, params):
        mode = _one(params.get("mode"), ("input", "output"))
        pins = _checked_pins(params.get("pins"))
        data = await self._ask(_GPIO, {"hal_list": [{"type": "gpio", "mode": mode, "index": pins}]})
        levels = {}
        for group in _records(data, "hal_list"):
            _require(group.get("type") == "gpio" and group.get("mode") == mode, "Unexpected GPIO group.")
            for row in _records(group, "status"):
                pin = _integer(row.get("index"), 0, 7)
                _require(pin in pins, "Unexpected GPIO number.")
                levels[pin] = _one(row.get("status"), ("high", "low")) == "high"
        for pin, high in levels.items():
            self._child("gpio", pin, f"GPIO {pin}", {"mode": mode, "high": high})
        _require(set(levels) == set(pins), "Incomplete GPIO readings. Check pin numbers and directions.")
        return levels

    async def _lobes(self):
        data = await self._ask("audio get lobe-enable")
        count = _integer(data.get("max_channel_count"), 1, 128)
        enabled = data.get("channel_enable")
        active = (await self._ask("audio get lobe-activation")).get("active_status")
        for values in (enabled, active):
            _require(isinstance(values, list) and len(values) == count, "Incomplete pickup channel list.")
        pairs = [(_bool(e), _bool(a)) for e, a in zip(enabled, active)]
        for i, (on, live) in enumerate(pairs, 1):
            self._child("lobe", i, f"Pickup {i}", {"enabled": on, "active": live})
        self._prune("lobe", range(1, count + 1))
        self.set_state("lobe_count", count)
        return pairs

    async def _read_setting(self, key):
        part = key.split("_")[0]
        if key == "led_enabled":
            value = _bool((await self._ask(_LED)).get("enable"))
        elif key.endswith("_color"):
            data = await self._ask(_COLOR, {"event": part})
            _require(data.get("event") == part, "Unexpected LED event.")
            value = _color(data.get("color"))
        else:
            data = (await self._ask(_FENCE, {"acoustic_fence": [part]})).get("acoustic_fence")
            _require(isinstance(data, dict) and part in data, f"No {part} fence reported by this CM50.")
            value = _bool(data[part])
        self.set_state(key, value)
        return value

    async def _scalar(self, key):
        if key == "call_state":
            try:
                data = await self._ask(_CALL)
            except (RuntimeError, OSError, ValueError):
                self.set_state("call_status_available", False)
                raise
            return self._call(data.get("call-status"))
        if key == "encrypted":
            data = await self._ask("system get encryption-status")
            value = _one(data.get("status"), ("active", "inactive")) == "active"
        else:
            value = _bool((await self._ask(_MUTE)).get("status"))
        self.set_state(key, value)
        return value

    def _clear_meters(self):
        self.set_children_state_batch(
            [("channel", n, dict.fromkeys(_METERS)) for n in self.list_children("channel")]
        )

    def _usb(self, data):
        for row in _records(data, "usb"):
            key = _text(row.get("id"))
            self._ports[key] = _bool(row.get("status"))
        values = {k: v for k, v in self._ports.items() if k in ("usb_1", "usb_2")}
        self.set_states({**values, "usb_ports": _json(self._ports)})

    def _channel_event(self, event, data):
        updates = {}
        for row in _records(data, _CHANNEL_EVENTS[event]):
            name = _text(row.get("name") or row.get("usage"))
            channel = self._by_name.get(name, self._by_usage.get(name))
            if channel is None:
                self.set_state("feedback_issue", "Unknown channel in live feedback. Refresh the list.")
                continue
            if event == "channel-signal":
                update = {k: _integer(row.get(k)) for k in _METERS}
            else:
                update = _channel_update(event, row)
            updates.setdefault(channel, {}).update(update)
        self.set_children_state_batch([("channel", key, fields) for key, fields in updates.items()])

    def _notice(self, line):
        key = None
        try:
            envelope = _reply(line, _NOTIFY)
            key = (_text(envelope.get("module")), _text(envelope.get("event")))
            if key not in self._requested:
                return
            data = envelope.get("data")
            if isinstance(data, str):
                data = _decode(data)
            _require(isinstance(data, dict), "Invalid notification payload.")
            self._apply_notice(key[1], data)
            if key not in self._seen:
                self._seen.add(key)
                self.set_state("received_events", ", ".join(sorted(e for _, e in self._seen)))
        except (Refused, TypeError, ValueError):
            if key == ("device", "call"):
                self.set_state("call_status_available", False)
            self.set_state("feedback_issue", "Unreadable event. Refresh the device to check its readings.")

    def _apply_notice(self, event, data):
        if event == "mute":
            self.set_state("muted", _bool(data.get("status")))
        elif event == "division-room":
            self._division(data)
        elif event == "call":
            self._call(data.get("status"))
        elif event == "usb":
            self._usb(data)
        else:
            self._channel_event(event, data)

    async def _event_list(self):
        self._offered = _event_keys(await self._ask(_EVENTS))
        names = [module + "." + event for module, event in sorted(self._offered)]
        self.set_state("supported_events", ", ".join(names))
        return names

    def _subscription(self, module, event):
        entry = {"module": module, "event": event}
        if event in _CHANNEL_EVENTS:
            return self._channel_subscription(entry, event)
        if event == "mute":
            entry["param"] = {"report_same_src": self._local}
        return entry

    def _channel_subscription(self, entry, event):
        names = [n for n in self._monitor if n in self._by_name] if self._monitor else list(self._by_name)
        if not names:
            return None
        if event == "channel-signal":
            if not self._interval:
                return None
            entry["param"] = {"freq": self._interval, "channel_signal": names}
        elif self._monitor:
            entry["param"] = {_CHANNEL_EVENTS[event]: names}
        return entry

    async def _subscribe_one(self, key, entry):
        self._requested.add(key)
        try:
            await self._ask(_SUB, {"notify-event": [entry]})
        except Refused:
            self._requested.discard(key)
            raise

    async def _unsubscribe(self):
        if self._requested:
            events = [{"module": m, "event": e} for m, e in sorted(self._requested)]
            await self._ask(_UNSUB, {"notify-event": events})
        self._watching = ()
        self._requested.clear()
        self._seen.clear()
        self._ports.clear()
        self._clear_meters()
        self.set_states(
            {
                "feedback_enabled": False,
                "feedback_issue": "",
                "requested_events": "",
                "received_events": "",
                "usb_ports": "",
                "usb_1": None,
                "usb_2": None,
            }
        )

    async def _subscribe(self):
        self._retry_events = False
        problems = []
        missing = set(self._monitor) - self._by_name.keys()
        if missing:
            problems.append("Missing channels: " + ", ".join(sorted(missing)))
        for key in sorted(self._offered):
            if self._model not in _EVENT_MODELS.get(key, ()):
                continue
            entry = self._subscription(*key)
            if not entry:
                continue
            try:
                await self._subscribe_one(key, entry)
            except Refused:
                self._retry_events = True
                problems.append("Could not subscribe to " + key[1] + ".")
        self._subscription_issue = " ".join(problems)
        self.set_states(
            {
                "feedback_enabled": bool(self._requested),
                "feedback_issue": self._subscription_issue,
                "requested_events": ", ".join(sorted(e for _, e in self._requested)),
            }
        )

    async def _feedback(self, enable):
        await self._unsubscribe()
        self._paused = not enable
        if enable:
            await self._check_feedback()
        return sorted(self._requested)

    async def _set_scalar(self, key, value):
        if key == "muted":
            await self._ask("audio set mute", {"status": _switch(value)})
            read = self._scalar
        else:
            await self._write_setting(key, value)
            read = self._read_setting
        for delay in (0, 0.25):
            if delay:
                await asyncio.sleep(delay)
            actual = await read(key)
            if actual == value:
                return actual
        raise Refused(f"The device did not confirm {key}. Check the current reading.")

    async def _write_setting(self, key, value):
        part = key.split("_")[0]
        if key == "led_enabled":
            await self._ask("system set led-preset enable", {"enable": _switch(value)})
        elif key.endswith("_color"):
            await self._ask("system set led-preset config", {"event": part, "color": value})
        else:
            await self._read_setting(key)
            await self._ask("audio set mic-area-config", {"acoustic_fence": {part: _switch(value)}})

    async def set_device_setting(self, key, value):
        _require(key in self.DRIVER_INFO["device_settings"], "Unsupported SkySound setting.")
        param = "color" if key.endswith("_color") else "enabled"
        await self.send_command(_SETTINGS[key], {param: value})
        return True

    async def _device_mute(self, op):
        target = op == "mute_on"
        if op == "toggle_mute":
            target = not await self._scalar("muted")
        return await self._set_scalar("muted", target)

    def _channel_name(self, params):
        channel = _integer(params.get("channel"), 0)
        _require(channel in self._by_name.values(), "Choose an available audio channel.")
        return self.get_child_state("channel", channel)["name"]

    async def _channel_command(self, op, params):
        name = self._channel_name(params)
        kind = op.split("_")[-1]
        if op.startswith("get_"):
            return (await self._audio(kind, [name]))[name]
        if kind not in _LIMITS:
            value = op == "mute_channel"
            if op == "toggle_channel_mute":
                value = not (await self._audio("mute", [name]))[name]
            return await self._write_array("mute", [{"name": name, "value": value}])
        adjust = op.startswith("adjust_")
        row = {
            "name": name,
            "mode": "adjust" if adjust else "assign",
            "value": params.get("delta" if adjust else "value"),
        }
        return await self._write_array(kind, [row])

    def _processor_change(self, kind, params):
        key = _text(params.get("block"))
        _require(key in self._blocks[kind], "Choose a reported processing block.")
        name, mode = self._blocks[kind][key]
        if kind == "noise":
            return {"name": name, "mode": mode, "level": params.get("level")}
        return {"name": name, "mode": mode, "bypass": params.get("bypassed")}

    def _normalize(self, kind, row):
        name = _text(row.get("name"))
        if kind in self._blocks:
            return self._block_change(kind, row, name)
        _require(name in self._by_name, "Choose a channel listed by the device.")
        if kind == "mute":
            return {"name": name, "value": _switch(row.get("value"))}
        mode = _one(row.get("mode", "assign"), ("adjust", "assign"))
        low, high = _LIMITS[kind]
        limits = (low, high) if mode == "assign" else (low - high, high - low)
        return {"name": name, "value": _integer(row.get("value"), *limits), "mode": mode}

    def _block_change(self, kind, row, name):
        mode = _one(row.get("mode", "ai" if kind == "bypass" else "traditional"), ("traditional", "ai"))
        _require(
            (name, mode) in self._blocks[kind].values(),
            "Choose a processing block and mode reported by the device.",
        )
        if kind == "noise":
            _require(mode != "ai" or self._model in _MICS, "AI levels require CM20 or CM50.")
            return {"name": name, "mode": mode, "level": _one(row.get("level"), _LEVELS)}
        _require(mode == "ai", "Bypass is available on AI blocks only.")
        return {"name": name, "mode": mode, "bypass": _switch(row.get("bypass"))}

    async def _expected_levels(self, kind, rows):
        targets = {}
        low, high = _LIMITS[kind]
        relative = [r["name"] for r in rows if r["mode"] == "adjust"]
        before = await self._audio(kind, relative) if relative else {}
        for row in rows:
            name, amount = row["name"], row["value"]
            target = min(high, max(low, amount + before.get(name, 0)))
            targets[name] = target
            # Adjust accepts a narrower range than the difference between
            # endpoints. Use an absolute assignment for out-of-range steps.
            if not low <= amount <= high:
                row.update(mode="assign", value=target)
        return targets

    async def _write_array(self, kind, source):
        rows = [self._normalize(kind, r) for r in source]
        _require(rows, "Include at least one change.")
        targets = (
            {self._address(kind, r): _read_value(kind, r) for r in rows}
            if kind not in _LIMITS
            else await self._expected_levels(kind, rows)
        )
        _require(len(targets) == len(rows), "Use one change per channel or processing block.")
        suffix, field = _ARRAYS[kind]
        await self._ask("audio set " + suffix, {field: rows})
        return await self._verify_array(kind, targets)

    def _address(self, kind, row):
        return (row["name"], row["mode"]) if kind in self._blocks else row["name"]

    async def _verify_array(self, kind, targets):
        names = None if kind in self._blocks else list(targets)
        for delay in (0, 0.25):
            if delay:
                await asyncio.sleep(delay)
            actual = await self._audio(kind, names)
            failed = [k for k, v in targets.items() if not self._matches(kind, actual.get(k), v)]
            if not failed:
                return [
                    {"name": k[0], "mode": k[1], "value": actual[k]}
                    if isinstance(k, tuple)
                    else {"name": k, "value": actual[k]}
                    for k in targets
                ]
        raise Refused(
            f"Check {kind} on {', '.join(map(str, failed))}. The readings did not confirm the change."
        )

    def _matches(self, kind, value, target):
        if kind == "volume" and value is not None:
            return abs(value - target) <= 1
        return target == value

    async def _recall(self, preset):
        await self._ask("audio set preset", {"preset_name": preset})
        await self._refresh(full=True)
        return "Preset request echoed. Check the resulting audio."

    async def _layout_or_preset(self, op, params):
        preset = None
        if op in ("recall_preset", "apply_room_preset"):
            preset = _text(params.get("preset"))
            await self._list_presets()
            _require(preset in self._presets, "Choose a preset listed by the device.")
        if op != "recall_preset":
            await self._set_layout(op, params)
        if preset:
            return await self._recall(preset)
        return self.get_state("room_layout")

    async def _set_layout(self, op, params):
        current = self._division(await self._ask(_ROOMS))
        groups = _target_layout(op, params, self._rooms)
        if current == groups:
            return
        payload = {"room_info": [{"room_id": group} for group in groups]}
        await self._ask("division-room set config", payload)
        for delay in (0, 0.3, 0.7):
            if delay:
                await asyncio.sleep(delay)
            if self._division(await self._ask(_ROOMS)) == groups:
                return
        raise Refused("AP08 did not confirm the layout. Check the rooms before recalling a preset.")

    async def _system(self, op, p):
        if op == "locate":
            await self._ask("system set locating-status", {"status": _switch(p.get("enabled"))})
            return "Location request echoed. Check the unit."
        if op == "factory_reset":
            data = await self._identity()
            _require(
                _text(p.get("serial_number")) == data.get("serialnumber"),
                "The serial number must match the connected device.",
            )
        await self._ask("system set status", {"status": "reset" if op == "factory_reset" else "reboot"})
        return "Request echoed. Check the device after the restart."

    async def _read_channels(self, issues=None):
        errors = []
        for kind in ("mute", "gain", "volume"):
            try:
                await self._audio(kind)
            except Refused as exc:
                errors.append(f"{kind} — {exc}")
        if issues is None:
            _require(not errors, " ".join(errors))
        else:
            issues.extend(errors)

    async def _reload_channels(self):
        names = await self._channels()
        if not self._paused:
            await self._feedback(True)
        await self._read_channels()
        return names

    async def _inventory(self, issues):
        reads = [self._channels, self._check_feedback] if self._model in _AUDIO else [self._check_feedback]
        for read in reads:
            try:
                await read()
            except Refused as exc:
                issues.append(str(exc))
        if self._model in _AUDIO:
            await self._read_channels(issues)

    async def _check_feedback(self):
        if self._paused:
            return
        await self._event_list()
        signature = (tuple(self._by_name), frozenset(self._offered))
        if self._watching == signature and not self._retry_events:
            # A fresh inventory clears old event errors. Keep any missing channel warning.
            self.set_state("feedback_issue", self._subscription_issue)
            return
        await self._unsubscribe()
        await self._subscribe()
        self._watching = signature
        if self._retry_events:
            raise Refused(self._subscription_issue)

    async def _refresh(self, full=False):
        operations = ["get_mute", "get_call_state", "get_layout", "get_lobes", "get_noise", "get_bypass"]
        operations = (
            ["get_network", "get_encryption", "get_presets"] if full else ["read_channels"]
        ) + operations
        operations.extend(
            _SETTINGS[key].replace("set_", "get_", 1) for key in self.DRIVER_INFO["device_settings"]
        )
        issues = []
        if full:
            await self._inventory(issues)
        commands = self.DRIVER_INFO["commands"]
        reads = [(op, {}) for op in operations if op in commands]
        if self._model == "AP08":
            reads.extend(
                ("get_gpio", {"mode": mode, "pins": ",".join(map(str, pins))})
                for mode, pins in self._pins.items()
            )
        for op, params in reads:
            try:
                await self._run(op, params)
            except Refused as exc:
                issues.append(f"{commands[op]['label']} — {exc}")
        detail = " ".join(issues)
        self.set_state("refresh_issue", detail)
        return detail

    async def _initial_sync(self):
        async with self._io:
            await self._refresh(full=True)

    async def refresh_children(self):
        await self._initial_sync()

    async def poll(self):
        async with self._io:
            self._ticks += 1
            await self._refresh(full=self._ticks % 4 == 0)

    async def _query(self, op, p):
        basic = {
            "get_info": self._identity,
            "get_channels": self._reload_channels,
            "read_channels": self._read_channels,
            "get_presets": self._list_presets,
            "get_network": self._network,
            "get_lobes": self._lobes,
            "get_events": self._event_list,
        }
        if op in basic:
            return await basic[op]()
        if op == "get_gpio":
            return await self._gpio(p)
        if op == "get_layout":
            return self._division(await self._ask(_ROOMS))
        if op in ("get_noise", "get_bypass"):
            values = await self._audio(op[4:])
            return [{"name": k[0], "mode": k[1], "value": v} for k, v in values.items()]
        key = self.DRIVER_INFO["commands"][op]["query_for"]
        if key in _SETTINGS:
            return await self._read_setting(key)
        return await self._scalar(key)

    async def _write(self, op, p):
        if op in ("mute_on", "mute_off", "toggle_mute"):
            return await self._device_mute(op)
        if op in ("set_noise", "set_bypass"):
            return await self._write_array(op[4:], [self._processor_change(op[4:], p)])
        if op.startswith("batch_"):
            rows = _records({"rows": _decode(p.get("changes"))}, "rows")
            return await self._write_array(op[6:], rows)
        if op in _SETTINGS.values():
            key = next(k for k, v in _SETTINGS.items() if v == op)
            value = _color(p.get("color")) if key.endswith("_color") else _bool(p.get("enabled"))
            return await self._set_scalar(key, value)
        if op in ("locate", "restart", "factory_reset"):
            return await self._system(op, p)
        return await self._layout_or_preset(op, p)

    async def _run(self, op, p):
        if op == "refresh":
            detail = await self._refresh(full=True)
            _require(not detail, detail)
            return None
        if op in ("pause_feedback", "resume_feedback"):
            return await self._feedback(op == "resume_feedback")
        if "channel" in self.DRIVER_INFO["commands"][op].get("params", {}):
            return await self._channel_command(op, p)
        if op == "read_selected":
            return await self._selected(p)
        if op.startswith("get_") or op == "read_channels":
            return await self._query(op, p)
        return await self._write(op, p)

    async def send_command(self, command, params=None):
        async with self._io:
            try:
                _require(
                    command in self.DRIVER_INFO["commands"],
                    f"Command unavailable on {self._model}. Check the selected device.",
                )
                result = await self._run(command, params or {})
            except Refused as exc:
                self.set_state("last_error", str(exc))
                raise
            self.set_state("last_error", "")
            return result

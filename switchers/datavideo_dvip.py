"""Datavideo production switchers. The processor assigns a pair of TCP
connections. Keep the field-rate exchange running during command requests.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import socket
import struct
from contextlib import suppress
from typing import ClassVar

from openavc.drivers.base import (
    BaseDriver,
    CommandParamError,
    CommandPartialError,
    CommandRefusedError,
    ConnectionFaultError,
)

_INPUTS = {"SE-3200": 12, "HS-3200": 12, "SE-1200MU": 6, "SE-650": 4}
_MODEL_REQUEST = b"\x00\x12\x81\x41GET_MODEL_NAME"
_EMPTY = struct.pack("<II", 8, 0)
_OK = struct.pack("<II", 8, 1)
_TIMEOUT = 3
_LOST = (
    "The switcher did not confirm the change. Check the live picture and switcher settings before trying again."
)
_INVALID = "The switcher returned an unexpected packet. Check the controller ports and switcher model."
_ENGINE = {
    "me_transition": 0,
    "dsk_transition": 5,
    "ftb_transition": 10,
    "auto": 0,
    "cut": 0,
    "fade_to_black": 10,
}
_MEMORY = {"recall_memory": 1, "store_memory": 2, "delete_memory": 3}
_STILL = {"load_still": 1, "store_still": 2, "grab_still": 3, "delete_still": 4}


def _check(ok, detail):
    if not ok:
        raise CommandParamError(detail)


def _valid(ok):
    if not ok:
        raise ConnectionError(_INVALID)


def _reported_model(packet):
    if len(packet) != 20 or packet[:4] != b"\x00\x14\x81\x41":
        return None
    name = packet[4:].rstrip(b"\x00")
    if not re.fullmatch(rb"[ -~]+", name) or not name.strip():
        return None
    model = re.sub(r"^(SE|HS)[ _-]?", r"\1-", name.decode("ascii").upper())
    # The SE-3200 processor is also designated SE-3200MU.
    return "SE-3200" if model == "SE-3200MU" else model


def _sources(count):
    return {0: "Black", **{i: f"Input {i}" for i in range(1, count + 1)}, 17: "Matte"}


def _menus(count):
    buses = _sources(count)
    styles = ["Mix", "Wipe", "Clip"]
    if count == 4:
        return {"program": buses, "style": dict(enumerate(styles))}
    buses.update({19: "Still 1", 20: "Still 2"})
    feeds = {
        18: "Flex Source",
        19: "Still 1",
        20: "Still 2",
        21: "Program",
        22: "Preview",
        23: "Program with DSK 1",
        24: "Preview with DSK 1",
    }
    tile = {0: "Black", 17: "Matte", **feeds}
    if count == 12:
        buses.update({18: "Pattern", 21: "Flex Source"})
        keys = buses
        styles.append("DVE")
        outputs = {**_sources(count), **feeds}
        audio = ["External", "Audio follow video", *(f"Input {i}" for i in range(1, 13))]
    else:
        keys = {**_sources(4), 18: "Flex Source", 19: "Still 1", 20: "Still 2"}
        outputs = dict(enumerate([feeds[i] for i in range(21, 25)] + ["Multiview"]))
        audio = ["Audio follow video", *(f"Input {i}" for i in range(1, 5))]
    return {
        "program": buses,
        "style": dict(enumerate(styles)),
        "key": keys,
        "output": outputs,
        "tile": tile,
        "audio": dict(enumerate(audio)),
    }


def _block(section, start, names, child=("", 0)):
    """Reserve positions even when hardware leaves holes in a block."""
    return {
        (section << 16) | (start + i): (*child, name) for i, name in enumerate(names.split()) if name != "_"
    }


def _keyers(large):
    registers = {}
    common = "on_air source split opacity lift gain mode _ selection fill matte_hue matte_saturation matte_luma"
    effects = "chroma chroma_hue _ chroma_luma chroma_angle chroma_gain chroma_lift chroma_acceptance chroma_suppression _ _ chroma_background"
    mask = "mask_left mask_right mask_top mask_bottom mask"
    for i in range(4 if large else 2):
        registers.update(_block(2, 19 + i * 30, f"{common} {effects} {mask}", ("key", i + 1)))
        registers.update(_block(2, (140 if large else 80) + i, "next", ("key", i + 1)))
    for i in range(2):
        registers.update(_block(2, (153 if large else 91) + 18 * i, f"{common} {mask}", ("dsk", i + 1)))
        registers.update(_block(2, (189 if large else 127) + i, "next", ("dsk", i + 1)))
    return registers


def _routing(count):
    registers = {}
    for i in range(count):
        first = i << 4
        registers.update(_block(3, first, "black chroma white valid", ("input", i + 1)))
        registers.update(_block(3, first + (6 if count == 12 else 5), "mode frame remap", ("input", i + 1)))
        registers.update(_block(0, (10 if count == 12 else 7) + i, "tally", ("input", i + 1)))
        if count == 12:
            registers.update(_block(3, first + 11, "audio_gain delay audio_remap", ("input", i + 1)))
    registers.update(_outputs(count))
    return registers


def _outputs(count):
    registers = {}
    for group, base, length in (("tile", 5, 2), ("hdmi", 15, 3 if count == 12 else 1)):
        for i in range(length):
            registers.update(_block(5, base + i, "source", (group, i + 1)))
    if count == 6:
        registers.update(_block(5, 16, "multi_output"))
        registers.update(_block(6, 1, "audio_pair"))
        registers.update(_block(2, 90, "key_priority"))
        return registers
    registers.update(_studio_outputs())
    return registers


def _studio_outputs():
    registers = {}
    for i in range(4):
        registers.update(_block(5, i, "source", ("aux", i + 1)))
        for section, group in ((256, "pip"), (512, "flex")):
            registers.update(_block(2, section + 37 * i, "enabled x y z _ width height scale", (group, i + 1)))
    for i in range(2):
        registers.update(_block(5, 18 + i, "source", ("sdi", i + 1)))
    return registers


def _layout(count):
    large = count == 12
    registers = _block(
        2, 145 if large else 83, "transition_preview reverse alternating program preview transition_type"
    )
    registers.update(_block(2, 139 if large else 79, "background"))
    registers.update(_block(2, 1, "t_bar"))
    if count == 4:
        return registers
    registers.update(
        _block(
            2,
            0,
            "wipe_pattern _ wipe_x wipe_y wipe_rotation wipe_softness _ _ wipe_width wipe_border wipe_border_hue wipe_border_saturation wipe_border_luma",
        )
    )
    registers.update(
        _block(
            2,
            191 if large else 129,
            "dsk_level matte_hue matte_saturation matte_luma ftb_enabled fade_direction fade_level",
        )
    )
    registers.update(_block(5, 9, "transparent_labels"))
    registers.update(_block(6, 0, "audio_source _ audio_mode"))
    registers.update(_block(8, 0, "memory_slot _ memory_state memory_result"))
    registers.update(_block(10, 0, "still_slot still_buffer _ still_state still_result"))
    for i, engine in enumerate(("me", "dsk", "ftb")):
        registers.update(
            _block(
                7, 5 * i + 1, " ".join(engine + "_" + n for n in ("repeat", "state", "duration", "direction"))
            )
        )
    return {**registers, **_routing(count), **_keyers(large)}


def _choices(menus, key, spec, large):
    group, prop = key
    menu = {
        "program": "program",
        "preview": "program",
        "transition_type": "style",
        "audio_source": "audio",
        "multi_output": "output",
    }
    if prop in menu:
        return menus[menu[prop]]
    if prop in ("source", "split"):
        return menus[{"key": "key", "dsk": "key", "tile": "tile"}.get(group, "output")]
    if prop == "audio_mode":
        return dict(enumerate(["Off", "On"] if large else ["Off", "Digital", "Analog", "Test"]))
    values = spec.get("values", [])
    if (group, prop) == ("key", "mode") and not large:
        values = values[:2]
    return dict(enumerate(values))


def _number(raw, spec):
    try:
        value = float(raw)
    except (ValueError, TypeError, OverflowError):
        raise CommandParamError("Enter a number for " + spec["label"] + ".") from None
    low, high = spec["min"], spec["max"]
    _check(
        not isinstance(raw, bool) and low <= value <= high, f"Choose {spec['label']} between {low} and {high}."
    )
    if spec["type"] == "integer":
        _check(value.is_integer(), "Enter a whole number for " + spec["label"] + ".")
        return int(value)
    return value


def _boolean(value):
    word = str(value).lower()
    _check(word in ("true", "false", "1", "0", "on", "off"), "Choose on or off.")
    return int(word in ("true", "1", "on"))


def _code(value, choices):
    for n, name in choices.items():
        if name.casefold() == str(value).strip().casefold():
            return n
    raise CommandParamError("Choose one of the available values: " + ", ".join(choices.values()) + ".")


def _decode(word, spec, choices):
    if choices:
        return choices.get(word, f"Unknown ({word})")
    if spec["type"] == "number":
        value = struct.unpack("<f", struct.pack("<I", word))[0]
        _valid(math.isfinite(value))
        return round(value, 5)
    if spec["type"] == "boolean":
        _valid(word in (0, 1))
        return bool(word)
    return word


def _word(value):
    return struct.unpack("<I", struct.pack("<f", value))[0] if isinstance(value, float) else value


def _frame(op, *words):
    return struct.pack(f"<{len(words) + 2}I", 8 + 4 * len(words), op, *words)


def _write(changes, op=1):
    return _frame(op, *(v for address, value in changes.items() for v in (address, _word(value))))


async def _receive(reader):
    header = await reader.readexactly(8)
    length = struct.unpack_from("<I", header)[0]
    _valid(8 <= length <= 1048576 and length % 8 == 0)
    return header + await reader.readexactly(length - 8)


def _read_values(packet, requested):
    _valid(packet[4:8] == _OK[4:])
    result = {}
    for address, value in struct.iter_unpack("<II", packet[8:]):
        if not address and not value:
            continue
        _valid(address in requested and address not in result)
        result[address] = value
    _valid(set(requested) == result.keys())
    return result


def _pair(packet, local):
    _valid(len(packet) == 8)
    answer = struct.unpack_from("<I", packet, 4)[0]
    if answer == 0xAA55FFFF:
        raise ConnectionError("All four controller connections are busy. Close an unused control session.")
    port = answer & 65535
    local = local and 1024 <= port < 65535
    _valid(answer >> 16 == 0xAA55 and port % 2 == 1 and (local or 5001 <= port <= 5007))
    return port


async def _close(writer):
    if writer:
        writer.close()
        with suppress(OSError, TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), 1)


class DatavideoDvipDriver(BaseDriver):
    DRIVER_INFO: ClassVar[dict] = {
        "id": "datavideo_dvip",
        "name": "Datavideo DVIP Switchers",
        "manufacturer": "Datavideo",
        "category": "switcher",
        "author": "OpenAVC",
        "version": "1.1.0",
        "min_platform_version": "0.37.1",
        "transport": "tcp",
        "ports": [5009],
        "protocols": ["DVIP"],
        "verified": False,
        "simulated": True,
        "source_url": "https://datavideo.com/global/protocol/46/datavideo-se-3200-ethernet-control-protocol",
        "tags": ["production-switcher", "dvip", "sdi", "hdmi", "program", "preview", "tally", "broadcast"],
        "description": "Switch live video on Datavideo SE-650, SE-1200MU, SE-3200 and HS-3200 mixers. Select "
        "Program and Preview, cut, run transitions and follow panel changes. The SE-1200MU and "
        "both 3200 models also offer keys, audio, output routing, memories and stills.",
        "compatible_models": [
            {
                "manufacturer": "Datavideo",
                "models": ["SE-3200", "HS-3200"],
                "confidence": "untested",
                "notes": "12 inputs, four upstream keys, two downstream keys, picture in picture, "
                "Flex Source and four auxiliary outputs. Connect to the switcher "
                "processor.",
            },
            {
                "manufacturer": "Datavideo",
                "models": ["SE-1200MU"],
                "confidence": "untested",
                "notes": "Six Program and Preview inputs, two upstream and two downstream keys. "
                "Key and embedded audio sources use inputs 1–4.",
            },
            {
                "manufacturer": "Datavideo",
                "models": ["SE-650"],
                "confidence": "untested",
                "notes": "Four inputs, black and matte. Use Program, Preview, Cut, Auto, "
                "transition type, preview, background, reverse, alternating direction and "
                "T-bar. Advanced controls require the SE-1200MU or a 3200 model.",
            },
        ],
        "discovery": {
            "manufacturer_alias": ["Datavideo", "Datavideo Technologies"],
            "hostname": ["(?i)^(?:SE[-_]?(?:650|1200MU|3200)|HS[-_]?3200)(?:\\.|$)"],
            "udp_probe": {
                "port": 5002,
                "send_hex": "000b80004554485f524551",
                "expect_regex": "(?i)^\\x00\\x30\\x80\\x00[\\x00\\x01]((?:SE[-_ "
                "]?(?:650|1200MU|3200)|HS[-_ ]?3200))\\x00",
                "extract_manufacturer": "Datavideo",
                "extract": {
                    "model": {
                        "regex": "(?i)^\\x00\\x30\\x80\\x00[\\x00\\x01]((?:SE[-_ "
                        "]?(?:650|1200MU|3200)|HS[-_ ]?3200))\\x00",
                        "group": 1,
                    }
                },
            },
        },
        "help": {
            "overview": "Choose Preview to line up a source off air. Cut switches immediately. Auto runs a "
            "timed transition. The switcher sends changes from its panel to OpenAVC. Program "
            "goes live immediately. Check the transition layers before taking a shot.",
            "setup": "1. Connect the switcher processor and OpenAVC to the same control network. Use the "
            "processor’s address and leave Switcher model on Automatic. Allow UDP 5002 for model detection.\n"
            "2. Leave TCP port 5009 selected. Allow TCP 5001–5009. OpenAVC asks for a free pair so "
            "a hardware panel can stay connected. Only use a fixed command port (5002, 5004, 5006 "
            "or 5008) for a dedicated pair.\n"
            "3. Check Preview and panel changes off air before switching Program. The SE-650 "
            "supports the basic switching controls only.",
            "connection": "If Discovery misses a renamed switcher, enter its IP address. "
            "If you replace the switcher, choose Automatic again. If all controller "
            "pairs are in use, close an unused control session. A model mismatch can put the "
            "wrong source on air. Check the selected model and reconnect. After a lost reply, "
            "check the actual switcher before repeating a command.",
        },
        "default_config": {"host": "", "port": 5009, "model": "Automatic", "poll_interval": 0},
        "config_schema": {
            "host": {"type": "string", "label": "Switcher address", "required": True},
            "port": {
                "type": "integer",
                "label": "Controller request port",
                "default": 5009,
                "min": 1,
                "max": 65535,
                "help": "Use 5009 to request a free pair. A fixed even command port needs its "
                "matching real-time port.",
            },
            "model": {
                "type": "enum",
                "label": "Switcher model",
                "default": "Automatic",
                "values": ["Automatic", "SE-3200", "HS-3200", "SE-1200MU", "SE-650"],
                "learned_from": "detected_model",
                "help": "Automatic asks the processor for its model and saves a confirmed match. "
                "Without a reply, OpenAVC uses the 3200 controls or the four shared compact inputs. "
                "Select SE-1200MU manually in that case to use inputs 5 and 6 and advanced controls.",
            },
            "poll_interval": {
                "type": "integer",
                "label": "Additional bus refresh (s)",
                "default": 0,
                "min": 0,
                "help": "Leave at 0 for live updates and automatic connection checks.",
            },
        },
        "quick_actions": ["set_preview", "set_transition_type", "cut", "auto", "refresh"],
        "commands": {
            "set_preview": {
                "label": "Set Preview",
                "params": {
                    "source": {
                        "type": "string",
                        "label": "Preview",
                        "options_state": "program_options",
                        "required": True,
                    }
                },
                "help": "Choose the source to see on Preview before taking it live.",
                "sets": {"preview": "{source}"},
            },
            "set_program": {
                "label": "Set Program",
                "params": {
                    "source": {
                        "type": "string",
                        "label": "Program",
                        "options_state": "program_options",
                        "required": True,
                    }
                },
                "help": "Send the source directly to Program. This changes the live output immediately.",
                "sets": {"program": "{source}"},
            },
            "cut": {
                "label": "Cut",
                "params": {},
                "help": "Take the selected transition layers immediately. With Background selected "
                "this swaps Program and Preview.",
            },
            "auto": {
                "label": "Auto",
                "params": {},
                "help": "Run the selected transition at the current rate. Watch Program and Preview "
                "for the result.",
            },
            "refresh": {
                "label": "Refresh buses",
                "params": {},
                "help": "Read Program, Preview and transition type without changing the output.",
            },
            "set_transition_type": {
                "label": "Set Transition type",
                "params": {
                    "value": {
                        "type": "string",
                        "label": "Transition type",
                        "options_state": "style_options",
                        "required": True,
                    }
                },
                "help": "Choose Mix or Wipe. Clip and DVE depend on the switcher and loaded effects.",
                "sets": {"transition_type": "{value}"},
            },
            "set_background": {
                "label": "Set background transition",
                "params": {"value": {"type": "boolean", "label": "Background transition", "required": True}},
                "help": "Include the background in the next transition.",
                "sets": {"background": "{value}"},
            },
            "set_transition_preview": {
                "label": "Set transition preview",
                "params": {"value": {"type": "boolean", "label": "Transition preview", "required": True}},
                "help": "Rehearse the transition on the preview monitor.",
                "sets": {"transition_preview": "{value}"},
            },
            "set_reverse": {
                "label": "Set reverse",
                "params": {"value": {"type": "boolean", "label": "Reverse", "required": True}},
                "help": "Reverse the direction of the transition effect.",
                "sets": {"reverse": "{value}"},
            },
            "set_alternating": {
                "label": "Set alternating direction",
                "params": {"value": {"type": "boolean", "label": "Alternating direction", "required": True}},
                "help": "Reverse direction after each transition.",
                "sets": {"alternating": "{value}"},
            },
            "set_t_bar": {
                "label": "Set T-bar position",
                "params": {
                    "value": {
                        "type": "number",
                        "label": "T-bar position",
                        "min": 0,
                        "max": 100,
                        "required": True,
                    }
                },
                "help": "Move the transition manually from 0 to 100%. At 100% the shot changes "
                "and the bar resets.",
                "sets": {"t_bar": "{value}"},
            },
            "fade_to_black": {
                "label": "Fade to black",
                "params": {},
                "help": "Enable the fade and run it at the fade rate. Check fade direction "
                "and level before use.",
            },
            "set_me_duration": {
                "label": "Set main duration",
                "params": {
                    "value": {
                        "type": "integer",
                        "label": "Main duration",
                        "min": 1,
                        "max": 65535,
                        "required": True,
                    }
                },
                "help": "Set the duration in video frames.",
                "sets": {"me_duration": "{value}"},
            },
            "set_me_repeat": {
                "label": "Set main repeat",
                "params": {
                    "value": {
                        "type": "enum",
                        "label": "Main repeat",
                        "values": ["One shot", "Loop", "Ping pong"],
                        "required": True,
                    }
                },
                "help": "Choose whether the transition stops or repeats.",
                "sets": {"me_repeat": "{value}"},
            },
            "set_me_direction": {
                "label": "Set main direction",
                "params": {
                    "value": {
                        "type": "enum",
                        "label": "Main direction",
                        "values": ["Forward", "Reverse"],
                        "required": True,
                    }
                },
                "help": "Choose the direction of the transition engine.",
                "sets": {"me_direction": "{value}"},
            },
            "me_transition": {
                "label": "Control main transition",
                "params": {
                    "action": {
                        "type": "enum",
                        "label": "Action",
                        "values": [
                            "Stop",
                            "Run",
                            "Pause",
                            "Continue",
                            "Go to start",
                            "Go to end",
                            "Restart",
                            "Stop and clear",
                        ],
                        "required": True,
                    }
                },
                "help": "Control a transition already set up on the switcher. Go to end "
                "completes it immediately.",
            },
            "set_dsk_duration": {
                "label": "Set downstream key duration",
                "params": {
                    "value": {
                        "type": "integer",
                        "label": "Downstream key duration",
                        "min": 1,
                        "max": 65535,
                        "required": True,
                    }
                },
                "help": "Set the duration in video frames.",
                "sets": {"dsk_duration": "{value}"},
            },
            "set_dsk_repeat": {
                "label": "Set downstream key repeat",
                "params": {
                    "value": {
                        "type": "enum",
                        "label": "Downstream key repeat",
                        "values": ["One shot", "Loop", "Ping pong"],
                        "required": True,
                    }
                },
                "help": "Choose whether the transition stops or repeats.",
                "sets": {"dsk_repeat": "{value}"},
            },
            "set_dsk_direction": {
                "label": "Set downstream key direction",
                "params": {
                    "value": {
                        "type": "enum",
                        "label": "Downstream key direction",
                        "values": ["Forward", "Reverse"],
                        "required": True,
                    }
                },
                "help": "Choose the direction of the transition engine.",
                "sets": {"dsk_direction": "{value}"},
            },
            "dsk_transition": {
                "label": "Control downstream key transition",
                "params": {
                    "action": {
                        "type": "enum",
                        "label": "Action",
                        "values": [
                            "Stop",
                            "Run",
                            "Pause",
                            "Continue",
                            "Go to start",
                            "Go to end",
                            "Restart",
                            "Stop and clear",
                        ],
                        "required": True,
                    }
                },
                "help": "Control a transition already set up on the switcher. Go to end "
                "completes it immediately.",
            },
            "set_ftb_duration": {
                "label": "Set fade to black duration",
                "params": {
                    "value": {
                        "type": "integer",
                        "label": "Fade to black duration",
                        "min": 1,
                        "max": 65535,
                        "required": True,
                    }
                },
                "help": "Set the duration in video frames.",
                "sets": {"ftb_duration": "{value}"},
            },
            "set_ftb_repeat": {
                "label": "Set fade to black repeat",
                "params": {
                    "value": {
                        "type": "enum",
                        "label": "Fade to black repeat",
                        "values": ["One shot", "Loop", "Ping pong"],
                        "required": True,
                    }
                },
                "help": "Choose whether the transition stops or repeats.",
                "sets": {"ftb_repeat": "{value}"},
            },
            "set_ftb_direction": {
                "label": "Set fade to black direction",
                "params": {
                    "value": {
                        "type": "enum",
                        "label": "Fade to black direction",
                        "values": ["Forward", "Reverse"],
                        "required": True,
                    }
                },
                "help": "Choose the direction of the transition engine.",
                "sets": {"ftb_direction": "{value}"},
            },
            "ftb_transition": {
                "label": "Control fade to black transition",
                "params": {
                    "action": {
                        "type": "enum",
                        "label": "Action",
                        "values": [
                            "Stop",
                            "Run",
                            "Pause",
                            "Continue",
                            "Go to start",
                            "Go to end",
                            "Restart",
                            "Stop and clear",
                        ],
                        "required": True,
                    }
                },
                "help": "Control a transition already set up on the switcher. Go to end "
                "completes it immediately.",
            },
            "set_ftb_enabled": {
                "label": "Set fade to black enabled",
                "params": {"value": {"type": "boolean", "label": "Fade to black enabled", "required": True}},
                "help": "Adjust fade to black enabled.",
                "sets": {"ftb_enabled": "{value}"},
            },
            "set_fade_direction": {
                "label": "Set fade direction",
                "params": {
                    "value": {
                        "type": "enum",
                        "label": "Fade direction",
                        "values": ["Down to black", "Up from black"],
                        "required": True,
                    }
                },
                "help": "Adjust fade direction.",
                "sets": {"fade_direction": "{value}"},
            },
            "set_pattern": {
                "label": "Set transition pattern",
                "params": {
                    "value": {"type": "integer", "label": "Wipe pattern", "min": 1, "max": 32, "required": True}
                },
                "help": "Choose a wipe pattern by number from 1 to 32.",
                "sets": {"wipe_pattern": "{value}"},
            },
            "set_pattern_x": {
                "label": "Set pattern horizontal position",
                "params": {
                    "value": {
                        "type": "number",
                        "label": "Wipe horizontal position",
                        "min": -1,
                        "max": 1,
                        "required": True,
                    }
                },
                "help": "Adjust the wipe horizontal position. Applies to circle and ellipse patterns 29–31.",
                "sets": {"wipe_x": "{value}"},
            },
            "set_pattern_y": {
                "label": "Set pattern vertical position",
                "params": {
                    "value": {
                        "type": "number",
                        "label": "Wipe vertical position",
                        "min": -1,
                        "max": 1,
                        "required": True,
                    }
                },
                "help": "Adjust the wipe vertical position. Applies to circle and ellipse patterns 29–31.",
                "sets": {"wipe_y": "{value}"},
            },
            "set_pattern_rotation": {
                "label": "Set pattern rotation",
                "params": {
                    "value": {
                        "type": "number",
                        "label": "Wipe rotation",
                        "min": -16,
                        "max": 16,
                        "required": True,
                    }
                },
                "help": "Adjust the wipe rotation. Applies to circle and ellipse patterns 29–31.",
                "sets": {"wipe_rotation": "{value}"},
            },
            "set_pattern_softness": {
                "label": "Set pattern softness",
                "params": {
                    "value": {
                        "type": "number",
                        "label": "Wipe softness",
                        "min": 0,
                        "max": 100,
                        "required": True,
                    }
                },
                "help": "Adjust the wipe softness.",
                "sets": {"wipe_softness": "{value}"},
            },
            "set_pattern_width": {
                "label": "Set pattern border width",
                "params": {
                    "value": {
                        "type": "number",
                        "label": "Wipe border width",
                        "min": 0,
                        "max": 100,
                        "required": True,
                    }
                },
                "help": "Adjust the wipe border width.",
                "sets": {"wipe_width": "{value}"},
            },
            "set_pattern_border": {
                "label": "Set pattern border",
                "params": {"value": {"type": "boolean", "label": "Wipe border", "required": True}},
                "help": "Adjust the wipe border.",
                "sets": {"wipe_border": "{value}"},
            },
            "set_pattern_border_hue": {
                "label": "Set pattern border hue",
                "params": {
                    "value": {
                        "type": "number",
                        "label": "Wipe border hue",
                        "min": 0,
                        "max": 360,
                        "required": True,
                    }
                },
                "help": "Adjust the wipe border hue.",
                "sets": {"wipe_border_hue": "{value}"},
            },
            "set_pattern_border_saturation": {
                "label": "Set pattern border saturation",
                "params": {
                    "value": {
                        "type": "number",
                        "label": "Wipe border saturation",
                        "min": 0,
                        "max": 100,
                        "required": True,
                    }
                },
                "help": "Adjust the wipe border saturation.",
                "sets": {"wipe_border_saturation": "{value}"},
            },
            "set_pattern_border_luma": {
                "label": "Set pattern border luma",
                "params": {
                    "value": {
                        "type": "number",
                        "label": "Wipe border luma",
                        "min": 0,
                        "max": 100,
                        "required": True,
                    }
                },
                "help": "Adjust the wipe border luma.",
                "sets": {"wipe_border_luma": "{value}"},
            },
            "set_matte_hue": {
                "label": "Set bus matte hue",
                "params": {
                    "value": {
                        "type": "number",
                        "label": "Bus matte hue",
                        "min": 0,
                        "max": 360,
                        "required": True,
                    }
                },
                "help": "Adjust bus matte hue.",
                "sets": {"matte_hue": "{value}"},
            },
            "set_matte_saturation": {
                "label": "Set bus matte saturation",
                "params": {
                    "value": {
                        "type": "number",
                        "label": "Bus matte saturation",
                        "min": 0,
                        "max": 100,
                        "required": True,
                    }
                },
                "help": "Adjust bus matte saturation.",
                "sets": {"matte_saturation": "{value}"},
            },
            "set_matte_luma": {
                "label": "Set bus matte luma",
                "params": {
                    "value": {
                        "type": "number",
                        "label": "Bus matte luma",
                        "min": 0,
                        "max": 100,
                        "required": True,
                    }
                },
                "help": "Adjust bus matte luma.",
                "sets": {"matte_luma": "{value}"},
            },
            "set_key_on_air": {
                "label": "Set key on air",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "boolean", "label": "On air", "required": True},
                },
                "help": "Show or hide this layer immediately on Program.",
            },
            "set_key_source": {
                "label": "Set key source",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "source": {
                        "type": "string",
                        "label": "Source",
                        "options_state": "key_options",
                        "required": True,
                    },
                },
                "help": "In Split mode the key signal controls transparency and the split "
                "fill supplies the picture.",
            },
            "set_key_split": {
                "label": "Set key split fill",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "source": {
                        "type": "string",
                        "label": "Split fill",
                        "options_state": "key_options",
                        "required": True,
                    },
                },
                "help": "In Split mode the key signal controls transparency and the split "
                "fill supplies the picture.",
            },
            "set_key_opacity": {
                "label": "Set key opacity",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "number", "label": "Opacity", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust key opacity.",
            },
            "set_key_lift": {
                "label": "Set key lift",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "number", "label": "Lift", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust key lift.",
            },
            "set_key_gain": {
                "label": "Set key gain",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "number", "label": "Gain", "min": 0, "max": 16, "required": True},
                },
                "help": "Adjust key gain.",
            },
            "set_key_selection": {
                "label": "Set key source mode",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {
                        "type": "enum",
                        "label": "Source mode",
                        "values": ["Self", "Split", "Picture in picture"],
                        "required": True,
                    },
                },
                "help": "Adjust key source mode.",
            },
            "set_key_fill": {
                "label": "Set key fill mode",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {
                        "type": "enum",
                        "label": "Fill mode",
                        "values": ["Video", "Matte"],
                        "required": True,
                    },
                },
                "help": "Adjust key fill mode.",
            },
            "set_key_next": {
                "label": "Set key include in transition",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "boolean", "label": "Include in transition", "required": True},
                },
                "help": "Include this layer in the next main transition.",
            },
            "set_key_mask": {
                "label": "Set key mask",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "boolean", "label": "Mask", "required": True},
                },
                "help": "Adjust key mask.",
            },
            "set_key_mask_left": {
                "label": "Set key mask left",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "number", "label": "Mask left", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust key mask left.",
            },
            "set_key_mask_right": {
                "label": "Set key mask right",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "number", "label": "Mask right", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust key mask right.",
            },
            "set_key_mask_top": {
                "label": "Set key mask top",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "number", "label": "Mask top", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust key mask top.",
            },
            "set_key_mask_bottom": {
                "label": "Set key mask bottom",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "number", "label": "Mask bottom", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust key mask bottom.",
            },
            "set_key_matte_hue": {
                "label": "Set key matte hue",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "number", "label": "Matte hue", "min": 0, "max": 360, "required": True},
                },
                "help": "Adjust key matte hue.",
            },
            "set_key_matte_saturation": {
                "label": "Set key matte saturation",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {
                        "type": "number",
                        "label": "Matte saturation",
                        "min": 0,
                        "max": 100,
                        "required": True,
                    },
                },
                "help": "Adjust key matte saturation.",
            },
            "set_key_matte_luma": {
                "label": "Set key matte luma",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "number", "label": "Matte luma", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust key matte luma.",
            },
            "set_dsk_on_air": {
                "label": "Set downstream key on air",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "value": {"type": "boolean", "label": "On air", "required": True},
                },
                "help": "Show or hide this layer immediately on Program.",
            },
            "set_dsk_source": {
                "label": "Set downstream key source",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "source": {
                        "type": "string",
                        "label": "Source",
                        "options_state": "key_options",
                        "required": True,
                    },
                },
                "help": "In Split mode the key signal controls transparency and the split "
                "fill supplies the picture.",
            },
            "set_dsk_split": {
                "label": "Set downstream key split fill",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "source": {
                        "type": "string",
                        "label": "Split fill",
                        "options_state": "key_options",
                        "required": True,
                    },
                },
                "help": "In Split mode the key signal controls transparency and the split "
                "fill supplies the picture.",
            },
            "set_dsk_opacity": {
                "label": "Set downstream key opacity",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Opacity", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust downstream key opacity.",
            },
            "set_dsk_lift": {
                "label": "Set downstream key lift",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Lift", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust downstream key lift.",
            },
            "set_dsk_gain": {
                "label": "Set downstream key gain",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Gain", "min": 0, "max": 16, "required": True},
                },
                "help": "Adjust downstream key gain.",
            },
            "set_dsk_selection": {
                "label": "Set downstream key source mode",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "value": {
                        "type": "enum",
                        "label": "Source mode",
                        "values": ["Self", "Split", "Picture in picture"],
                        "required": True,
                    },
                },
                "help": "Adjust downstream key source mode.",
            },
            "set_dsk_fill": {
                "label": "Set downstream key fill mode",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "value": {
                        "type": "enum",
                        "label": "Fill mode",
                        "values": ["Video", "Matte"],
                        "required": True,
                    },
                },
                "help": "Adjust downstream key fill mode.",
            },
            "set_dsk_next": {
                "label": "Set downstream key include in transition",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "value": {"type": "boolean", "label": "Include in transition", "required": True},
                },
                "help": "Include this layer in the next downstream key transition.",
            },
            "set_dsk_mask": {
                "label": "Set downstream key mask",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "value": {"type": "boolean", "label": "Mask", "required": True},
                },
                "help": "Adjust downstream key mask.",
            },
            "set_dsk_mask_left": {
                "label": "Set downstream key mask left",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Mask left", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust downstream key mask left.",
            },
            "set_dsk_mask_right": {
                "label": "Set downstream key mask right",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Mask right", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust downstream key mask right.",
            },
            "set_dsk_mask_top": {
                "label": "Set downstream key mask top",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Mask top", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust downstream key mask top.",
            },
            "set_dsk_mask_bottom": {
                "label": "Set downstream key mask bottom",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Mask bottom", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust downstream key mask bottom.",
            },
            "set_dsk_matte_hue": {
                "label": "Set downstream key matte hue",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Matte hue", "min": 0, "max": 360, "required": True},
                },
                "help": "Adjust downstream key matte hue.",
            },
            "set_dsk_matte_saturation": {
                "label": "Set downstream key matte saturation",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "value": {
                        "type": "number",
                        "label": "Matte saturation",
                        "min": 0,
                        "max": 100,
                        "required": True,
                    },
                },
                "help": "Adjust downstream key matte saturation.",
            },
            "set_dsk_matte_luma": {
                "label": "Set downstream key matte luma",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Matte luma", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust downstream key matte luma.",
            },
            "set_key_mode": {
                "label": "Set key mode",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {
                        "type": "enum",
                        "label": "Mode",
                        "values": ["Luma", "Linear", "Chroma", "Full"],
                        "required": True,
                    },
                },
                "help": "Chroma and Full apply to the 3200 models.",
            },
            "set_dsk_mode": {
                "label": "Set downstream key mode",
                "params": {
                    "dsk": {
                        "type": "child_id",
                        "child_type": "dsk",
                        "label": "Downstream key",
                        "required": True,
                    },
                    "value": {"type": "enum", "label": "Mode", "values": ["Luma", "Linear"], "required": True},
                },
                "help": "Adjust downstream key mode.",
            },
            "set_key_chroma_hue": {
                "label": "Set key chroma hue",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "number", "label": "Chroma hue", "min": 0, "max": 360, "required": True},
                },
                "help": "Adjust key chroma hue.",
            },
            "set_key_chroma_luma": {
                "label": "Set key chroma luma",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "number", "label": "Chroma luma", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust key chroma luma.",
            },
            "set_key_chroma_angle": {
                "label": "Set key chroma key angle",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {
                        "type": "number",
                        "label": "Chroma key angle",
                        "min": 0,
                        "max": 180,
                        "required": True,
                    },
                },
                "help": "Adjust key chroma key angle.",
            },
            "set_key_chroma_gain": {
                "label": "Set key chroma gain",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "number", "label": "Chroma gain", "min": 0, "max": 16, "required": True},
                },
                "help": "Adjust key chroma gain.",
            },
            "set_key_chroma_lift": {
                "label": "Set key chroma lift",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "number", "label": "Chroma lift", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust key chroma lift.",
            },
            "set_key_chroma_acceptance": {
                "label": "Set key chroma acceptance angle",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {
                        "type": "number",
                        "label": "Chroma acceptance angle",
                        "min": 0,
                        "max": 180,
                        "required": True,
                    },
                },
                "help": "Adjust key chroma acceptance angle.",
            },
            "set_key_chroma_suppression": {
                "label": "Set key chroma suppression",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {
                        "type": "number",
                        "label": "Chroma suppression",
                        "min": 0,
                        "max": 100,
                        "required": True,
                    },
                },
                "help": "Adjust key chroma suppression.",
            },
            "set_key_chroma_background": {
                "label": "Set key chroma background suppression",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "boolean", "label": "Chroma background suppression", "required": True},
                },
                "help": "Adjust key chroma background suppression.",
            },
            "set_key_chroma": {
                "label": "Set key chroma enabled",
                "params": {
                    "key": {"type": "child_id", "child_type": "key", "label": "Key", "required": True},
                    "value": {"type": "boolean", "label": "Chroma enabled", "required": True},
                },
                "help": "Enable the chroma keyer on the SE-1200MU. The 3200 uses Key mode.",
            },
            "set_pip_enabled": {
                "label": "Set picture-in-picture window enabled",
                "params": {
                    "pip": {
                        "type": "child_id",
                        "child_type": "pip",
                        "label": "Picture-in-picture window",
                        "required": True,
                    },
                    "value": {"type": "boolean", "label": "Enabled", "required": True},
                },
                "help": "On a 3200, 0 centers a position and 1 gives full size. "
                "Available on SE-3200 and HS-3200.",
            },
            "set_pip_x": {
                "label": "Set picture-in-picture window horizontal position",
                "params": {
                    "pip": {
                        "type": "child_id",
                        "child_type": "pip",
                        "label": "Picture-in-picture window",
                        "required": True,
                    },
                    "value": {
                        "type": "number",
                        "label": "Horizontal position",
                        "min": -16,
                        "max": 16,
                        "required": True,
                    },
                },
                "help": "On a 3200, 0 centers a position and 1 gives full size. Available on "
                "SE-3200 and HS-3200.",
            },
            "set_pip_y": {
                "label": "Set picture-in-picture window vertical position",
                "params": {
                    "pip": {
                        "type": "child_id",
                        "child_type": "pip",
                        "label": "Picture-in-picture window",
                        "required": True,
                    },
                    "value": {
                        "type": "number",
                        "label": "Vertical position",
                        "min": -16,
                        "max": 16,
                        "required": True,
                    },
                },
                "help": "On a 3200, 0 centers a position and 1 gives full size. Available on "
                "SE-3200 and HS-3200.",
            },
            "set_pip_z": {
                "label": "Set picture-in-picture window depth",
                "params": {
                    "pip": {
                        "type": "child_id",
                        "child_type": "pip",
                        "label": "Picture-in-picture window",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Depth", "min": -16, "max": 16, "required": True},
                },
                "help": "On a 3200, 0 centers a position and 1 gives full size. Available on "
                "SE-3200 and HS-3200.",
            },
            "set_pip_width": {
                "label": "Set picture-in-picture window width",
                "params": {
                    "pip": {
                        "type": "child_id",
                        "child_type": "pip",
                        "label": "Picture-in-picture window",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Width", "min": 0, "max": 16, "required": True},
                },
                "help": "On a 3200, 0 centers a position and 1 gives full size. Available "
                "on SE-3200 and HS-3200.",
            },
            "set_pip_height": {
                "label": "Set picture-in-picture window height",
                "params": {
                    "pip": {
                        "type": "child_id",
                        "child_type": "pip",
                        "label": "Picture-in-picture window",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Height", "min": 0, "max": 16, "required": True},
                },
                "help": "On a 3200, 0 centers a position and 1 gives full size. Available "
                "on SE-3200 and HS-3200.",
            },
            "set_pip_scale": {
                "label": "Set picture-in-picture window scale",
                "params": {
                    "pip": {
                        "type": "child_id",
                        "child_type": "pip",
                        "label": "Picture-in-picture window",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Scale", "min": 0, "max": 16, "required": True},
                },
                "help": "On a 3200, 0 centers a position and 1 gives full size. Available "
                "on SE-3200 and HS-3200.",
            },
            "set_flex_enabled": {
                "label": "Set flex Source window enabled",
                "params": {
                    "flex": {
                        "type": "child_id",
                        "child_type": "flex",
                        "label": "Flex Source window",
                        "required": True,
                    },
                    "value": {"type": "boolean", "label": "Enabled", "required": True},
                },
                "help": "On a 3200, 0 centers a position and 1 gives full size. "
                "Available on SE-3200 and HS-3200.",
            },
            "set_flex_x": {
                "label": "Set flex Source window horizontal position",
                "params": {
                    "flex": {
                        "type": "child_id",
                        "child_type": "flex",
                        "label": "Flex Source window",
                        "required": True,
                    },
                    "value": {
                        "type": "number",
                        "label": "Horizontal position",
                        "min": -16,
                        "max": 16,
                        "required": True,
                    },
                },
                "help": "On a 3200, 0 centers a position and 1 gives full size. Available on "
                "SE-3200 and HS-3200.",
            },
            "set_flex_y": {
                "label": "Set flex Source window vertical position",
                "params": {
                    "flex": {
                        "type": "child_id",
                        "child_type": "flex",
                        "label": "Flex Source window",
                        "required": True,
                    },
                    "value": {
                        "type": "number",
                        "label": "Vertical position",
                        "min": -16,
                        "max": 16,
                        "required": True,
                    },
                },
                "help": "On a 3200, 0 centers a position and 1 gives full size. Available on "
                "SE-3200 and HS-3200.",
            },
            "set_flex_z": {
                "label": "Set flex Source window depth",
                "params": {
                    "flex": {
                        "type": "child_id",
                        "child_type": "flex",
                        "label": "Flex Source window",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Depth", "min": -16, "max": 16, "required": True},
                },
                "help": "On a 3200, 0 centers a position and 1 gives full size. Available on "
                "SE-3200 and HS-3200.",
            },
            "set_flex_width": {
                "label": "Set flex Source window width",
                "params": {
                    "flex": {
                        "type": "child_id",
                        "child_type": "flex",
                        "label": "Flex Source window",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Width", "min": 0, "max": 16, "required": True},
                },
                "help": "On a 3200, 0 centers a position and 1 gives full size. Available "
                "on SE-3200 and HS-3200.",
            },
            "set_flex_height": {
                "label": "Set flex Source window height",
                "params": {
                    "flex": {
                        "type": "child_id",
                        "child_type": "flex",
                        "label": "Flex Source window",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Height", "min": 0, "max": 16, "required": True},
                },
                "help": "On a 3200, 0 centers a position and 1 gives full size. "
                "Available on SE-3200 and HS-3200.",
            },
            "set_flex_scale": {
                "label": "Set flex Source window scale",
                "params": {
                    "flex": {
                        "type": "child_id",
                        "child_type": "flex",
                        "label": "Flex Source window",
                        "required": True,
                    },
                    "value": {"type": "number", "label": "Scale", "min": 0, "max": 16, "required": True},
                },
                "help": "On a 3200, 0 centers a position and 1 gives full size. Available "
                "on SE-3200 and HS-3200.",
            },
            "set_input_mode": {
                "label": "Set input picture",
                "params": {
                    "input": {"type": "child_id", "child_type": "input", "label": "Input", "required": True},
                    "value": {
                        "type": "enum",
                        "label": "Picture",
                        "values": ["Live", "Freeze", "Still", "Clip"],
                        "required": True,
                    },
                },
                "help": "Return to Live to release a frozen image. Still and Clip use content already loaded.",
            },
            "set_input_frame": {
                "label": "Set input interlaced input",
                "params": {
                    "input": {"type": "child_id", "child_type": "input", "label": "Input", "required": True},
                    "value": {
                        "type": "enum",
                        "label": "Interlaced input",
                        "values": ["Frame", "Field"],
                        "required": True,
                    },
                },
                "help": "Adjust input interlaced input.",
            },
            "set_input_remap": {
                "label": "Set input crosspoint",
                "params": {
                    "input": {"type": "child_id", "child_type": "input", "label": "Input", "required": True},
                    "value": {"type": "integer", "label": "Crosspoint", "min": 0, "max": 12, "required": True},
                },
                "help": "Assign a crosspoint from 1 to 6 on the SE-1200MU or 1 to 12 on "
                "a 3200. Choose 0 to disconnect.",
            },
            "set_input_black": {
                "label": "Set input black level",
                "params": {
                    "input": {"type": "child_id", "child_type": "input", "label": "Input", "required": True},
                    "value": {"type": "number", "label": "Black level", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust input black level.",
            },
            "set_input_chroma": {
                "label": "Set input chroma gain",
                "params": {
                    "input": {"type": "child_id", "child_type": "input", "label": "Input", "required": True},
                    "value": {"type": "number", "label": "Chroma gain", "min": 0, "max": 16, "required": True},
                },
                "help": "Adjust input chroma gain.",
            },
            "set_input_white": {
                "label": "Set input white clip",
                "params": {
                    "input": {"type": "child_id", "child_type": "input", "label": "Input", "required": True},
                    "value": {"type": "number", "label": "White clip", "min": 0, "max": 100, "required": True},
                },
                "help": "Adjust input white clip.",
            },
            "set_input_audio_gain": {
                "label": "Set input audio gain (db)",
                "params": {
                    "input": {"type": "child_id", "child_type": "input", "label": "Input", "required": True},
                    "value": {
                        "type": "number",
                        "label": "Audio gain (dB)",
                        "min": -60,
                        "max": 24,
                        "required": True,
                    },
                },
                "help": "Adjust input audio gain (db). Available on SE-3200 and HS-3200.",
            },
            "set_input_delay": {
                "label": "Set input audio delay (ms)",
                "params": {
                    "input": {"type": "child_id", "child_type": "input", "label": "Input", "required": True},
                    "value": {
                        "type": "integer",
                        "label": "Audio delay (ms)",
                        "min": 0,
                        "max": 340,
                        "required": True,
                    },
                },
                "help": "Adjust input audio delay (ms). Available on SE-3200 and HS-3200.",
            },
            "set_input_audio_remap": {
                "label": "Set input audio source number",
                "params": {
                    "input": {"type": "child_id", "child_type": "input", "label": "Input", "required": True},
                    "value": {
                        "type": "integer",
                        "label": "Audio source number",
                        "min": 0,
                        "max": 12,
                        "required": True,
                    },
                },
                "help": "Adjust input audio source number. Available on SE-3200 and HS-3200.",
            },
            "set_tile_source": {
                "label": "Set multiview tile source",
                "params": {
                    "tile": {
                        "type": "child_id",
                        "child_type": "tile",
                        "label": "Multiview tile",
                        "required": True,
                    },
                    "source": {
                        "type": "string",
                        "label": "Source",
                        "options_state": "tile_options",
                        "required": True,
                    },
                },
                "help": "Adjust multiview tile source.",
            },
            "set_aux_source": {
                "label": "Set auxiliary output source",
                "params": {
                    "aux": {
                        "type": "child_id",
                        "child_type": "aux",
                        "label": "Auxiliary output",
                        "required": True,
                    },
                    "source": {
                        "type": "string",
                        "label": "Source",
                        "options_state": "output_options",
                        "required": True,
                    },
                },
                "help": "Adjust auxiliary output source. Available on SE-3200 and HS-3200.",
            },
            "set_hdmi_source": {
                "label": "Set HDMI output source",
                "params": {
                    "hdmi": {
                        "type": "child_id",
                        "child_type": "hdmi",
                        "label": "HDMI output",
                        "required": True,
                    },
                    "source": {
                        "type": "string",
                        "label": "Source",
                        "options_state": "output_options",
                        "required": True,
                    },
                },
                "help": "Adjust hdmi output source.",
            },
            "set_sdi_source": {
                "label": "Set SDI output source",
                "params": {
                    "sdi": {"type": "child_id", "child_type": "sdi", "label": "SDI output", "required": True},
                    "source": {
                        "type": "string",
                        "label": "Source",
                        "options_state": "output_options",
                        "required": True,
                    },
                },
                "help": "Adjust sdi output source. Available on SE-3200 and HS-3200.",
            },
            "set_transparent_labels": {
                "label": "Set transparent multiview labels",
                "params": {
                    "value": {"type": "boolean", "label": "Transparent multiview labels", "required": True}
                },
                "help": "Show the image behind the multiview labels.",
                "sets": {"transparent_labels": "{value}"},
            },
            "set_multi_output": {
                "label": "Set Multi output",
                "params": {
                    "source": {
                        "type": "string",
                        "label": "Multi output",
                        "options_state": "output_options",
                        "required": True,
                    }
                },
                "help": "Choose the SE-1200MU Multi 1 output.",
                "sets": {"multi_output": "{source}"},
            },
            "set_audio_source": {
                "label": "Set Audio source",
                "params": {
                    "source": {
                        "type": "string",
                        "label": "Audio source",
                        "options_state": "audio_options",
                        "required": True,
                    }
                },
                "help": "Select the Program audio source. Audio follow video tracks the picture.",
                "sets": {"audio_source": "{source}"},
            },
            "set_audio_mode": {
                "label": "Set audio mode",
                "params": {
                    "value": {
                        "type": "enum",
                        "label": "Audio mode",
                        "values": ["Off", "On", "Digital", "Analog", "Test"],
                        "required": True,
                    }
                },
                "help": "Choose Off or On on a 3200. On the SE-1200MU choose Off, Digital, Analog or Test.",
                "sets": {"audio_mode": "{value}"},
            },
            "set_audio_pair": {
                "label": "Set analog channel pair",
                "params": {
                    "value": {
                        "type": "enum",
                        "label": "Analog channel pair",
                        "values": [
                            "1 and 2",
                            "3 and 4",
                            "5 and 6",
                            "7 and 8",
                            "9 and 10",
                            "11 and 12",
                            "13 and 14",
                            "15 and 16",
                        ],
                        "required": True,
                    }
                },
                "help": "Select the channels to send to the analog output on the SE-1200MU.",
                "sets": {"audio_pair": "{value}"},
            },
            "set_key_priority": {
                "label": "Set key priority",
                "params": {
                    "value": {
                        "type": "enum",
                        "label": "Key priority",
                        "values": ["Key 2 on top", "Key 1 on top"],
                        "required": True,
                    }
                },
                "help": "Choose which key appears on top on the SE-1200MU.",
                "sets": {"key_priority": "{value}"},
            },
            "recall_memory": {
                "label": "Recall memory",
                "params": {
                    "slot": {"type": "integer", "label": "User memory", "min": 0, "max": 999, "required": True}
                },
                "help": "Recall a user memory. This can change the live picture and output routing.",
            },
            "store_memory": {
                "label": "Store memory",
                "params": {
                    "slot": {"type": "integer", "label": "User memory", "min": 0, "max": 999, "required": True}
                },
                "help": "Save the current switcher settings. Slot 0 loads on startup.",
                "confirm": "Store this memory and replace anything in this slot?",
            },
            "delete_memory": {
                "label": "Delete memory",
                "params": {
                    "slot": {"type": "integer", "label": "User memory", "min": 0, "max": 999, "required": True}
                },
                "help": "Remove the selected memory from storage.",
                "confirm": "Permanently delete this memory from the switcher?",
            },
            "load_still": {
                "label": "Load still",
                "params": {
                    "slot": {
                        "type": "integer",
                        "label": "Still number",
                        "min": 0,
                        "max": 100,
                        "required": True,
                    },
                    "buffer": {
                        "type": "integer",
                        "label": "Still buffer",
                        "min": 0,
                        "max": 7,
                        "required": True,
                    },
                },
                "help": "Load a stored image into a still buffer. A buffer in use can change the live picture.",
            },
            "store_still": {
                "label": "Store still",
                "params": {
                    "slot": {
                        "type": "integer",
                        "label": "Still number",
                        "min": 0,
                        "max": 100,
                        "required": True,
                    },
                    "buffer": {
                        "type": "integer",
                        "label": "Still buffer",
                        "min": 0,
                        "max": 7,
                        "required": True,
                    },
                },
                "help": "Save a still buffer to the selected still slot.",
                "confirm": "Store this still and replace anything in this slot?",
            },
            "grab_still": {
                "label": "Grab still",
                "params": {
                    "buffer": {"type": "integer", "label": "Still buffer", "min": 0, "max": 7, "required": True}
                },
                "help": "Capture Program into a still buffer.",
                "confirm": "Replace the still buffer with the current Program picture?",
            },
            "delete_still": {
                "label": "Delete still",
                "params": {
                    "slot": {"type": "integer", "label": "Still number", "min": 0, "max": 100, "required": True}
                },
                "help": "Remove the selected still from storage.",
                "confirm": "Permanently delete this still from the switcher?",
            },
        },
        "state_variables": {
            "detected_model": {"type": "string", "label": "Reported switcher model"},
            "profile": {"type": "string", "label": "Active switcher profile"},
            "program_options": {"type": "string", "label": "Program and Preview choices"},
            "key_options": {"type": "string", "label": "Key source choices"},
            "output_options": {"type": "string", "label": "Output choices"},
            "tile_options": {"type": "string", "label": "Multiview choices"},
            "audio_options": {"type": "string", "label": "Audio choices"},
            "style_options": {"type": "string", "label": "Transition choices"},
            "last_error": {"type": "string", "label": "Last command issue"},
            "live_feedback": {"type": "boolean", "label": "Receiving switcher updates"},
            "command_port": {"type": "integer", "label": "Active command port"},
            "preview": {"type": "string", "label": "Preview"},
            "program": {"type": "string", "label": "Program"},
            "transition_type": {"type": "string", "label": "Transition type"},
            "background": {"type": "boolean", "label": "Background transition"},
            "transition_preview": {"type": "boolean", "label": "Transition preview"},
            "reverse": {"type": "boolean", "label": "Reverse"},
            "alternating": {"type": "boolean", "label": "Alternating direction"},
            "t_bar": {"type": "number", "label": "T-bar position", "min": 0, "max": 100},
            "me_duration": {"type": "integer", "label": "Main duration", "min": 1, "max": 65535},
            "me_repeat": {"type": "enum", "label": "Main repeat", "values": ["One shot", "Loop", "Ping pong"]},
            "me_direction": {"type": "enum", "label": "Main direction", "values": ["Forward", "Reverse"]},
            "me_state": {
                "type": "enum",
                "label": "Main transition",
                "values": ["Stopped", "At start", "Running", "At end", "Paused"],
            },
            "dsk_duration": {"type": "integer", "label": "Downstream key duration", "min": 1, "max": 65535},
            "dsk_repeat": {
                "type": "enum",
                "label": "Downstream key repeat",
                "values": ["One shot", "Loop", "Ping pong"],
            },
            "dsk_direction": {
                "type": "enum",
                "label": "Downstream key direction",
                "values": ["Forward", "Reverse"],
            },
            "dsk_state": {
                "type": "enum",
                "label": "Downstream key transition",
                "values": ["Stopped", "At start", "Running", "At end", "Paused"],
            },
            "ftb_duration": {"type": "integer", "label": "Fade to black duration", "min": 1, "max": 65535},
            "ftb_repeat": {
                "type": "enum",
                "label": "Fade to black repeat",
                "values": ["One shot", "Loop", "Ping pong"],
            },
            "ftb_direction": {
                "type": "enum",
                "label": "Fade to black direction",
                "values": ["Forward", "Reverse"],
            },
            "ftb_state": {
                "type": "enum",
                "label": "Fade to black transition",
                "values": ["Stopped", "At start", "Running", "At end", "Paused"],
            },
            "ftb_enabled": {"type": "boolean", "label": "Fade to black enabled"},
            "fade_direction": {
                "type": "enum",
                "label": "Fade direction",
                "values": ["Down to black", "Up from black"],
            },
            "fade_level": {"type": "number", "label": "Fade level", "min": 0, "max": 100},
            "dsk_level": {"type": "number", "label": "Downstream transition level", "min": 0, "max": 100},
            "wipe_pattern": {"type": "integer", "label": "Wipe pattern", "min": 1, "max": 32},
            "wipe_x": {"type": "number", "label": "Wipe horizontal position", "min": -1, "max": 1},
            "wipe_y": {"type": "number", "label": "Wipe vertical position", "min": -1, "max": 1},
            "wipe_rotation": {"type": "number", "label": "Wipe rotation", "min": -16, "max": 16},
            "wipe_softness": {"type": "number", "label": "Wipe softness", "min": 0, "max": 100},
            "wipe_width": {"type": "number", "label": "Wipe border width", "min": 0, "max": 100},
            "wipe_border": {"type": "boolean", "label": "Wipe border"},
            "wipe_border_hue": {"type": "number", "label": "Wipe border hue", "min": 0, "max": 360},
            "wipe_border_saturation": {
                "type": "number",
                "label": "Wipe border saturation",
                "min": 0,
                "max": 100,
            },
            "wipe_border_luma": {"type": "number", "label": "Wipe border luma", "min": 0, "max": 100},
            "matte_hue": {"type": "number", "label": "Bus matte hue", "min": 0, "max": 360},
            "matte_saturation": {"type": "number", "label": "Bus matte saturation", "min": 0, "max": 100},
            "matte_luma": {"type": "number", "label": "Bus matte luma", "min": 0, "max": 100},
            "transparent_labels": {"type": "boolean", "label": "Transparent multiview labels"},
            "multi_output": {"type": "string", "label": "Multi output"},
            "audio_source": {"type": "string", "label": "Audio source"},
            "audio_mode": {
                "type": "enum",
                "label": "Audio mode",
                "values": ["Off", "On", "Digital", "Analog", "Test"],
            },
            "audio_pair": {
                "type": "enum",
                "label": "Analog channel pair",
                "values": [
                    "1 and 2",
                    "3 and 4",
                    "5 and 6",
                    "7 and 8",
                    "9 and 10",
                    "11 and 12",
                    "13 and 14",
                    "15 and 16",
                ],
            },
            "key_priority": {
                "type": "enum",
                "label": "Key priority",
                "values": ["Key 2 on top", "Key 1 on top"],
            },
            "memory_slot": {"type": "integer", "label": "Selected memory"},
            "memory_result": {
                "type": "enum",
                "label": "Last memory result",
                "values": ["OK", "Failed", "Not found", "Illegal command", "Illegal value"],
            },
            "memory_state": {"type": "enum", "label": "Memory status", "values": ["Ready", "Busy", "Error"]},
            "still_slot": {"type": "integer", "label": "Selected still"},
            "still_result": {
                "type": "enum",
                "label": "Last still result",
                "values": ["OK", "Failed", "Not found", "Illegal command", "Illegal value"],
            },
            "still_state": {"type": "enum", "label": "Still status", "values": ["Ready", "Busy", "Error"]},
            "still_buffer": {"type": "integer", "label": "Selected still buffer"},
        },
        "child_entity_types": {
            "input": {
                "label": "Input",
                "label_plural": "Inputs",
                "id_format": {"type": "integer", "min": 1, "max": 12},
                "summary_fields": ["valid", "mode", "tally"],
                "state_variables": {
                    "valid": {"type": "boolean", "label": "Signal present"},
                    "tally": {"type": "integer", "label": "Tally code"},
                    "mode": {"type": "enum", "label": "Picture", "values": ["Live", "Freeze", "Still", "Clip"]},
                    "frame": {"type": "enum", "label": "Interlaced input", "values": ["Frame", "Field"]},
                    "remap": {"type": "integer", "label": "Crosspoint", "min": 0, "max": 12},
                    "black": {"type": "number", "label": "Black level", "min": 0, "max": 100},
                    "chroma": {"type": "number", "label": "Chroma gain", "min": 0, "max": 16},
                    "white": {"type": "number", "label": "White clip", "min": 0, "max": 100},
                    "audio_gain": {"type": "number", "label": "Audio gain (dB)", "min": -60, "max": 24},
                    "delay": {"type": "integer", "label": "Audio delay (ms)", "min": 0, "max": 340},
                    "audio_remap": {"type": "integer", "label": "Audio source number", "min": 0, "max": 12},
                },
            },
            "key": {
                "label": "Key",
                "label_plural": "Keys",
                "id_format": {"type": "integer", "min": 1, "max": 4},
                "summary_fields": ["on_air", "source"],
                "state_variables": {
                    "on_air": {"type": "boolean", "label": "On air"},
                    "source": {"type": "string", "label": "Source"},
                    "split": {"type": "string", "label": "Split fill"},
                    "opacity": {"type": "number", "label": "Opacity", "min": 0, "max": 100},
                    "lift": {"type": "number", "label": "Lift", "min": 0, "max": 100},
                    "gain": {"type": "number", "label": "Gain", "min": 0, "max": 16},
                    "selection": {
                        "type": "enum",
                        "label": "Source mode",
                        "values": ["Self", "Split", "Picture in picture"],
                    },
                    "fill": {"type": "enum", "label": "Fill mode", "values": ["Video", "Matte"]},
                    "next": {"type": "boolean", "label": "Include in transition"},
                    "mask": {"type": "boolean", "label": "Mask"},
                    "mask_left": {"type": "number", "label": "Mask left", "min": 0, "max": 100},
                    "mask_right": {"type": "number", "label": "Mask right", "min": 0, "max": 100},
                    "mask_top": {"type": "number", "label": "Mask top", "min": 0, "max": 100},
                    "mask_bottom": {"type": "number", "label": "Mask bottom", "min": 0, "max": 100},
                    "matte_hue": {"type": "number", "label": "Matte hue", "min": 0, "max": 360},
                    "matte_saturation": {"type": "number", "label": "Matte saturation", "min": 0, "max": 100},
                    "matte_luma": {"type": "number", "label": "Matte luma", "min": 0, "max": 100},
                    "mode": {"type": "enum", "label": "Mode", "values": ["Luma", "Linear", "Chroma", "Full"]},
                    "chroma_hue": {"type": "number", "label": "Chroma hue", "min": 0, "max": 360},
                    "chroma_luma": {"type": "number", "label": "Chroma luma", "min": 0, "max": 100},
                    "chroma_angle": {"type": "number", "label": "Chroma key angle", "min": 0, "max": 180},
                    "chroma_gain": {"type": "number", "label": "Chroma gain", "min": 0, "max": 16},
                    "chroma_lift": {"type": "number", "label": "Chroma lift", "min": 0, "max": 100},
                    "chroma_acceptance": {
                        "type": "number",
                        "label": "Chroma acceptance angle",
                        "min": 0,
                        "max": 180,
                    },
                    "chroma_suppression": {
                        "type": "number",
                        "label": "Chroma suppression",
                        "min": 0,
                        "max": 100,
                    },
                    "chroma_background": {"type": "boolean", "label": "Chroma background suppression"},
                    "chroma": {"type": "boolean", "label": "Chroma enabled"},
                },
            },
            "dsk": {
                "label": "Downstream key",
                "label_plural": "Downstream keys",
                "id_format": {"type": "integer", "min": 1, "max": 2},
                "summary_fields": ["on_air", "source"],
                "state_variables": {
                    "on_air": {"type": "boolean", "label": "On air"},
                    "source": {"type": "string", "label": "Source"},
                    "split": {"type": "string", "label": "Split fill"},
                    "opacity": {"type": "number", "label": "Opacity", "min": 0, "max": 100},
                    "lift": {"type": "number", "label": "Lift", "min": 0, "max": 100},
                    "gain": {"type": "number", "label": "Gain", "min": 0, "max": 16},
                    "selection": {
                        "type": "enum",
                        "label": "Source mode",
                        "values": ["Self", "Split", "Picture in picture"],
                    },
                    "fill": {"type": "enum", "label": "Fill mode", "values": ["Video", "Matte"]},
                    "next": {"type": "boolean", "label": "Include in transition"},
                    "mask": {"type": "boolean", "label": "Mask"},
                    "mask_left": {"type": "number", "label": "Mask left", "min": 0, "max": 100},
                    "mask_right": {"type": "number", "label": "Mask right", "min": 0, "max": 100},
                    "mask_top": {"type": "number", "label": "Mask top", "min": 0, "max": 100},
                    "mask_bottom": {"type": "number", "label": "Mask bottom", "min": 0, "max": 100},
                    "matte_hue": {"type": "number", "label": "Matte hue", "min": 0, "max": 360},
                    "matte_saturation": {"type": "number", "label": "Matte saturation", "min": 0, "max": 100},
                    "matte_luma": {"type": "number", "label": "Matte luma", "min": 0, "max": 100},
                    "mode": {"type": "enum", "label": "Mode", "values": ["Luma", "Linear"]},
                },
            },
            "pip": {
                "label": "Picture-in-picture window",
                "label_plural": "Picture-in-picture windows",
                "id_format": {"type": "integer", "min": 1, "max": 4},
                "summary_fields": ["enabled", "x", "y"],
                "state_variables": {
                    "enabled": {"type": "boolean", "label": "Enabled"},
                    "x": {"type": "number", "label": "Horizontal position", "min": -16, "max": 16},
                    "y": {"type": "number", "label": "Vertical position", "min": -16, "max": 16},
                    "z": {"type": "number", "label": "Depth", "min": -16, "max": 16},
                    "width": {"type": "number", "label": "Width", "min": 0, "max": 16},
                    "height": {"type": "number", "label": "Height", "min": 0, "max": 16},
                    "scale": {"type": "number", "label": "Scale", "min": 0, "max": 16},
                },
            },
            "flex": {
                "label": "Flex Source window",
                "label_plural": "Flex Source windows",
                "id_format": {"type": "integer", "min": 1, "max": 4},
                "summary_fields": ["enabled", "x", "y"],
                "state_variables": {
                    "enabled": {"type": "boolean", "label": "Enabled"},
                    "x": {"type": "number", "label": "Horizontal position", "min": -16, "max": 16},
                    "y": {"type": "number", "label": "Vertical position", "min": -16, "max": 16},
                    "z": {"type": "number", "label": "Depth", "min": -16, "max": 16},
                    "width": {"type": "number", "label": "Width", "min": 0, "max": 16},
                    "height": {"type": "number", "label": "Height", "min": 0, "max": 16},
                    "scale": {"type": "number", "label": "Scale", "min": 0, "max": 16},
                },
            },
            "aux": {
                "label": "Auxiliary output",
                "label_plural": "Auxiliary outputs",
                "id_format": {"type": "integer", "min": 1, "max": 4},
                "summary_fields": ["source"],
                "state_variables": {"source": {"type": "string", "label": "Source"}},
            },
            "hdmi": {
                "label": "HDMI output",
                "label_plural": "HDMI outputs",
                "id_format": {"type": "integer", "min": 1, "max": 3},
                "summary_fields": ["source"],
                "state_variables": {"source": {"type": "string", "label": "Source"}},
            },
            "sdi": {
                "label": "SDI output",
                "label_plural": "SDI outputs",
                "id_format": {"type": "integer", "min": 1, "max": 2},
                "summary_fields": ["source"],
                "state_variables": {"source": {"type": "string", "label": "Source"}},
            },
            "tile": {
                "label": "Multiview tile",
                "label_plural": "Multiview tiles",
                "id_format": {"type": "integer", "min": 1, "max": 2},
                "summary_fields": ["source"],
                "state_variables": {"source": {"type": "string", "label": "Source"}},
            },
        },
    }

    def __init__(self, device_id, config, state, events):
        super().__init__(device_id, {**self.DRIVER_INFO["default_config"], **config}, state, events)
        self._lock = asyncio.Lock()
        self._reader_task = self._cmd = self._rt = None
        self._pending = None
        self._raw = {}
        self._changed = asyncio.Event()
        self._writing = False
        self._model = self.config["model"]

    def _configure(self, initial):
        # Without an exact model, expose only the shared compact controls.
        large = 0x200C3 in initial or 0x200AB in initial
        self._count = _INPUTS.get(self._model, 12 if large else 4)
        self._bus = 0x20094 if self._count == 12 else 0x20056
        self._menus = _menus(self._count)
        self._check_profile(initial, large)
        self._fields = _layout(self._count)
        self._addresses = {key: addr for addr, key in self._fields.items()}
        self._specs = {addr: self._spec(*key) for addr, key in self._fields.items()}

    def _spec(self, group, index, prop):
        info = self.DRIVER_INFO["child_entity_types"][group] if group else self.DRIVER_INFO
        spec = info["state_variables"][prop]
        return spec, _choices(self._menus, (group, prop), spec, self._count == 12)

    def _register(self):
        children = {(g, i) for g, i, p in self._fields.values() if g}
        for group in self.DRIVER_INFO["child_entity_types"]:
            for index in self.list_children(group):
                if (group, index) not in children:
                    self.deregister_child(group, index)
        for group, index in sorted(children):
            self.register_child(group, index)
        options = {
            key + "_options": json.dumps([{"value": v, "label": v} for v in self._menus.get(key, {}).values()])
            for key in ("program", "style", "key", "output", "tile", "audio")
        }
        family = "3200 series" if self._count == 12 else "Compact (shared controls)"
        profile = family if self._model == "Automatic" else self._model
        self.set_states({**options, "profile": profile, "command_port": self._port + 1, "last_error": ""})

    def _apply(self, values):
        main = {}
        targets = {}
        self._raw.update(values)
        for addr in self._specs.keys() & values.keys():
            group, index, prop = self._fields[addr]
            dest = targets.setdefault((group, index), {}) if group else main
            dest[prop] = _decode(values[addr], *self._specs[addr])
        if main:
            self.set_states(main)
        if targets:
            self.set_children_state_batch([(g, i, props) for (g, i), props in targets.items()])
        self._changed.set()

    async def _open(self, port):
        source = self.local_address(self._host)
        link = await asyncio.open_connection(self._host, port, local_addr=(source, 0) if source else None)
        # Keep allocation, model lookup and both control sockets on the same processor.
        self._host = link[1].get_extra_info("peername")[0]
        return link

    async def _exchange(self, connection, frame):
        reader, writer = connection
        writer.write(frame)
        self.record_traffic("tx", frame)
        await writer.drain()
        packet = await _receive(reader)
        self.record_traffic("rx", packet)
        return packet

    def _local_controller(self):
        return self.config["host"] == "127.0.0.1" and int(self.config["port"]) != 5009

    async def _allocate(self):
        port = int(self.config["port"])
        local = self._local_controller()
        if not local and port in (5002, 5004, 5006, 5008):
            return port - 1
        if port != 5009 and not local:
            raise ConnectionFaultError(
                "Use TCP 5009 or a dedicated even command port from 5002 to 5008.", code="invalid_config"
            )
        connection = await self._open(port)
        try:
            packet = await self._exchange(connection, _frame(0x55AA0001))
            return _pair(packet, local)
        finally:
            await _close(connection[1])

    async def _create_transport(self, transport_type):
        self._model = self.config["model"]
        if self._model != "Automatic" and self._model not in _INPUTS:
            raise ConnectionFaultError("Select a supported Datavideo switcher model.", code="invalid_config")

    async def _ask_model(self, sock):
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(sock, _MODEL_REQUEST)
        self.record_traffic("tx", _MODEL_REQUEST)
        for _ in range(8):
            packet = await loop.sock_recv(sock, 21)
            self.record_traffic("rx", packet)
            model = _reported_model(packet)
            if model:
                return model
        return None

    async def _query_model(self):
        # Follow the command socket's peer and local interface, even with a hostname.
        writer = self._cmd[1]
        peer = writer.get_extra_info("peername")
        if len(peer) != 2:
            return None
        port = int(self.config["port"]) if self._local_controller() else 5002
        target = self.udp_redirect or (peer[0], port)
        with suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            sock.bind((writer.get_extra_info("sockname")[0], 0))
            await asyncio.get_running_loop().sock_connect(sock, target)
            for _ in range(2):
                with suppress(TimeoutError):
                    async with asyncio.timeout(0.35):
                        return await self._ask_model(sock)
        return None

    def _select_model(self, reported):
        selected = self.config["model"]
        if reported and reported not in _INPUTS:
            raise ConnectionFaultError(
                f"The processor reports {reported}. Check the switcher address and supported models.",
                code="invalid_config",
            )
        if reported and selected not in ("Automatic", reported):
            raise ConnectionFaultError(
                f"The processor reports {reported}. Check the address or select Automatic and reconnect.",
                code="invalid_config",
            )
        self._model = reported or selected

    async def _post_connect(self):
        async with self._lock, asyncio.timeout(8):
            self.set_state("detected_model", None)
            self._raw.clear()
            self._changed.clear()
            self._host = self.config["host"]
            self._port = await self._allocate()
            self._cmd = await self._open(self._port + 1)
            reported = await self._query_model()
            self._select_model(reported)
            self._rt = await self._open(self._port)
            initial = await self._field()
            self._configure(initial)
            self._register()
            self._apply(initial)
            self._reader_task = asyncio.create_task(self._listen())
            if self._count != 4:
                await self._get(self._bus)
            self.set_states({"live_feedback": True, "detected_model": reported})

    def _check_profile(self, values, large):
        required = {self._bus, self._bus + 1, self._bus + 2, 0x20001}
        if self._count != 4:
            required.update((0x70000, 0x200C3 if self._count == 12 else 0x20085))
        if self._count == 6:
            required.add(0x30053)  # Input 6 signal status
        if large != (self._count == 12) or not required <= values.keys():
            raise ConnectionFaultError(
                "The switcher control map does not match the chosen model. Check the processor address and model.",
                code="invalid_config",
            )
        self._check_sources(values)

    def _check_sources(self, values):
        if self._model == "Automatic" and self._count == 4:
            return
        if any(values[k] not in self._menus["program"] for k in (self._bus, self._bus + 1)):
            raise ConnectionFaultError(
                "The switcher reported an unexpected source. Check the selected model and firmware.",
                code="invalid_config",
            )

    def _link_alive(self):
        return self._reader_task is not None and not self._reader_task.done() and not self._cmd[1].is_closing()

    async def _close_session(self):
        async with self._lock:
            task, self._reader_task = self._reader_task, None
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            connections = [link for link in (self._rt, self._cmd) if link]
            self._rt = self._cmd = self._pending = None
            self.set_state("live_feedback", False)
            await asyncio.gather(*(_close(writer) for _, writer in connections))

    async def _field(self):
        reader, writer = self._rt
        packet = await _receive(reader)
        if len(packet) > 8:
            self.record_traffic("rx", packet)
        changes = dict(struct.iter_unpack("<II", packet[8:]))
        if self._pending is not None and not self._pending[1].cancelled():
            frame, sent = self._pending
            self._pending = None
            self._writing = True
            writer.write(frame)
            self.record_traffic("tx", frame)
            sent.set_result(None)
        else:
            writer.write(_EMPTY)
        await writer.drain()
        return changes

    async def _listen(self):
        try:
            while True:
                changes = await asyncio.wait_for(self._field(), _TIMEOUT)
                if changes:
                    self._apply(changes)
        except (OSError, EOFError) as exc:
            self._lost(exc)
        except Exception as exc:
            self._lost(exc)
            raise

    def _lost(self, exc):
        self.set_states({"live_feedback": False, "last_error": str(exc) or "Lost the switcher connection."})
        self._handle_transport_disconnect()

    async def _request(self, frame):
        try:
            packet = await asyncio.wait_for(self._exchange(self._cmd, frame), _TIMEOUT)
            if packet == _EMPTY:
                raise CommandRefusedError(
                    "The switcher refused the request. Check the selected source and switcher mode."
                )
            return packet
        except (OSError, EOFError, asyncio.CancelledError):
            self._cmd[1].close()
            raise

    async def _get(self, *addresses):
        packet = await self._request(_frame(0, *addresses))
        result = _read_values(packet, addresses)
        self._apply(result)
        return result

    async def _refresh(self):
        if self._count == 4:
            _valid(self._link_alive())
            return
        await self._get(self._bus, self._bus + 1, self._bus + 2)

    async def poll(self):
        async with self._lock:
            await self._refresh()

    async def _liveness_probe(self):
        if not self._lock.locked():
            await self.poll()

    def _address(self, command, params):
        name = command.removeprefix("set_")
        if name.startswith("pattern"):
            name = name.replace("pattern_", "wipe_") if name != "pattern" else "wipe_pattern"
        first, _, prop = name.partition("_")
        group = first if first in params else ""
        slot = (
            _number(params[first], {"label": "Channel", "type": "integer", "min": 1, "max": 12}) if group else 0
        )
        address = self._addresses.get((group, slot, prop if group else name))
        _check(address in self._raw, "This control or channel is unavailable on the selected switcher.")
        _check(
            (group, prop, self._count) != ("key", "chroma", 12), "Choose Chroma in Key mode on this switcher."
        )
        return address

    def _setting(self, command, params):
        address = self._address(command, params)
        spec, choices = self._specs[address]
        value = params.get("source", params.get("value"))
        if choices:
            return {address: _code(value, choices)}
        if spec["type"] == "boolean":
            return {address: _boolean(value)}
        number = _number(value, spec)
        if command == "set_input_remap":
            _check(number <= self._count, "Choose an existing input number or 0.")
        return {address: number}

    def _transition(self, command, params):
        address = 0x70000 + _ENGINE[command]
        if "action" in params:
            actions = self.DRIVER_INFO["commands"][command]["params"]["action"]["values"]
            return {address: _code(params["action"], dict(enumerate(actions)))}
        if command == "fade_to_black":
            return {self._addresses["", 0, "ftb_enabled"]: 1, address: 1}
        return {address: 5 if command == "cut" else 1}

    def _plan(self, command, params):
        if command.startswith("set_"):
            return self._setting(command, params), None
        if self._count == 4:
            _check(command in ("auto", "cut"), "The SE-650 supports Cut and Auto for transitions.")
        if command in _ENGINE:
            return self._transition(command, params), (0x70000 + _ENGINE[command], 8)
        if command in _MEMORY:
            return {0x80000: params["slot"], 0x80001: _MEMORY[command]}, (0x80001, 0)
        changes = {0xA0000 + i: params[key] for i, key in enumerate(("slot", "buffer")) if key in params}
        return {**changes, 0xA0002: _STILL[command]}, (0xA0002, 0)

    async def _ready(self, addr, ready):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2.5
        while loop.time() < deadline:
            if (await self._get(addr))[addr] == ready:
                return
            await asyncio.sleep(0.04)
        raise CommandRefusedError("The switcher is still processing a command. Check it before continuing.")

    async def _result(self, address):
        if address >> 16 == 7:
            await self._get(address + 2)
            await self._refresh()
            return
        status = await self._get(address + 1, address + 2)
        if status[address + 1] or status[address + 2]:
            reason = _decode(status[address + 2], *self._specs[address + 2])
            raise CommandRefusedError(
                f"The switcher did not complete the operation. Check the slot and buffer. Result: {reason}."
            )
        await self._refresh()

    def _matches(self, changes):
        for addr, value in changes.items():
            if isinstance(value, float):
                if abs(_decode(self._raw[addr], *self._specs[addr]) - value) > 0.0001:
                    return False
            elif self._raw.get(addr) != value:
                return False
        return True

    async def _confirm(self, changes):
        if changes.get(0x20001) == 100:
            changes = {0x20001: 0}
        for _ in range(3):
            await self._get(*changes)
            if self._matches(changes):
                return
            await asyncio.sleep(0.04)
        raise CommandPartialError(_LOST)

    async def _compact_write(self, changes):
        # The SE-650 exchanges controls in the next field reply. A queued
        # change must never escape after cancellation or a reconnect.
        before = tuple(self._raw[k] for k in (0x20056, 0x20057, 0x20001))
        sent = asyncio.get_running_loop().create_future()
        self._pending = (_write(changes, 0), sent)
        try:
            async with asyncio.timeout(_TIMEOUT):
                await sent
                while True:
                    self._changed.clear()
                    if self._compact_confirmed(before, changes):
                        return
                    await self._changed.wait()
        finally:
            self._pending = None

    def _compact_confirmed(self, before, changes):
        if 0x70000 in changes or changes.get(0x20001) == 100:
            return before != tuple(self._raw[k] for k in (0x20056, 0x20057, 0x20001))
        return self._matches(changes)

    async def _execute(self, changes, engine):
        if self._count == 4:
            await self._compact_write(changes)
            return
        _check(
            changes.keys() <= self._raw.keys(),
            "The switcher does not report this control. Check the model and firmware.",
        )
        if engine:
            await self._ready(*engine)
        self._writing = True
        _valid(await self._request(_write(changes)) == _OK)
        try:
            if engine:
                await self._ready(*engine)
                await self._result(engine[0])
            else:
                await self._confirm(changes)
        except CommandRefusedError as exc:
            raise CommandPartialError(f"{_LOST} {exc}") from exc

    def _params(self, command, raw):
        spec = self.DRIVER_INFO["commands"].get(command)
        _check(spec is not None, "Choose a switcher command.")
        required = spec["params"]
        _check(raw.keys() == required.keys(), "Supply the parameters shown for " + spec["label"] + ".")
        return {k: _number(v, required[k]) if k in ("slot", "buffer") else v for k, v in raw.items()}

    async def _run(self, command, p):
        self._writing = False
        try:
            if command == "refresh":
                return await self._refresh()
            await self._execute(*self._plan(command, p))
        except (CommandPartialError, CommandRefusedError, CommandParamError) as exc:
            self.set_state("last_error", str(exc))
            raise

    def _interrupted(self):
        if self._writing:
            return CommandPartialError(_LOST)
        return CommandRefusedError(
            "Lost the switcher connection before making a change. Reconnect and check the controller ports."
        )

    async def send_command(self, command, params=None):
        p = self._params(command, params or {})
        async with self._lock:
            if not self._link_alive():
                raise CommandRefusedError("Connect to the switcher first.")
            self.set_state("last_error", "")
            try:
                await self._run(command, p)
            except (OSError, EOFError) as exc:
                self._lost(exc)
                raise self._interrupted() from exc
            except asyncio.CancelledError:
                self._handle_transport_disconnect()
                raise

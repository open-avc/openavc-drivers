"""
OpenAVC Sharp NEC Projector Driver.

Controls Sharp NEC projectors via TCP using the NEC binary control protocol.
Default port: 7142. Compatible with most NEC and Sharp NEC projector models
including P, PA, PE, PV, PX, ME, and M series.

Protocol reference:
  NEC Projector Control Command Reference Manual (BDT140013 Rev 7.1)
  Sharp NEC Projector Control Command Reference Manual (VDT24004 Rev 1.0)

Packet headers and response codes:
    Header  Type                  Success  Error
    00h     Status queries        20h      A0h
    01h     Freeze control        21h      A1h
    02h     Control commands      22h      A2h
    03h     Adjust/query          23h      A3h

    Packet: [HEADER] [CMD] [00] [00] [LEN] [DATA...] [CHECKSUM]
    Checksum = sum of all preceding bytes & 0xFF.
    Minimum 600ms between commands per NEC specification.

Implements the full NEC projector command set:
  Power, input, picture/sound/OSD mute, freeze, shutter, volume,
  brightness, contrast, sharpness, aspect, eco mode, lens control
  (zoom/focus/shift), lens memory, lamp/laser hours, filter hours,
  error status, model name, serial number, and remote key emulation.

Each model family numbers its input terminals, and names the selected input
in its status reply, its own way. The driver reads the projector's base model
type at connect and uses that family's tables; a model the tables do not list
uses the general ones.

Tested on: Sharp NEC PE456USL (NP-PE456USL).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

from openavc.drivers.base import BaseDriver
from openavc.transport.binary_helpers import checksum_sum
from openavc.transport.frame_parsers import CallableFrameParser, FrameParser
from openavc.utils.logger import get_logger

log = get_logger(__name__)

# --- Protocol constants ---

RESP_OK = {0x20, 0x21, 0x22, 0x23}
RESP_ERR = {0xA0, 0xA1, 0xA2, 0xA3}
VALID_RESP_HEADERS = RESP_OK | RESP_ERR

# --- Command bytes (by header type) ---

# Header 02h — Control commands
CMD_POWER_ON = 0x00          # 015
CMD_POWER_OFF = 0x01         # 016
CMD_INPUT_SELECT = 0x03      # 018
CMD_REMOTE_KEY = 0x0F        # 050
CMD_PICTURE_MUTE_ON = 0x10   # 020
CMD_PICTURE_MUTE_OFF = 0x11  # 021
CMD_SOUND_MUTE_ON = 0x12     # 022
CMD_SOUND_MUTE_OFF = 0x13    # 023
CMD_OSD_MUTE_ON = 0x14       # 024
CMD_OSD_MUTE_OFF = 0x15      # 025
CMD_SHUTTER_CLOSE = 0x16     # 051
CMD_SHUTTER_OPEN = 0x17      # 052
CMD_LENS_CTRL = 0x18         # 053 — timed lens drive
CMD_LENS_CTRL_REQ = 0x1C     # 053-1 — read lens position
CMD_LENS_CTRL_2 = 0x1D       # 053-2 — absolute/relative lens
CMD_LENS_MEMORY = 0x1E       # 053-3 — lens memory move/store/reset

# Header 01h — Freeze
CMD_FREEZE = 0x98            # 079

# Header 00h — Status queries
CMD_ERROR_STATUS = 0x88      # 009
CMD_STATUS_78 = 0x85         # 078-x (running, input, mute, model, cover)
CMD_BASIC_INFO = 0xBF        # 305-x (basic info, serial, model type)

# Header 03h — Adjust and query
CMD_GAIN_REQ = 0x05          # 060-1 — read brightness/contrast/volume
CMD_ADJUST = 0x10            # 030-x — picture/volume/aspect adjust
CMD_INFO_REQ = 0x8A          # 037 — legacy info (projector name, lamp hours)
CMD_FILTER_INFO = 0x95       # 037-3 — filter usage
CMD_LAMP_INFO = 0x96         # 037-4 — lamp hours / remaining life
CMD_ECO_REQ = 0xB0           # 097-8 — eco mode read
CMD_ECO_SET = 0xB1           # 098-8 — eco mode write

# --- Input source codes for 018. INPUT SW CHANGE ---
# Combined set from the appendix across all supported models.
# The projector returns ERR1=01 ERR2=01 for unsupported inputs.
INPUT_CODES: dict[str, int] = {
    "computer": 0x01,
    "computer2": 0x02,
    "computer3": 0x03,
    "video": 0x06,
    "s-video": 0x0B,
    "component": 0x10,
    "hdmi1": 0xA1,       # Modern models (PA/PE/PV/PX series)
    "hdmi2": 0xA2,       # Modern models
    "hdmi_legacy": 0x1A, # Older M/ME/P series
    "hdmi2_legacy": 0x1B,
    "displayport": 0xA6,
    "hdbaset": 0xBF,
    "dvi-d": 0x20,
    "lan": 0x20,
    "usb_a": 0x1F,
    "viewer": 0x1F,
    "network": 0x20,
    "slot": 0x22,
    # Short aliases
    "vga": 0x01,
    "dp": 0xA6,
}

# 305-3 BASIC INFO — operation status byte
POWER_STATUS: dict[int, str] = {
    0x00: "off",       # Standby (Sleep)
    0x04: "on",        # Power on
    0x05: "cooling",   # Cooling
    0x06: "off",       # Standby (error)
    0x0F: "off",       # Standby (Power saving)
    0x10: "off",       # Network standby
}

# 305-3 BASIC INFO — signal type 2 byte
SIGNAL_TYPE_2: dict[int, str] = {
    0x01: "computer",
    0x02: "video",
    0x03: "s-video",
    0x04: "component",
    0x07: "viewer",
    0x20: "dvi-d",
    0x21: "hdmi",
    0x22: "displayport",
    0x23: "viewer",
    0xFF: "none",
}

# 305-3 BASIC INFO — inputs named by both signal-type bytes (type 1, type 2),
# in Set Input's words: the pairs every model gives the same input, that the
# type 2 byte alone names wrongly or not at all. A pair models disagree on
# (02h/07h is LAN on some and HDBaseT on others) is named by its type 2 byte.
SIGNAL_PAIRS: dict[tuple[int, int], str] = {
    (0x01, 0x07): "usb_a",
    (0x01, 0x27): "hdbaset",
    (0x03, 0x06): "slot",
}

# --- Per-model input tables ---
# Each model family numbers its terminals for 018 INPUT SW CHANGE, and names
# the selected input in the 305-3 BASIC INFO signal-type pair, its own way:
# 02h/07h is NETWORK on one family, LAN on another, HDBaseT on a third, and
# 22h switches one family to USB DISPLAY and another to DisplayPort. The 305-1
# BASE MODEL TYPE reply (DATA01, DATA02, DATA12, DATA13) names the model.
# Each family, keyed by its first model: its terminals in Set Input's words
# with their codes, then the status pairs in the same words.
_INPUT_FAMILIES: dict[str, tuple[dict[str, int], dict[tuple[int, int], str]]] = {
    # NP4100 / NP4100W
    'NP4100': (
        {'computer': 0x01, 'computer2': 0x02, 'computer3': 0x1A, 'video': 0x06, 's-video': 0x0B, 'component': 0x10},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'computer3', (0x02, 0x01): 'computer2', (0x03, 0x04): 'component'},
    ),
    # NP-M420X / NP-M420XV / NP-M350X / NP-M300X / NP-M260X / NP-M230X / NP-M300W / NP-M260W / NP-M350XS / NP-M300XS / NP-M260XS / NP-M300WS / NP-M260WS
    'NP-M420X': (
        {'computer': 0x01, 'computer2': 0x02, 'video': 0x06, 's-video': 0x0B, 'hdmi1': 0x1A, 'viewer': 0x1F, 'network': 0x20, 'usb_display': 0x22},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'hdmi1', (0x01, 0x07): 'viewer', (0x02, 0x01): 'computer2', (0x02, 0x07): 'network', (0x04, 0x07): 'usb_display'},
    ),
    # NP-M403X / NP-M363X / NP-M323X / NP-M283X / NP-M403W / NP-M363W / NP-M323W / NP-M333XS / NP-M353WS / NP-M303WS / NP-M403H / NP-M323H / NP-M353HS / NP-M323HS / NP-M303HS
    'NP-M403X': (
        {'computer': 0x01, 'video': 0x06, 'hdmi1': 0xA1, 'hdmi2': 0xA2, 'usb_a': 0x1F, 'lan': 0x20, 'usb_b': 0x22},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x07): 'usb_a', (0x01, 0x21): 'hdmi1', (0x02, 0x07): 'lan', (0x02, 0x21): 'hdmi2', (0x04, 0x07): 'usb_b'},
    ),
    # NP-M402W / NP-M362W / NP-M402X / NP-M362X / NP-M322X / NP-M282X / NP-M322W / NP-M352WS / NP-M302WS / NP-M332XS
    'NP-M402W': (
        {'computer': 0x01, 'video': 0x06, 'hdmi1': 0xA1, 'hdmi2': 0xA2, 'usb_a': 0x1F, 'lan': 0x20, 'usb_b': 0x22},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x07): 'usb_a', (0x01, 0x21): 'hdmi1', (0x02, 0x07): 'lan', (0x02, 0x21): 'hdmi2', (0x04, 0x07): 'usb_b'},
    ),
    # NP-M361X / NP-M311X / NP-M271X / NP-M311W / NP-M271W
    'NP-M361X': (
        {'computer': 0x01, 'computer2': 0x02, 'video': 0x06, 's-video': 0x0B, 'hdmi1': 0x1A, 'viewer': 0x1F, 'network': 0x20, 'usb_display': 0x22},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'hdmi1', (0x01, 0x07): 'viewer', (0x02, 0x01): 'computer2', (0x02, 0x07): 'network', (0x04, 0x07): 'usb_display'},
    ),
    # NP-ME401W / NP-ME361W / NP-ME331W / NP-ME301W / NP-ME401X / NP-ME361X / NP-ME331X / NP-ME301X
    'NP-ME401W': (
        {'computer': 0x01, 'video': 0x06, 'hdmi1': 0xA1, 'hdmi2': 0xA2, 'usb_a': 0x1F, 'lan': 0x20, 'usb_b': 0x22},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x07): 'usb_a', (0x01, 0x21): 'hdmi1', (0x02, 0x07): 'lan', (0x02, 0x21): 'hdmi2', (0x04, 0x07): 'usb_b'},
    ),
    # NP-ME360X / NP-ME310X / NP-ME270X
    'NP-ME360X': (
        {'computer': 0x01, 'computer2': 0x02, 'video': 0x06},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x02, 0x01): 'computer2'},
    ),
    # NP-P603X / NP-P523X / NP-PE523X
    'NP-P603X': (
        {'computer': 0x01, 'video': 0x06, 'hdmi1': 0xA1, 'hdmi2': 0xA2, 'usb_a': 0x1F},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x07): 'usb_a', (0x01, 0x21): 'hdmi1', (0x02, 0x21): 'hdmi2'},
    ),
    # NP-P554U / NP-P474U / NP-P554W / NP-P474W / NP-P604X
    'NP-P554U': (
        {'computer': 0x01, 'video': 0x06, 'hdmi1': 0xA1, 'hdmi2': 0xA2, 'usb_a': 0x1F, 'hdbaset': 0xBF},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x07): 'usb_a', (0x01, 0x21): 'hdmi1', (0x01, 0x27): 'hdbaset', (0x02, 0x21): 'hdmi2'},
    ),
    # NP-P605UL / NP-P525UL / NP-P525WL
    'NP-P605UL': (
        {'computer': 0x01, 'hdmi1': 0xA1, 'hdmi2': 0xA2, 'usb_a': 0x1F, 'lan': 0x20, 'hdbaset': 0xBF},
        {(0x01, 0x01): 'computer', (0x01, 0x07): 'usb_a', (0x01, 0x21): 'hdmi1', (0x01, 0x27): 'hdbaset', (0x02, 0x07): 'lan', (0x02, 0x21): 'hdmi2'},
    ),
    # NP-P506QL
    'NP-P506QL': (
        {'computer': 0x01, 'hdmi1': 0xA1, 'hdmi2': 0xA2, 'hdbaset': 0xBF},
        {(0x01, 0x01): 'computer', (0x01, 0x21): 'hdmi1', (0x01, 0x27): 'hdbaset', (0x02, 0x21): 'hdmi2'},
    ),
    # NP-P502HL / NP-P502WL / NP-P502H / NP-P502W / NP-P452H / NP-P452W
    'NP-P502HL': (
        {'computer': 0x01, 'video': 0x06, 'hdmi1': 0xA1, 'hdmi2': 0xA2, 'hdbaset': 0xBF, 'apps': 0x23},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x21): 'hdmi1', (0x01, 0x27): 'hdbaset', (0x02, 0x21): 'hdmi2', (0x05, 0x07): 'apps'},
    ),
    # NP-P501X / NP-P451X / NP-P451W / NP-P401W
    'NP-P501X': (
        {'computer': 0x01, 'video': 0x06, 's-video': 0x0B, 'hdmi1': 0x1A, 'hdmi2': 0x1B, 'viewer': 0x1F, 'network': 0x20, 'usb_display': 0x22},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'hdmi1', (0x01, 0x07): 'viewer', (0x02, 0x06): 'hdmi2', (0x02, 0x07): 'network', (0x04, 0x07): 'usb_display'},
    ),
    # NP-P420X / NP-P350X / NP-P350W
    'NP-P420X': (
        {'computer': 0x01, 'computer2': 0x02, 'video': 0x06, 's-video': 0x0B, 'hdmi1': 0x1A, 'viewer': 0x1F, 'network': 0x20, 'usb_display': 0x22},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'hdmi1', (0x01, 0x07): 'viewer', (0x02, 0x01): 'computer2', (0x02, 0x07): 'network', (0x04, 0x07): 'usb_display'},
    ),
    # NP-PE501X
    'NP-PE501X': (
        {'computer': 0x01, 'video': 0x06, 's-video': 0x0B, 'hdmi1': 0x1A, 'hdmi2': 0x1B, 'usb_display': 0x22},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'hdmi1', (0x02, 0x06): 'hdmi2', (0x04, 0x07): 'usb_display'},
    ),
    # NP-PE401H
    'NP-PE401H': (
        {'computer': 0x01, 'video': 0x06, 's-video': 0x0B, 'hdmi1': 0x1A, 'hdmi2': 0x1B},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'hdmi1', (0x02, 0x06): 'hdmi2'},
    ),
    # NP-PA1004UL / NP-PA804UL
    'NP-PA1004UL': (
        {'computer': 0x01, 'hdmi1': 0xA1, 'hdmi2': 0xA2, 'displayport': 0xA6, 'hdbaset': 0xBF},
        {(0x01, 0x01): 'computer', (0x01, 0x21): 'hdmi1', (0x01, 0x22): 'displayport', (0x01, 0x27): 'hdbaset', (0x02, 0x21): 'hdmi2'},
    ),
    # NP-PA803UL / NP-PA703UL / NP-PA653UL / NP-PA803U / NP-PA723U / NP-PA653U / NP-PA853W / NP-PA703W / NP-PA903X
    'NP-PA803UL': (
        {'computer': 0x01, 'hdmi1': 0xA1, 'hdmi2': 0xA2, 'displayport': 0xA6, 'hdbaset': 0xBF},
        {(0x01, 0x01): 'computer', (0x01, 0x21): 'hdmi1', (0x01, 0x22): 'displayport', (0x01, 0x27): 'hdbaset', (0x02, 0x21): 'hdmi2'},
    ),
    # NP-PA622U / NP-PA522U / NP-PA672W / NP-PA572W / NP-PA722X / NP-PA622X
    'NP-PA622U': (
        {'computer': 0x01, 'bnc': 0x02, 'bnc_cv': 0x06, 'bnc_yc': 0x0B, 'hdmi1': 0xA1, 'hdmi2': 0xA2, 'displayport': 0xA6, 'hdbaset': 0x20},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'bnc_cv', (0x01, 0x03): 'bnc_yc', (0x01, 0x21): 'hdmi1', (0x01, 0x22): 'displayport', (0x02, 0x01): 'bnc', (0x02, 0x07): 'hdbaset', (0x02, 0x21): 'hdmi2'},
    ),
    # NP-PA621U / NP-PA521U / NP-PA671W / NP-PA571W / NP-PA721X / NP-PA621X
    'NP-PA621U': (
        {'computer': 0x01, 'bnc': 0x02, 'bnc_cv': 0x06, 'bnc_yc': 0x0B, 'hdmi1': 0xA1, 'hdmi2': 0xA2, 'displayport': 0xA6, 'usb_a': 0x1F, 'ethernet': 0x20},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'bnc_cv', (0x01, 0x03): 'bnc_yc', (0x01, 0x07): 'usb_a', (0x01, 0x21): 'hdmi1', (0x01, 0x22): 'displayport', (0x02, 0x01): 'bnc', (0x02, 0x07): 'ethernet', (0x02, 0x21): 'hdmi2'},
    ),
    # NP-PA600X / NP-PA500X / NP-PA550W / NP-PA500U
    'NP-PA600X': (
        {'computer': 0x01, 'computer2': 0x02, 'computer3': 0x03, 'video': 0x06, 's-video': 0x0B, 'hdmi1': 0x1A, 'displayport': 0x1B, 'viewer': 0x1F, 'network': 0x20},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'hdmi1', (0x01, 0x07): 'viewer', (0x02, 0x01): 'computer2', (0x02, 0x06): 'displayport', (0x02, 0x07): 'network', (0x03, 0x01): 'computer3'},
    ),
    # NP-PH3501QL / NP-PH2601QL
    'NP-PH3501QL': (
        {'hdmi1': 0xA1, 'hdmi2': 0xA2, 'displayport': 0xA6, 'displayport2': 0xA7, 'slot': 0xAB, 'hdbaset': 0xBF, 'sdi1': 0xC4, 'sdi2': 0xC5, 'sdi3': 0xC6, 'sdi4': 0xC7},
        {(0x01, 0x21): 'hdmi1', (0x01, 0x22): 'displayport', (0x01, 0x23): 'slot', (0x01, 0x27): 'hdbaset', (0x01, 0x28): 'sdi1', (0x02, 0x21): 'hdmi2', (0x02, 0x22): 'displayport2', (0x02, 0x28): 'sdi2', (0x03, 0x28): 'sdi3', (0x04, 0x28): 'sdi4'},
    ),
    # NP-PH1400U
    'NP-PH1400U': (
        {'computer': 0x01, 'computer2': 0x02, 'computer3': 0x03, 'video': 0x06, 's-video': 0x0B, 'hdmi1': 0x1A, 'displayport': 0x1B, 'slot': 0x1C, 'stereo_dvi': 0x2E, 'viewer': 0x1F, 'network': 0x20},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'hdmi1', (0x01, 0x07): 'viewer', (0x01, 0x0A): 'stereo_dvi', (0x02, 0x01): 'computer2', (0x02, 0x06): 'displayport', (0x02, 0x07): 'network', (0x03, 0x01): 'computer3', (0x03, 0x06): 'slot'},
    ),
    # NP-PH1202HL / NP-PH1002HL
    'NP-PH1202HL': (
        {'computer': 0x01, 'bnc': 0x02, 'bnc_cv': 0x06, 'bnc_yc': 0x0B, 'hdmi1': 0xA1, 'displayport': 0xA6, 'slot': 0xAB, 'hdbaset': 0x20},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'bnc_cv', (0x01, 0x03): 'bnc_yc', (0x01, 0x21): 'hdmi1', (0x01, 0x22): 'displayport', (0x01, 0x23): 'slot', (0x02, 0x01): 'bnc', (0x02, 0x07): 'hdbaset'},
    ),
    # NP-PH1000U
    'NP-PH1000U': (
        {'computer': 0x01, 'computer2': 0x02, 'computer3': 0x03, 'video': 0x06, 's-video': 0x0B, 'hdmi1': 0x1A, 'displayport': 0x1B, 'slot': 0x1C, 'viewer': 0x1F, 'network': 0x20},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'hdmi1', (0x01, 0x07): 'viewer', (0x02, 0x01): 'computer2', (0x02, 0x06): 'displayport', (0x02, 0x07): 'network', (0x03, 0x01): 'computer3', (0x03, 0x06): 'slot'},
    ),
    # NP-PX2000UL
    'NP-PX2000UL': (
        {'computer': 0x01, 'bnc': 0x02, 'hdmi1': 0xA1, 'hdmi2': 0xA2, 'displayport': 0xA6, 'dvi-d': 0x9C, 'sdi1': 0xC4},
        {(0x01, 0x01): 'computer', (0x01, 0x20): 'dvi-d', (0x01, 0x21): 'hdmi1', (0x01, 0x22): 'displayport', (0x01, 0x27): 'hdbaset', (0x01, 0x28): 'sdi1', (0x02, 0x01): 'bnc', (0x02, 0x21): 'hdmi2'},
    ),
    # NP-PX1005QL
    'NP-PX1005QL': (
        {'hdmi1': 0xA1, 'hdmi2': 0xA2, 'displayport': 0xA6, 'displayport2': 0xA7, 'slot': 0xAB, 'hdbaset': 0xBF, 'sdi1': 0xC4, 'sdi2': 0xC5, 'sdi3': 0xC6, 'sdi4': 0xC7},
        {(0x01, 0x21): 'hdmi1', (0x01, 0x22): 'displayport', (0x01, 0x23): 'slot', (0x01, 0x27): 'hdbaset', (0x01, 0x28): 'sdi1', (0x02, 0x21): 'hdmi2', (0x02, 0x22): 'displayport2', (0x02, 0x28): 'sdi2', (0x03, 0x28): 'sdi3', (0x04, 0x28): 'sdi4'},
    ),
    # NP-PX1004UL / NP-PX803UL
    'NP-PX1004UL': (
        {'computer': 0x01, 'bnc': 0x02, 'bnc_cv': 0x06, 'bnc_yc': 0x0B, 'hdmi1': 0xA1, 'displayport': 0xA6, 'slot': 0xAB, 'hdbaset': 0x20},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'bnc_cv', (0x01, 0x03): 'bnc_yc', (0x01, 0x21): 'hdmi1', (0x01, 0x22): 'displayport', (0x01, 0x23): 'slot', (0x01, 0x27): 'hdbaset', (0x02, 0x01): 'bnc'},
    ),
    # NP-PX750U / NP-PX700W / NP-PX800X
    'NP-PX750U': (
        {'computer': 0x01, 'computer2': 0x02, 'computer3': 0x03, 'video': 0x06, 's-video': 0x0B, 'hdmi1': 0x1A, 'displayport': 0x1B, 'slot': 0x1C, 'viewer': 0x1F, 'network': 0x20},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'hdmi1', (0x01, 0x07): 'viewer', (0x02, 0x01): 'computer2', (0x02, 0x06): 'displayport', (0x02, 0x07): 'network', (0x03, 0x01): 'computer3', (0x03, 0x06): 'slot'},
    ),
    # NP-PX651X / NP-PX581W
    'NP-PX651X': (
        {'computer': 0x01, 'computer2': 0x02, 'computer3': 0x9C, 'video': 0x06, 's-video': 0x0B, 'component': 0x10, 'hdmi1': 0xA1, 'hdbaset': 0x20},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'component', (0x01, 0x22): 'computer3', (0x01, 0x23): 'hdmi1', (0x02, 0x06): 'computer2', (0x02, 0x21): 'hdbaset'},
    ),
    # NP-PX620X / NP-PX550W
    'NP-PX620X': (
        {'computer': 0x01, 'computer2': 0x02, 'computer3': 0x1A, 'video': 0x06, 's-video': 0x0B, 'component': 0x10},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'computer3', (0x02, 0x01): 'computer2', (0x03, 0x04): 'component'},
    ),
    # NP-PX602UL / NP-PX602WL
    'NP-PX602UL': (
        {'computer': 0x01, 'bnc': 0x02, 'bnc_cv': 0x06, 'bnc_yc': 0x0B, 'hdmi1': 0xA1, 'displayport': 0xA6, 'slot': 0xAB, 'hdbaset': 0x20},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'bnc_cv', (0x01, 0x03): 'bnc_yc', (0x01, 0x21): 'hdmi1', (0x01, 0x22): 'displayport', (0x01, 0x23): 'slot', (0x02, 0x01): 'bnc', (0x02, 0x07): 'hdbaset'},
    ),
    # NP-U321H
    'NP-U321H': (
        {'computer': 0x01, 'video': 0x06, 'hdmi1': 0xA1, 'hdmi2': 0xA2},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x21): 'hdmi1', (0x02, 0x21): 'hdmi2'},
    ),
    # NP-U300X / NP-U250X / NP-U310W / NP-U260W
    'NP-U300X': (
        {'computer': 0x01, 'computer2': 0x02, 'video': 0x06, 's-video': 0x0B, 'hdmi1': 0x1A},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'hdmi1', (0x02, 0x01): 'computer2'},
    ),
    # NP-UM352W
    'NP-UM352W': (
        {'computer': 0x01, 'video': 0x06, 'hdmi1': 0xA1, 'hdmi2': 0xA2, 'usb_b': 0x22, 'apps': 0x23},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x21): 'hdmi1', (0x02, 0x21): 'hdmi2', (0x04, 0x07): 'usb_b', (0x05, 0x07): 'apps'},
    ),
    # NP-UM351W / NP-UM301W / NP-UM361X / NP-UM301X
    'NP-UM351W': (
        {'computer': 0x01, 'video': 0x06, 'hdmi1': 0xA1, 'hdmi2': 0xA2, 'usb_a': 0x1F, 'lan': 0x20, 'usb_b': 0x22},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x07): 'usb_a', (0x01, 0x21): 'hdmi1', (0x02, 0x07): 'lan', (0x02, 0x21): 'hdmi2', (0x04, 0x07): 'usb_b'},
    ),
    # NP-UM330X / NP-UM280X / NP-UM330W / NP-UM280W
    'NP-UM330X': (
        {'computer': 0x01, 'video': 0x06, 's-video': 0x0B, 'hdmi1': 0x1A, 'hdmi2': 0x1B, 'viewer': 0x1F, 'network': 0x20, 'usb_display': 0x22},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'hdmi1', (0x01, 0x07): 'viewer', (0x02, 0x06): 'hdmi2', (0x02, 0x07): 'network', (0x04, 0x07): 'usb_display'},
    ),
    # NP-V332X / NP-V332W / NP-V302X / NP-V302W / NP-V302H
    'NP-V332X': (
        {'computer': 0x01, 'video': 0x06, 'hdmi1': 0xA1, 'hdmi2': 0xA2},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x21): 'hdmi1', (0x02, 0x21): 'hdmi2'},
    ),
    # NP-V311W / NP-V281W / NP-V311X
    'NP-V311W': (
        {'computer': 0x01, 'computer2': 0x02, 'video': 0x06, 's-video': 0x0B, 'hdmi1': 0x1A},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'hdmi1', (0x02, 0x01): 'computer2'},
    ),
    # NP-V300X / NP-V260X / NP-V300W / NP-V260W
    'NP-V300X': (
        {'computer': 0x01, 'computer2': 0x02, 'video': 0x06, 's-video': 0x0B, 'hdmi1': 0x1A},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'hdmi1', (0x02, 0x01): 'computer2'},
    ),
    # NP-V230X / NP-V260 / NP-V230
    'NP-V230X': (
        {'computer': 0x01, 'video': 0x06, 's-video': 0x0B},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video'},
    ),
    # NP-V260R
    'NP-V260R': (
        {'computer': 0x01, 'video': 0x06, 's-video': 0x0B, 'hdmi1': 0x1A},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x03): 's-video', (0x01, 0x06): 'hdmi1'},
    ),
    # NP-VE303X / NP-VE303
    'NP-VE303X': (
        {'computer': 0x01, 'video': 0x06, 'hdmi1': 0xA1},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x21): 'hdmi1'},
    ),
    # NP-VE281X / NP-VE281
    'NP-VE281X': (
        {'computer': 0x01, 'video': 0x06, 'hdmi1': 0x1A},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video', (0x01, 0x06): 'hdmi1'},
    ),
    # NP-VE280X / NP-VE280
    'NP-VE280X': (
        {'computer': 0x01, 'video': 0x06},
        {(0x01, 0x01): 'computer', (0x01, 0x02): 'video'},
    ),
}

_BASE_MODEL_FAMILY: dict[tuple[int, int, int, int], str] = {
    (0x03, 0x08, 0x00, 0x10): 'NP4100',  # NP4100
    (0x03, 0x08, 0x01, 0x10): 'NP4100',  # NP4100W
    (0xFF, 0x13, 0x09, 0x10): 'NP-M420X',  # NP-M230X
    (0xFF, 0x13, 0x06, 0x10): 'NP-M420X',  # NP-M260W
    (0xFF, 0x13, 0x08, 0x10): 'NP-M420X',  # NP-M260WS
    (0xFF, 0x13, 0x05, 0x10): 'NP-M420X',  # NP-M260X
    (0xFF, 0x13, 0x07, 0x10): 'NP-M420X',  # NP-M260XS
    (0xFF, 0x13, 0x04, 0x13): 'NP-M361X',  # NP-M271W
    (0xFF, 0x13, 0x02, 0x13): 'NP-M361X',  # NP-M271X
    (0xFF, 0x22, 0x03, 0x10): 'NP-M402W',  # NP-M282X
    (0xFF, 0x22, 0x03, 0x12): 'NP-M403X',  # NP-M283X
    (0xFF, 0x13, 0x02, 0x10): 'NP-M420X',  # NP-M300W
    (0xFF, 0x13, 0x04, 0x10): 'NP-M420X',  # NP-M300WS
    (0xFF, 0x13, 0x01, 0x10): 'NP-M420X',  # NP-M300X
    (0xFF, 0x13, 0x03, 0x10): 'NP-M420X',  # NP-M300XS
    (0xFF, 0x22, 0x09, 0x10): 'NP-M402W',  # NP-M302WS
    (0xFF, 0x22, 0x04, 0x11): 'NP-M403X',  # NP-M303HS
    (0xFF, 0x22, 0x09, 0x12): 'NP-M403X',  # NP-M303WS
    (0xFF, 0x13, 0x01, 0x13): 'NP-M361X',  # NP-M311W
    (0xFF, 0x13, 0x03, 0x13): 'NP-M361X',  # NP-M311X
    (0xFF, 0x22, 0x06, 0x10): 'NP-M402W',  # NP-M322W
    (0xFF, 0x22, 0x02, 0x10): 'NP-M402W',  # NP-M322X
    (0xFF, 0x22, 0x0B, 0x12): 'NP-M403X',  # NP-M323H
    (0xFF, 0x22, 0x03, 0x11): 'NP-M403X',  # NP-M323HS
    (0xFF, 0x22, 0x06, 0x12): 'NP-M403X',  # NP-M323W
    (0xFF, 0x22, 0x02, 0x12): 'NP-M403X',  # NP-M323X
    (0xFF, 0x22, 0x07, 0x10): 'NP-M402W',  # NP-M332XS
    (0xFF, 0x22, 0x07, 0x12): 'NP-M403X',  # NP-M333XS
    (0xFF, 0x13, 0x00, 0x10): 'NP-M420X',  # NP-M350X
    (0xFF, 0x13, 0x0C, 0x10): 'NP-M420X',  # NP-M350XS
    (0xFF, 0x22, 0x08, 0x10): 'NP-M402W',  # NP-M352WS
    (0xFF, 0x22, 0x02, 0x11): 'NP-M403X',  # NP-M353HS
    (0xFF, 0x22, 0x08, 0x12): 'NP-M403X',  # NP-M353WS
    (0xFF, 0x13, 0x00, 0x13): 'NP-M361X',  # NP-M361X
    (0xFF, 0x22, 0x05, 0x10): 'NP-M402W',  # NP-M362W
    (0xFF, 0x22, 0x01, 0x10): 'NP-M402W',  # NP-M362X
    (0xFF, 0x22, 0x05, 0x12): 'NP-M403X',  # NP-M363W
    (0xFF, 0x22, 0x01, 0x12): 'NP-M403X',  # NP-M363X
    (0xFF, 0x22, 0x04, 0x10): 'NP-M402W',  # NP-M402W
    (0xFF, 0x22, 0x00, 0x10): 'NP-M402W',  # NP-M402X
    (0xFF, 0x22, 0x0A, 0x12): 'NP-M403X',  # NP-M403H
    (0xFF, 0x22, 0x04, 0x12): 'NP-M403X',  # NP-M403W
    (0xFF, 0x22, 0x00, 0x12): 'NP-M403X',  # NP-M403X
    (0xFF, 0x13, 0x0A, 0x10): 'NP-M420X',  # NP-M420X
    (0xFF, 0x13, 0x0B, 0x10): 'NP-M420X',  # NP-M420XV
    (0xFF, 0x10, 0x02, 0x13): 'NP-ME360X',  # NP-ME270X
    (0xFF, 0x20, 0x05, 0x14): 'NP-ME401W',  # NP-ME301W
    (0xFF, 0x20, 0x04, 0x14): 'NP-ME401W',  # NP-ME301X
    (0xFF, 0x10, 0x01, 0x13): 'NP-ME360X',  # NP-ME310X
    (0xFF, 0x20, 0x03, 0x14): 'NP-ME401W',  # NP-ME331W
    (0xFF, 0x20, 0x02, 0x14): 'NP-ME401W',  # NP-ME331X
    (0xFF, 0x10, 0x00, 0x13): 'NP-ME360X',  # NP-ME360X
    (0xFF, 0x20, 0x01, 0x14): 'NP-ME401W',  # NP-ME361W
    (0xFF, 0x20, 0x00, 0x14): 'NP-ME401W',  # NP-ME361X
    (0xFF, 0x13, 0x02, 0x11): 'NP-P420X',  # NP-P350W
    (0xFF, 0x13, 0x01, 0x11): 'NP-P420X',  # NP-P350X
    (0xFF, 0x20, 0x03, 0x10): 'NP-P501X',  # NP-P401W
    (0xFF, 0x13, 0x00, 0x11): 'NP-P420X',  # NP-P420X
    (0xFF, 0x20, 0x02, 0x10): 'NP-P501X',  # NP-P451W
    (0xFF, 0x20, 0x01, 0x10): 'NP-P501X',  # NP-P451X
    (0xFF, 0x22, 0x02, 0x14): 'NP-P502HL',  # NP-P452H
    (0xFF, 0x22, 0x03, 0x14): 'NP-P502HL',  # NP-P452W
    (0xFF, 0x20, 0x0A, 0x15): 'NP-P554U',  # NP-P474U
    (0xFF, 0x20, 0x01, 0x15): 'NP-P554U',  # NP-P474W
    (0xFF, 0x20, 0x00, 0x10): 'NP-P501X',  # NP-P501X
    (0xFF, 0x22, 0x00, 0x14): 'NP-P502HL',  # NP-P502H
    (0xFF, 0x22, 0x00, 0x13): 'NP-P502HL',  # NP-P502HL
    (0xFF, 0x22, 0x01, 0x14): 'NP-P502HL',  # NP-P502W
    (0xFF, 0x22, 0x01, 0x13): 'NP-P502HL',  # NP-P502WL
    (0xFF, 0x33, 0x00, 0x10): 'NP-P506QL',  # NP-P506QL
    (0xFF, 0x20, 0x04, 0x15): 'NP-P603X',  # NP-P523X
    (0xFF, 0x32, 0x00, 0x10): 'NP-P605UL',  # NP-P525UL
    (0xFF, 0x32, 0x01, 0x10): 'NP-P605UL',  # NP-P525WL
    (0xFF, 0x20, 0x09, 0x15): 'NP-P554U',  # NP-P554U
    (0xFF, 0x20, 0x00, 0x15): 'NP-P554U',  # NP-P554W
    (0xFF, 0x20, 0x03, 0x15): 'NP-P603X',  # NP-P603X
    (0xFF, 0x20, 0x02, 0x15): 'NP-P554U',  # NP-P604X
    (0xFF, 0x32, 0x02, 0x10): 'NP-P605UL',  # NP-P605UL
    (0xFF, 0x15, 0x03, 0x10): 'NP-PA600X',  # NP-PA500U
    (0xFF, 0x15, 0x01, 0x10): 'NP-PA600X',  # NP-PA500X
    (0xFF, 0x21, 0x01, 0x10): 'NP-PA621U',  # NP-PA521U
    (0xFF, 0x21, 0x01, 0x11): 'NP-PA622U',  # NP-PA522U
    (0xFF, 0x15, 0x02, 0x10): 'NP-PA600X',  # NP-PA550W
    (0xFF, 0x21, 0x03, 0x10): 'NP-PA621U',  # NP-PA571W
    (0xFF, 0x21, 0x03, 0x11): 'NP-PA622U',  # NP-PA572W
    (0xFF, 0x15, 0x00, 0x10): 'NP-PA600X',  # NP-PA600X
    (0xFF, 0x21, 0x00, 0x10): 'NP-PA621U',  # NP-PA621U
    (0xFF, 0x21, 0x05, 0x10): 'NP-PA621U',  # NP-PA621X
    (0xFF, 0x21, 0x00, 0x11): 'NP-PA622U',  # NP-PA622U
    (0xFF, 0x21, 0x05, 0x11): 'NP-PA622U',  # NP-PA622X
    (0xFF, 0x2E, 0x02, 0x10): 'NP-PA803UL',  # NP-PA653U
    (0xFF, 0x2E, 0x00, 0x11): 'NP-PA803UL',  # NP-PA653UL
    (0xFF, 0x21, 0x02, 0x10): 'NP-PA621U',  # NP-PA671W
    (0xFF, 0x21, 0x02, 0x11): 'NP-PA622U',  # NP-PA672W
    (0xFF, 0x2E, 0x02, 0x11): 'NP-PA803UL',  # NP-PA703UL
    (0xFF, 0x2E, 0x05, 0x10): 'NP-PA803UL',  # NP-PA703W
    (0xFF, 0x21, 0x04, 0x10): 'NP-PA621U',  # NP-PA721X
    (0xFF, 0x21, 0x04, 0x11): 'NP-PA622U',  # NP-PA722X
    (0xFF, 0x2E, 0x01, 0x10): 'NP-PA803UL',  # NP-PA723U
    (0xFF, 0x2E, 0x00, 0x10): 'NP-PA803UL',  # NP-PA803U
    (0xFF, 0x2E, 0x01, 0x11): 'NP-PA803UL',  # NP-PA803UL
    (0xFF, 0x34, 0x01, 0x10): 'NP-PA1004UL',  # NP-PA804UL
    (0xFF, 0x2E, 0x03, 0x10): 'NP-PA803UL',  # NP-PA853W
    (0xFF, 0x2E, 0x06, 0x10): 'NP-PA803UL',  # NP-PA903X
    (0xFF, 0x34, 0x00, 0x10): 'NP-PA1004UL',  # NP-PA1004UL
    (0xFF, 0x14, 0x00, 0x11): 'NP-PE401H',  # NP-PE401H
    (0xFF, 0x20, 0x04, 0x10): 'NP-PE501X',  # NP-PE501X
    (0xFF, 0x20, 0x05, 0x15): 'NP-P603X',  # NP-PE523X
    (0xFF, 0x19, 0x00, 0x10): 'NP-PH1000U',  # NP-PH1000U
    (0xFF, 0x26, 0x01, 0x10): 'NP-PH1202HL',  # NP-PH1002HL
    (0xFF, 0x26, 0x00, 0x10): 'NP-PH1202HL',  # NP-PH1202HL
    (0xFF, 0x19, 0x00, 0x11): 'NP-PH1400U',  # NP-PH1400U
    (0xFF, 0x30, 0x01, 0x10): 'NP-PH3501QL',  # NP-PH2601QL
    (0xFF, 0x30, 0x00, 0x10): 'NP-PH3501QL',  # NP-PH3501QL
    (0x03, 0x08, 0x01, 0x11): 'NP-PX620X',  # NP-PX550W
    (0xFF, 0x27, 0x01, 0x10): 'NP-PX651X',  # NP-PX581W
    (0xFF, 0x25, 0x00, 0x10): 'NP-PX602UL',  # NP-PX602UL
    (0xFF, 0x25, 0x01, 0x10): 'NP-PX602UL',  # NP-PX602WL
    (0x03, 0x08, 0x00, 0x11): 'NP-PX620X',  # NP-PX620X
    (0xFF, 0x27, 0x00, 0x10): 'NP-PX651X',  # NP-PX651X
    (0xFF, 0x17, 0x01, 0x10): 'NP-PX750U',  # NP-PX700W
    (0xFF, 0x17, 0x00, 0x10): 'NP-PX750U',  # NP-PX750U
    (0xFF, 0x17, 0x02, 0x10): 'NP-PX750U',  # NP-PX800X
    (0xFF, 0x2C, 0x00, 0x10): 'NP-PX1004UL',  # NP-PX803UL
    (0xFF, 0x2F, 0x00, 0x10): 'NP-PX1004UL',  # NP-PX1004UL
    (0xFF, 0x31, 0x00, 0x10): 'NP-PX1005QL',  # NP-PX1005QL
    (0xFF, 0x35, 0x00, 0x10): 'NP-PX2000UL',  # NP-PX2000UL
    (0xFF, 0x14, 0x01, 0x10): 'NP-U300X',  # NP-U250X
    (0xFF, 0x14, 0x03, 0x10): 'NP-U300X',  # NP-U260W
    (0xFF, 0x14, 0x02, 0x10): 'NP-U300X',  # NP-U300X
    (0xFF, 0x14, 0x04, 0x10): 'NP-U300X',  # NP-U310W
    (0xFF, 0x28, 0x00, 0x10): 'NP-U321H',  # NP-U321H
    (0xFF, 0x13, 0x02, 0x12): 'NP-UM330X',  # NP-UM280W
    (0xFF, 0x13, 0x01, 0x12): 'NP-UM330X',  # NP-UM280X
    (0xFF, 0x20, 0x02, 0x11): 'NP-UM351W',  # NP-UM301W
    (0xFF, 0x20, 0x00, 0x11): 'NP-UM351W',  # NP-UM301X
    (0xFF, 0x13, 0x03, 0x12): 'NP-UM330X',  # NP-UM330W
    (0xFF, 0x13, 0x00, 0x12): 'NP-UM330X',  # NP-UM330X
    (0xFF, 0x20, 0x03, 0x11): 'NP-UM351W',  # NP-UM351W
    (0xFF, 0x20, 0x04, 0x11): 'NP-UM352W',  # NP-UM352W
    (0xFF, 0x20, 0x01, 0x11): 'NP-UM351W',  # NP-UM361X
    (0xFF, 0x16, 0x04, 0x10): 'NP-V230X',  # NP-V230
    (0xFF, 0x16, 0x02, 0x10): 'NP-V230X',  # NP-V230X
    (0xFF, 0x16, 0x03, 0x10): 'NP-V230X',  # NP-V260
    (0xFF, 0x16, 0x07, 0x10): 'NP-V260R',  # NP-V260R
    (0xFF, 0x16, 0x06, 0x10): 'NP-V300X',  # NP-V260W
    (0xFF, 0x16, 0x01, 0x10): 'NP-V300X',  # NP-V260X
    (0xFF, 0x16, 0x09, 0x10): 'NP-V311W',  # NP-V281W
    (0xFF, 0x16, 0x05, 0x10): 'NP-V300X',  # NP-V300W
    (0xFF, 0x16, 0x00, 0x10): 'NP-V300X',  # NP-V300X
    (0xFF, 0x2A, 0x04, 0x10): 'NP-V332X',  # NP-V302H
    (0xFF, 0x2A, 0x03, 0x10): 'NP-V332X',  # NP-V302W
    (0xFF, 0x2A, 0x02, 0x10): 'NP-V332X',  # NP-V302X
    (0xFF, 0x16, 0x08, 0x10): 'NP-V311W',  # NP-V311W
    (0xFF, 0x16, 0x0A, 0x10): 'NP-V311W',  # NP-V311X
    (0xFF, 0x2A, 0x01, 0x10): 'NP-V332X',  # NP-V332W
    (0xFF, 0x2A, 0x00, 0x10): 'NP-V332X',  # NP-V332X
    (0xFF, 0x16, 0x05, 0x11): 'NP-VE280X',  # NP-VE280
    (0xFF, 0x16, 0x02, 0x11): 'NP-VE280X',  # NP-VE280X
    (0xFF, 0x16, 0x04, 0x11): 'NP-VE281X',  # NP-VE281
    (0xFF, 0x16, 0x01, 0x11): 'NP-VE281X',  # NP-VE281X
    (0xFF, 0x2B, 0x01, 0x10): 'NP-VE303X',  # NP-VE303
    (0xFF, 0x2B, 0x00, 0x10): 'NP-VE303X',  # NP-VE303X
}

# How the Set Input picker names each input word.
INPUT_LABELS: dict[str, str] = {
    "computer": "Computer", "computer2": "Computer 2", "computer3": "Computer 3",
    "bnc": "BNC", "bnc_cv": "BNC (CV)", "bnc_yc": "BNC (Y/C)",
    "video": "Video", "s-video": "S-Video", "component": "Component",
    "hdmi1": "HDMI 1", "hdmi2": "HDMI 2",
    "displayport": "DisplayPort", "displayport2": "DisplayPort 2",
    "slot": "Slot", "stereo_dvi": "Stereo DVI", "dvi-d": "DVI-D",
    "viewer": "Viewer", "usb_a": "USB-A", "usb_b": "USB-B",
    "usb_display": "USB Display", "apps": "Apps",
    "network": "Network", "lan": "LAN", "ethernet": "Ethernet",
    "hdbaset": "HDBaseT",
    "sdi1": "SDI 1", "sdi2": "SDI 2", "sdi3": "SDI 3", "sdi4": "SDI 4",
}

# The picker for a model the tables do not list: the general table's inputs.
GENERAL_INPUTS = [
    "hdmi1", "hdmi2", "computer", "computer2", "displayport", "hdbaset",
    "lan", "usb_a", "video", "s-video", "component", "dvi-d",
]

# A word one family's table holds under another name for the same input.
_INPUT_SYNONYMS: dict[str, tuple[str, ...]] = {
    "vga": ("computer",),
    "dp": ("displayport",),
    "hdmi": ("hdmi1",),
    "hdmi_legacy": ("hdmi1",),
    "hdmi2_legacy": ("hdmi2",),
    "usb_a": ("viewer",),
    "viewer": ("usb_a",),
    "lan": ("network", "ethernet"),
    "network": ("lan", "ethernet"),
    "ethernet": ("lan", "network"),
}


# 050. REMOTE KEY CODE — common key codes
REMOTE_KEYS: dict[str, tuple[int, int]] = {
    "power_on": (0x02, 0x00),
    "power_off": (0x03, 0x00),
    "auto_adjust": (0x05, 0x00),
    "menu": (0x06, 0x00),
    "up": (0x07, 0x00),
    "down": (0x08, 0x00),
    "right": (0x09, 0x00),
    "left": (0x0A, 0x00),
    "enter": (0x0B, 0x00),
    "exit": (0x0C, 0x00),
    "help": (0x0D, 0x00),
    "magnify_up": (0x0F, 0x00),
    "magnify_down": (0x10, 0x00),
    "mute": (0x13, 0x00),
    "picture": (0x29, 0x00),
    "computer1": (0x4B, 0x00),
    "computer2": (0x4C, 0x00),
    "video1": (0x4F, 0x00),
    "s-video1": (0x51, 0x00),
    "volume_up": (0x84, 0x00),
    "volume_down": (0x85, 0x00),
    "freeze": (0x8A, 0x00),
    "aspect": (0xA3, 0x00),
    "source": (0xD7, 0x00),
    "eco_mode": (0xEE, 0x00),
}

MIN_CMD_DELAY = 0.6

# 060-1 GAIN REQUEST targets. The projector's 060-1 *response* does not echo
# which target it was asked for, so the driver records the request order and
# matches replies to it (see _query_gains / _pending_gain). Queries are always
# sent as a fixed-order group, so a lost reply can only desync within one group,
# self-healed by the next group's reset.
GAIN_VOLUME = 0x05
GAIN_BRIGHTNESS = 0x00
GAIN_CONTRAST = 0x01


# --- Protocol helpers ---

def _input_options(words: list[str]) -> str:
    """The Set Input picker's list, as the JSON its state variable holds."""
    return json.dumps([{"value": w, "label": INPUT_LABELS.get(w, w)} for w in words])


def _input_word(choice: str) -> str:
    """Set Input's word for a choice given as a word or as its picker label."""
    lowered = choice.strip().lower()
    for word, label in INPUT_LABELS.items():
        if label.lower() == lowered:
            return word
    return lowered


def _family_input_code(word: str, family: str) -> int | None:
    """The code ``family`` switches to ``word`` with, or None when it has no
    such input."""
    terminals = _INPUT_FAMILIES[family][0]
    for name in (word, *_INPUT_SYNONYMS.get(word, ())):
        if name in terminals:
            return terminals[name]
    return None


def _input_from_signal(
    type_1: int, type_2: int, family: str | None = None
) -> str | None:
    """Set Input's word for the input a status reply names, or None when it
    names none (no source input, or a pair not known). A known model family
    is read from its own table; any other model from the general one."""
    if family is not None:
        return _INPUT_FAMILIES[family][1].get((type_1, type_2))
    if (type_1, type_2) in SIGNAL_PAIRS:
        return SIGNAL_PAIRS[(type_1, type_2)]
    category = SIGNAL_TYPE_2.get(type_2)
    if category in (None, "none"):
        return None
    if category == "hdmi":
        return f"hdmi{type_1}" if 1 <= type_1 <= 2 else "hdmi1"
    if category == "computer":
        return f"computer{type_1}" if type_1 > 1 else "computer"
    return category


def _build_packet(header: int, cmd: int, data: bytes = b"") -> bytes:
    body = bytes([header, cmd, 0x00, 0x00, len(data)]) + data
    return body + bytes([checksum_sum(body)])


def _parse_nec_frame(buffer: bytes) -> tuple[bytes | None, bytes]:
    """Extract one NEC response frame from a byte buffer."""
    start = -1
    for i, b in enumerate(buffer):
        if b in VALID_RESP_HEADERS:
            start = i
            break
    if start == -1:
        return None, b""
    if start > 0:
        buffer = buffer[start:]
    if len(buffer) < 6:
        return None, buffer
    data_len = buffer[4]
    total_len = 5 + data_len + 1
    if len(buffer) < total_len:
        return None, buffer
    frame = buffer[: total_len - 1]
    expected_cs = checksum_sum(frame)
    actual_cs = buffer[total_len - 1]
    if expected_cs != actual_cs:
        log.warning(
            f"NEC checksum mismatch: expected 0x{expected_cs:02X}, "
            f"got 0x{actual_cs:02X}, skipping byte"
        )
        return None, buffer[1:]
    return frame, buffer[total_len:]


class SharpNECProjectorDriver(BaseDriver):
    """Sharp NEC binary protocol driver for projectors."""

    DRIVER_INFO = {
        "id": "sharp_nec_projector",
        "name": "Sharp NEC Projector",
        "manufacturer": "Sharp NEC",
        "category": "projector",
        "version": "2.7.0",
        "author": "OpenAVC",
        # The connection lifecycle hooks this driver overrides landed in 0.24.0.
        "min_platform_version": "0.25.0",
        "description": (
            "Controls Sharp NEC projectors via the NEC binary control "
            "protocol over TCP. Compatible with P, PA, PE, PV, PX, ME, "
            "and M series projectors."
        ),
        "source_url": "https://assets.sharpnecdisplays.us/documents/miscellaneous/pj-control-command-codes.pdf",
        "tags": ["projector", "binary-protocol"],
        "verified": True,
        "simulated": True,
        "protocols": ["nec_binary"],
        "ports": [7142],
        "compatible_models": [
            {
                "manufacturer": "Sharp NEC",
                "models": ["NP-PE456USL"],
                "confidence": "full",
                "notes": "Verified on hardware.",
            },
            {
                "manufacturer": "Sharp NEC",
                "models": [
                    "P series projectors",
                    "PA series projectors",
                    "PE series projectors",
                    "PV series projectors",
                    "PX series projectors",
                    "ME series projectors",
                    "M series projectors",
                ],
                "confidence": "untested",
                "notes": "Per NEC protocol manual. Specific models like NP-P506QL fall under P series.",
            },
        ],
        "transport": "tcp",
        "help": {
            "overview": (
                "Full-featured Sharp NEC projector control using the "
                "proprietary binary protocol on TCP port 7142. Power, input "
                "selection, picture/sound/OSD mute, freeze, shutter, volume, "
                "brightness, contrast, sharpness, aspect ratio, eco mode, "
                "lens control (zoom/focus/shift), lens memory presets, "
                "lamp/laser hours, filter hours, and detailed error status."
            ),
            "setup": (
                "1. Connect the projector to the network\n"
                "2. Enable LAN control in the projector's network settings\n"
                "3. Assign a static IP address to the projector\n"
                "4. Default control port is 7142\n"
                "5. This driver can coexist with PJLink (port 4352)\n"
                "6. Set Standby Mode to 'Network Standby' or 'Sleep' to "
                "allow power-on via network\n"
                "7. The inputs a projector has vary by model; Set Input "
                "sends nothing for one this model does not have"
            ),
        },
        "discovery": {
            # Active fingerprint: the NEC binary control port (7142) answers a
            # 305-3 BASIC INFORMATION request (00 BF 00 00 01 02 C2) with a
            # success frame that starts 20 BF (status-ok header + echoed cmd).
            # NEC/Sharp projectors also support PJLink (claimed by
            # pjlink_class1); the OUI + manufacturer-alias hints surface this
            # brand-specific driver as a candidate for the richer NEC command
            # set even when only a PJLink/ARP signal is seen.
            "tcp_probe": {
                "port": 7142,
                "send_hex": "00bf00000102c2",
                "expect_hex": "20bf",
                "extract_manufacturer": "Sharp NEC",
            },
            "port_open": [7142],
            "oui": [
                "00:30:13",   # NEC Corporation (Fuchu — display/PC division)
                "00:60:b9",   # NEC Platforms (Kawasaki — display platforms)
                "8c:52:19",   # Sharp Corporation (post-merger Sharp NEC PE/PA series)
            ],
            # Manufacturer strings the projector returns to PJLink
            # ``%1MNFR?`` (and similar generic-probe responses). Lets the
            # matcher prefer this driver over plain pjlink_class1 even
            # when the device's OUI isn't catalogued.
            "manufacturer_alias": ["NEC", "Sharp NEC", "Sharp"],
        },
        "default_config": {
            "host": "",
            "port": 7142,
            "poll_interval": 15,
        },
        "config_schema": {
            "host": {
                "type": "string",
                "required": True,
                "label": "IP Address",
            },
            "port": {
                "type": "integer",
                "default": 7142,
                "label": "Port",
            },
            "poll_interval": {
                "type": "integer",
                "default": 15,
                "min": 0,
                "label": "Poll Interval (sec)",
                "help": "How often to query projector status. 0 to disable.",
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
                "label": "Input Source",
            },
            "picture_mute": {
                "type": "boolean",
                "label": "Picture Mute",
            },
            "sound_mute": {
                "type": "boolean",
                "label": "Sound Mute",
            },
            "onscreen_mute": {
                "type": "boolean",
                "label": "On-Screen Mute",
            },
            "freeze": {
                "type": "boolean",
                "label": "Freeze",
            },
            "shutter": {
                "type": "boolean",
                "label": "Shutter Closed",
            },
            "volume": {
                "type": "integer",
                "label": "Volume",
            },
            "brightness": {
                "type": "integer",
                "label": "Brightness",
            },
            "contrast": {
                "type": "integer",
                "label": "Contrast",
            },
            "eco_mode": {
                "type": "string",
                "label": "Eco Mode",
            },
            "lamp_hours": {
                "type": "integer",
                "label": "Light Source Hours",
            },
            "lamp_life_remaining": {
                "type": "integer",
                "label": "Light Source Life (%)",
            },
            "filter_hours": {
                "type": "integer",
                "label": "Filter Hours",
            },
            "model_name": {
                "type": "string",
                "label": "Model Name",
            },
            "input_options": {
                "type": "string",
                "label": "Input Options (picker)",
                "help": (
                    "JSON list of the inputs this projector's model has, in "
                    "the Input reading's words. Backs the Set Input dropdown."
                ),
            },
            "serial_number": {
                "type": "string",
                "label": "Serial Number",
            },
            "error_status": {
                "type": "string",
                "label": "Error Status",
            },
        },
        "commands": {
            "power_on": {
                "label": "Power On",
                "params": {},
                "help": "Turn on the projector.",
            },
            "power_off": {
                "label": "Power Off",
                "params": {},
                "help": "Turn off the projector (standby).",
            },
            "set_input": {
                "label": "Set Input",
                "params": {
                    "input": {
                        "type": "string",
                        "required": True,
                        "options_state": "input_options",
                        "help": (
                            "Choose one of this projector's inputs. The list "
                            "follows the model the projector reports; an "
                            "input this model does not have is not sent."
                        ),
                    },
                },
                "help": "Switch the projector's active input source.",
            },
            "picture_mute_on": {
                "label": "Picture Mute On",
                "params": {},
                "help": "Blank the projected image.",
            },
            "picture_mute_off": {
                "label": "Picture Mute Off",
                "params": {},
                "help": "Restore the projected image.",
            },
            "sound_mute_on": {
                "label": "Sound Mute On",
                "params": {},
                "help": "Mute the built-in speaker.",
            },
            "sound_mute_off": {
                "label": "Sound Mute Off",
                "params": {},
                "help": "Unmute the built-in speaker.",
            },
            "onscreen_mute_on": {
                "label": "OSD Mute On",
                "params": {},
                "help": "Hide on-screen display overlays.",
            },
            "onscreen_mute_off": {
                "label": "OSD Mute Off",
                "params": {},
                "help": "Show on-screen display overlays.",
            },
            "freeze_on": {
                "label": "Freeze On",
                "params": {},
                "help": "Freeze the currently displayed image.",
            },
            "freeze_off": {
                "label": "Freeze Off",
                "params": {},
                "help": "Resume live display.",
            },
            "shutter_close": {
                "label": "Shutter Close",
                "params": {},
                "help": "Close the lens shutter (blocks all light).",
            },
            "shutter_open": {
                "label": "Shutter Open",
                "params": {},
                "help": "Open the lens shutter.",
            },
            "volume_set": {
                "label": "Set Volume",
                "params": {
                    "level": {
                        "type": "integer",
                        "min": 0,
                        "max": 63,
                        "required": True,
                        "help": "Absolute volume level.",
                    },
                },
                "help": "Set the speaker volume.",
            },
            "brightness_set": {
                "label": "Set Brightness",
                "params": {
                    "level": {
                        "type": "integer",
                        "required": True,
                        "help": "Absolute brightness value.",
                    },
                },
                "help": "Set picture brightness.",
            },
            "contrast_set": {
                "label": "Set Contrast",
                "params": {
                    "level": {
                        "type": "integer",
                        "required": True,
                        "help": "Absolute contrast value.",
                    },
                },
                "help": "Set picture contrast.",
            },
            "sharpness_set": {
                "label": "Set Sharpness",
                "params": {
                    "level": {
                        "type": "integer",
                        "required": True,
                        "help": "Absolute sharpness value.",
                    },
                },
                "help": "Set picture sharpness.",
            },
            "aspect_set": {
                "label": "Set Aspect Ratio",
                "params": {
                    "aspect": {
                        "type": "integer", "label": "Aspect Code",
                        "required": True,
                        "help": (
                            "Aspect code. Common values vary by model. "
                            "Refer to the projector's aspect settings."
                        ),
                    },
                },
                "help": "Set the display aspect ratio.",
            },
            "eco_mode_set": {
                "label": "Set Eco Mode",
                "params": {
                    "mode": {
                        "type": "integer", "label": "Mode Code",
                        "required": True,
                        "help": (
                            "Eco/light mode value. Values vary by model."
                        ),
                    },
                },
                "help": "Set the eco / light mode.",
            },
            "lens_zoom": {
                "label": "Lens Zoom",
                "params": {
                    "direction": {
                        "type": "enum",
                        "values": ["in", "out", "stop"],
                        "required": True,
                    },
                },
                "help": "Drive the motorized zoom. Send 'stop' to halt.",
            },
            "lens_focus": {
                "label": "Lens Focus",
                "params": {
                    "direction": {
                        "type": "enum",
                        "values": ["near", "far", "stop"],
                        "required": True,
                    },
                },
                "help": "Drive the motorized focus. Send 'stop' to halt.",
            },
            "lens_shift_h": {
                "label": "Lens Shift H",
                "params": {
                    "direction": {
                        "type": "enum",
                        "values": ["left", "right", "stop"],
                        "required": True,
                    },
                },
                "help": "Drive horizontal lens shift. Send 'stop' to halt.",
            },
            "lens_shift_v": {
                "label": "Lens Shift V",
                "params": {
                    "direction": {
                        "type": "enum",
                        "values": ["up", "down", "stop"],
                        "required": True,
                    },
                },
                "help": "Drive vertical lens shift. Send 'stop' to halt.",
            },
            "lens_memory_load": {
                "label": "Lens Memory Load",
                "params": {},
                "help": "Move the lens to the stored memory position.",
            },
            "lens_memory_save": {
                "label": "Lens Memory Save",
                "params": {},
                "help": "Store the current lens position to memory.",
            },
            "auto_adjust": {
                "label": "Auto Adjust",
                "params": {},
                "help": "Automatically adjust the image to the input signal.",
            },
            "remote_key": {
                "label": "Send Remote Key",
                "params": {
                    "key": {
                        "type": "enum",
                        "values": sorted(REMOTE_KEYS.keys()),
                        "required": True,
                        "help": "Remote control key name to emulate.",
                    },
                },
                "help": (
                    "Emulate an IR remote button press. Use this for "
                    "functions not covered by other commands."
                ),
            },
            "refresh": {
                "label": "Refresh Status",
                "params": {},
                "help": "Query all projector status immediately.",
            },
        },
        # Values the projector persists and reports back. Volume / brightness /
        # contrast read back via 060-1 GAIN (the read-back was fixed in v2.5.0 —
        # see _query_gains); eco mode via 097-8. Each gets the editable-field +
        # offline-pending-queue treatment on top of the transient set command
        # (dual surface). set_device_setting routes to that command. Aspect is
        # NOT a setting: the NEC protocol exposes an aspect setter but no aspect
        # read-back this driver can poll, so it stays a fire-and-forget command.
        "device_settings": {
            "volume": {
                "type": "integer",
                "min": 0,
                "max": 63,
                "label": "Volume",
                "help": "Speaker volume, 0-63.",
                "state_key": "volume",
                "default": 30,
                "setup": False,
            },
            "brightness": {
                "type": "integer",
                "label": "Brightness",
                "help": "Picture brightness. The value range is model-dependent.",
                "state_key": "brightness",
                "default": 50,
                "setup": False,
            },
            "contrast": {
                "type": "integer",
                "label": "Contrast",
                "help": "Picture contrast. The value range is model-dependent.",
                "state_key": "contrast",
                "default": 50,
                "setup": False,
            },
            "eco_mode": {
                "type": "string",
                "label": "Eco / Light Mode",
                "help": (
                    "Eco / light-source mode code. Values are model-dependent "
                    "(commonly 0 = Off / Normal, higher = more power saving)."
                ),
                "state_key": "eco_mode",
                "default": "0",
                "setup": False,
            },
        },
        # High-use one-tap controls.
        "quick_actions": [
            "power_on", "power_off", "picture_mute_on", "picture_mute_off",
        ],
    }

    def __init__(
        self,
        device_id: str,
        config: dict[str, Any],
        state,
        events,
    ):
        self._last_cmd_time: float = 0.0
        self._transition_task: asyncio.Task | None = None
        self._poll_count: int = 0
        # Names of the GAIN targets queried, in send order — the 060-1 response
        # doesn't echo its target, so replies are matched to this queue.
        self._pending_gain: list[str] = []
        # The model family the 305-1 reply named, whose tables name the
        # inputs; None until it answers, or for a model not listed.
        self._input_family: str | None = None
        # Whether a 305-1 reply has come this session; asked again on the
        # slow poll until one does.
        self._base_model_read = False
        super().__init__(device_id, config, state, events)

    # --- Transport hooks ---

    def _create_frame_parser(self) -> Optional[FrameParser]:
        return CallableFrameParser(_parse_nec_frame)

    def _resolve_delimiter(self) -> Optional[bytes]:
        return None

    # --- Internal helpers ---

    async def _send(self, header: int, cmd: int, data: bytes = b"") -> None:
        if not self.transport or not self.transport.connected:
            raise ConnectionError(f"[{self.device_id}] Not connected")
        loop = asyncio.get_event_loop()
        elapsed = loop.time() - self._last_cmd_time
        if elapsed < MIN_CMD_DELAY:
            await asyncio.sleep(MIN_CMD_DELAY - elapsed)
        packet = _build_packet(header, cmd, data)
        await self.transport.send(packet)
        self._last_cmd_time = loop.time()
        log.debug(f"[{self.device_id}] TX: {packet.hex(' ')}")

    async def _picture_adjust(
        self, target: int, value: int, relative: bool = False
    ) -> None:
        """030-1. PICTURE ADJUST — brightness, contrast, color, hue, sharpness.
        target: 00=brightness, 01=contrast, 02=color, 03=hue, 04=sharpness
        """
        mode = 0x01 if relative else 0x00
        lo = value & 0xFF
        hi = (value >> 8) & 0xFF
        await self._send(
            0x03, CMD_ADJUST,
            bytes([target, 0xFF, mode, lo, hi]),
        )

    async def _query_basic_info(self) -> None:
        """Query 305-3 BASIC INFO to refresh power, input, mutes, freeze."""
        await self._send(0x00, CMD_BASIC_INFO, bytes([0x02]))

    async def _set_input(self, word: str) -> None:
        """Switch to ``word`` with this model's code for it; send nothing for
        an input this model does not have."""
        if self._input_family is not None:
            code = _family_input_code(word, self._input_family)
        else:
            code = INPUT_CODES.get(word)
        if code is None:
            log.warning(f"[{self.device_id}] No input '{word}' on this projector")
            return
        await self._send(0x02, CMD_INPUT_SELECT, bytes([0x01, code]))
        await self._query_basic_info()

    async def _query_gains(self) -> None:
        """Read volume / brightness / contrast (060-1 GAIN).

        The 060-1 response doesn't echo which target it answered, so we send the
        three queries in a fixed order and record that order in ``_pending_gain``;
        each reply pops the head and updates the matching state var. Resetting the
        queue here (rather than appending) means a lost reply desyncs at most one
        group and self-heals on the next call.
        """
        self._pending_gain = ["volume", "brightness", "contrast"]
        await self._send(0x03, CMD_GAIN_REQ, bytes([GAIN_VOLUME, 0x00, 0x00]))
        await self._send(0x03, CMD_GAIN_REQ, bytes([GAIN_BRIGHTNESS, 0x00, 0x00]))
        await self._send(0x03, CMD_GAIN_REQ, bytes([GAIN_CONTRAST, 0x00, 0x00]))

    async def _lens_drive(self, target: int, direction: int) -> None:
        """053. LENS CONTROL — timed continuous drive.
        target: 00=zoom, 01=focus, 02=shift_h, 03=shift_v
        direction: 00=stop, 7F=plus_continuous, 81=minus_continuous
        """
        await self._send(0x02, CMD_LENS_CTRL, bytes([target, direction]))

    def _start_transition_monitor(self) -> None:
        """Poll BASIC INFO during power transitions to detect completion."""
        if self._transition_task and not self._transition_task.done():
            self._transition_task.cancel()

        async def _monitor() -> None:
            try:
                for _ in range(30):
                    await asyncio.sleep(3.0)
                    power = self.get_state("power")
                    if power in ("on", "off"):
                        log.info(
                            f"[{self.device_id}] Power transition complete: "
                            f"{power}"
                        )
                        return
                    await self._send(0x00, CMD_BASIC_INFO, bytes([0x02]))
                log.warning(
                    f"[{self.device_id}] Power transition monitor timed out"
                )
            except (asyncio.CancelledError, ConnectionError):
                pass

        self._transition_task = asyncio.create_task(_monitor())

    # --- Connection lifecycle ---

    async def _initial_sync(self) -> None:
        self._pending_gain.clear()
        try:
            # Base model type first (305-1): it names the model family whose
            # tables the status reply's input is read from. Until it answers,
            # the picker offers the general table's inputs.
            self.set_state("input_options", _input_options(GENERAL_INPUTS))
            await self._send(0x00, CMD_BASIC_INFO, bytes([0x00]))
            # Basic status — power, input, mutes, freeze (305-3)
            await self._send(0x00, CMD_BASIC_INFO, bytes([0x02]))
            # Error status (009)
            await self._send(0x00, CMD_ERROR_STATUS)
            # Lamp hours (037-4, content=01 usage time)
            await self._send(0x03, CMD_LAMP_INFO, bytes([0x00, 0x01]))
            # Lamp remaining life (037-4, content=04 remaining %)
            await self._send(0x03, CMD_LAMP_INFO, bytes([0x00, 0x04]))
            # Filter hours (037-3)
            await self._send(0x03, CMD_FILTER_INFO)
            # Eco mode (097-8)
            await self._send(0x03, CMD_ECO_REQ, bytes([0x07]))
            # Model name (078-5)
            await self._send(0x00, CMD_STATUS_78, bytes([0x04]))
            # Serial number (305-2)
            await self._send(0x00, CMD_BASIC_INFO, bytes([0x01, 0x06]))
            # Read current volume / brightness / contrast (060-1)
            await self._query_gains()
        except ConnectionError:
            log.warning(f"[{self.device_id}] Initial status queries failed")

    async def _close_session(self) -> None:
        if self._transition_task and not self._transition_task.done():
            self._transition_task.cancel()
            try:
                await self._transition_task
            except asyncio.CancelledError:
                pass
        self._transition_task = None
        self._pending_gain.clear()
        self._input_family = None
        self._base_model_read = False

    # --- Command interface ---

    async def send_command(
        self, command: str, params: dict[str, Any] | None = None
    ) -> Any:
        params = params or {}

        match command:
            # --- Power ---
            case "power_on":
                self.set_state("power", "warming")
                await self._send(0x02, CMD_POWER_ON)
                self._start_transition_monitor()
            case "power_off":
                self.set_state("power", "cooling")
                await self._send(0x02, CMD_POWER_OFF)
                self._start_transition_monitor()

            # --- Input ---
            case "set_input":
                await self._set_input(_input_word(str(params.get("input", ""))))

            # --- Mute ---
            case "picture_mute_on":
                await self._send(0x02, CMD_PICTURE_MUTE_ON)
                await self._query_basic_info()
            case "picture_mute_off":
                await self._send(0x02, CMD_PICTURE_MUTE_OFF)
                await self._query_basic_info()
            case "sound_mute_on":
                await self._send(0x02, CMD_SOUND_MUTE_ON)
                await self._query_basic_info()
            case "sound_mute_off":
                await self._send(0x02, CMD_SOUND_MUTE_OFF)
                await self._query_basic_info()
            case "onscreen_mute_on":
                await self._send(0x02, CMD_OSD_MUTE_ON)
                await self._query_basic_info()
            case "onscreen_mute_off":
                await self._send(0x02, CMD_OSD_MUTE_OFF)
                await self._query_basic_info()

            # --- Freeze ---
            case "freeze_on":
                await self._send(0x01, CMD_FREEZE, bytes([0x01]))
                await self._query_basic_info()
            case "freeze_off":
                await self._send(0x01, CMD_FREEZE, bytes([0x02]))
                await self._query_basic_info()

            # --- Shutter ---
            case "shutter_close":
                await self._send(0x02, CMD_SHUTTER_CLOSE)
            case "shutter_open":
                await self._send(0x02, CMD_SHUTTER_OPEN)

            # --- Volume ---
            case "volume_set":
                level = max(0, min(63, int(params.get("level", 0))))
                await self._send(
                    0x03, CMD_ADJUST,
                    bytes([0x05, 0x00, 0x00, level & 0xFF, (level >> 8) & 0xFF]),
                )

            # --- Picture adjust ---
            case "brightness_set":
                await self._picture_adjust(0x00, int(params.get("level", 0)))
            case "contrast_set":
                await self._picture_adjust(0x01, int(params.get("level", 0)))
            case "sharpness_set":
                await self._picture_adjust(0x04, int(params.get("level", 0)))

            # --- Aspect ---
            case "aspect_set":
                val = int(params.get("aspect", 0))
                await self._send(
                    0x03, CMD_ADJUST,
                    bytes([0x18, 0x00, 0x00, val & 0xFF, 0x00]),
                )

            # --- Eco mode ---
            case "eco_mode_set":
                mode = int(params.get("mode", 0))
                await self._send(
                    0x03, CMD_ECO_SET, bytes([0x07, mode & 0xFF])
                )

            # --- Lens ---
            case "lens_zoom":
                d = params.get("direction", "stop")
                await self._lens_drive(
                    0x00,
                    {"in": 0x7F, "out": 0x81, "stop": 0x00}.get(d, 0x00),
                )
            case "lens_focus":
                d = params.get("direction", "stop")
                await self._lens_drive(
                    0x01,
                    {"far": 0x7F, "near": 0x81, "stop": 0x00}.get(d, 0x00),
                )
            case "lens_shift_h":
                d = params.get("direction", "stop")
                await self._lens_drive(
                    0x02,
                    {"right": 0x7F, "left": 0x81, "stop": 0x00}.get(d, 0x00),
                )
            case "lens_shift_v":
                d = params.get("direction", "stop")
                await self._lens_drive(
                    0x03,
                    {"up": 0x7F, "down": 0x81, "stop": 0x00}.get(d, 0x00),
                )
            case "lens_memory_load":
                await self._send(0x02, CMD_LENS_MEMORY, bytes([0x00]))
            case "lens_memory_save":
                await self._send(0x02, CMD_LENS_MEMORY, bytes([0x01]))

            # --- Auto adjust ---
            case "auto_adjust":
                await self._send(
                    0x02, CMD_REMOTE_KEY, bytes([0x05, 0x00])
                )

            # --- Remote key ---
            case "remote_key":
                key_name = params.get("key", "")
                key_code = REMOTE_KEYS.get(key_name)
                if key_code:
                    await self._send(
                        0x02, CMD_REMOTE_KEY,
                        bytes([key_code[0], key_code[1]]),
                    )
                else:
                    log.warning(
                        f"[{self.device_id}] Unknown remote key '{key_name}'"
                    )

            # --- Refresh ---
            case "refresh":
                await self.poll()

            case _:
                log.warning(f"[{self.device_id}] Unknown command: {command}")

    # --- Device settings ---

    async def set_device_setting(self, key: str, value: Any) -> Any:
        """Write a device setting by routing to its transient set command, then
        re-read so the setting's state_key reflects the on-device value.
        """
        if key == "volume":
            await self.send_command("volume_set", {"level": int(value)})
            await self._query_gains()
        elif key == "brightness":
            await self.send_command("brightness_set", {"level": int(value)})
            await self._query_gains()
        elif key == "contrast":
            await self.send_command("contrast_set", {"level": int(value)})
            await self._query_gains()
        elif key == "eco_mode":
            await self.send_command("eco_mode_set", {"mode": int(value)})
            await self._send(0x03, CMD_ECO_REQ, bytes([0x07]))
        else:
            raise ValueError(f"Unknown device setting: {key}")

    # --- Response parsing ---

    async def on_data_received(self, data: bytes) -> None:
        if len(data) < 5:
            return

        header = data[0]
        cmd = data[1]
        data_len = data[4]
        payload = data[5 : 5 + data_len] if data_len > 0 else b""

        if header in RESP_ERR:
            # Keep the GAIN correlation queue aligned: an error reply to a
            # 060-1 query still consumes its slot.
            if cmd == CMD_GAIN_REQ and self._pending_gain:
                self._pending_gain.pop(0)
            err1 = payload[0] if len(payload) > 0 else 0
            err2 = payload[1] if len(payload) > 1 else 0
            if err1 == 0x02 and err2 == 0x0D:
                log.debug(
                    f"[{self.device_id}] cmd 0x{cmd:02X} rejected (power off)"
                )
            elif err1 == 0x00 and err2 == 0x01:
                log.debug(
                    f"[{self.device_id}] cmd 0x{cmd:02X} not supported "
                    f"by this model"
                )
            else:
                log.warning(
                    f"[{self.device_id}] Error cmd=0x{cmd:02X} "
                    f"ERR1=0x{err1:02X} ERR2=0x{err2:02X}"
                )
            return

        if header == 0x22:
            self._handle_control_ack(cmd, payload)
        elif header == 0x21:
            self._handle_freeze_ack(cmd, payload)
        elif header == 0x20:
            self._handle_status_response(cmd, payload)
        elif header == 0x23:
            self._handle_query_response(cmd, payload)

    def _handle_control_ack(self, cmd: int, payload: bytes) -> None:
        if cmd == CMD_INPUT_SELECT:
            ok = payload[0] == 0x00 if payload else True
            if ok:
                log.debug(f"[{self.device_id}] Input switch OK")
            else:
                log.warning(
                    f"[{self.device_id}] Input switch failed (no signal)"
                )
        elif cmd == CMD_SHUTTER_CLOSE:
            self.set_state("shutter", True)
        elif cmd == CMD_SHUTTER_OPEN:
            self.set_state("shutter", False)
        elif cmd == CMD_LENS_MEMORY:
            op = payload[0] if payload else 0xFF
            result = payload[1] if len(payload) > 1 else 0xFF
            op_name = {0x00: "load", 0x01: "save", 0x02: "reset"}.get(op, "?")
            if result == 0x00:
                log.info(f"[{self.device_id}] Lens memory {op_name} OK")
            else:
                log.warning(f"[{self.device_id}] Lens memory {op_name} failed")
        else:
            log.debug(f"[{self.device_id}] ACK cmd=0x{cmd:02X}")

    def _handle_freeze_ack(self, cmd: int, payload: bytes) -> None:
        if cmd == CMD_FREEZE and payload:
            if payload[0] == 0x00:
                log.debug(f"[{self.device_id}] Freeze command OK")
            else:
                log.warning(f"[{self.device_id}] Freeze command failed")

    def _handle_status_response(self, cmd: int, payload: bytes) -> None:
        """Handle 20h responses (status queries)."""
        if cmd == CMD_BASIC_INFO and payload:
            self._handle_305_reply(payload)

        elif cmd == CMD_STATUS_78 and len(payload) >= 16:
            # Model name (078-5) — 32 bytes of NUL-terminated string
            name = (
                payload.rstrip(b"\x00")
                .decode("ascii", errors="ignore")
                .strip()
            )
            if name and name.isprintable():
                self.set_state("model_name", name)
                log.info(f"[{self.device_id}] Model: {name}")

        elif cmd == CMD_ERROR_STATUS:
            self._parse_error_status(payload)

        else:
            log.debug(
                f"[{self.device_id}] Status 0x{cmd:02X} ({len(payload)}B)"
            )

    def _handle_305_reply(self, payload: bytes) -> None:
        """A 305-x reply, told apart by the sub-request it echoes first:
        02h BASIC INFO, 01h serial number, 00h base model type."""
        sub = payload[0]
        if sub == 0x02 and len(payload) >= 10:
            self._parse_basic_info(payload)
        elif sub == 0x01 and len(payload) >= 4:
            # 305-2 Serial number: payload = [01, 06, ...serial...]
            serial = (
                payload[2:]
                .rstrip(b"\x00")
                .decode("ascii", errors="ignore")
                .strip()
            )
            if serial:
                self.set_state("serial_number", serial)
                log.info(f"[{self.device_id}] Serial: {serial}")
        elif sub == 0x00 and len(payload) >= 14:
            self._note_base_model(payload)

    def _handle_query_response(self, cmd: int, payload: bytes) -> None:
        """Handle 23h responses (adjust/query)."""

        # 037-4 Lamp info (4-byte little-endian seconds in DATA03-06)
        if cmd == CMD_LAMP_INFO and len(payload) >= 6:
            content = payload[1]
            value = (
                payload[2]
                | (payload[3] << 8)
                | (payload[4] << 16)
                | (payload[5] << 24)
            )
            if content == 0x01:
                hours = value // 3600
                self.set_state("lamp_hours", hours)
                log.info(f"[{self.device_id}] Light source: {hours}h")
            elif content == 0x04:
                self.set_state("lamp_life_remaining", value)
                log.info(f"[{self.device_id}] Light source life: {value}%")

        # 037-3 Filter info (4-byte little-endian seconds in DATA01-04)
        elif cmd == CMD_FILTER_INFO and len(payload) >= 4:
            seconds = (
                payload[0]
                | (payload[1] << 8)
                | (payload[2] << 16)
                | (payload[3] << 24)
            )
            hours = seconds // 3600
            self.set_state("filter_hours", hours)
            log.info(f"[{self.device_id}] Filter: {hours}h")

        # 060-1 Gain parameter (brightness/contrast/volume read). The response
        # doesn't echo its target, so pop the head of the pending-query queue
        # (populated in send order by _query_gains) to know which one this is.
        elif cmd == CMD_GAIN_REQ and len(payload) >= 9:
            target = self._pending_gain.pop(0) if self._pending_gain else None
            status = payload[0]
            if status == 0xFF:
                return  # Gain doesn't exist on this model
            current = payload[7] | (payload[8] << 8)
            if target in ("volume", "brightness", "contrast"):
                self.set_state(target, current)
                log.debug(f"[{self.device_id}] {target}={current}")
            else:
                log.debug(
                    f"[{self.device_id}] Gain response (unmatched): "
                    f"status={status}, current={current}"
                )

        # 097-8 Eco mode
        elif cmd == CMD_ECO_REQ and len(payload) >= 2:
            if payload[0] == 0x07:
                self.set_state("eco_mode", str(payload[1]))
                log.info(f"[{self.device_id}] Eco mode: {payload[1]}")

        # 030-x Adjust ACK
        elif cmd == CMD_ADJUST and len(payload) >= 2:
            result = payload[0] | (payload[1] << 8)
            if result != 0:
                log.warning(
                    f"[{self.device_id}] Adjust error: 0x{result:04X}"
                )

        # 098-8 Eco mode set ACK
        elif cmd == CMD_ECO_SET and len(payload) >= 2:
            if payload[1] == 0x00:
                log.debug(f"[{self.device_id}] Eco mode set OK")
            else:
                log.warning(f"[{self.device_id}] Eco mode set failed")

        else:
            log.debug(
                f"[{self.device_id}] Query 0x{cmd:02X} ({len(payload)}B)"
            )

    def _note_base_model(self, payload: bytes) -> None:
        """305-1 BASE MODEL TYPE reply: DATA01, DATA02, DATA12 and DATA13
        (payload[1], [2], [12], [13]) name the model family."""
        key = (payload[1], payload[2], payload[12], payload[13])
        self._base_model_read = True
        self._input_family = _BASE_MODEL_FAMILY.get(key)
        named = " ".join(f"{b:02X}" for b in key)
        words = (
            list(_INPUT_FAMILIES[self._input_family][0])
            if self._input_family
            else GENERAL_INPUTS
        )
        self.set_state("input_options", _input_options(words))
        if self._input_family:
            log.info(
                f"[{self.device_id}] Base model type {named}: inputs read "
                f"as {self._input_family}"
            )
        else:
            log.info(
                f"[{self.device_id}] Base model type {named} not listed: "
                "inputs read from the general table"
            )

    def _parse_basic_info(self, payload: bytes) -> None:
        """Parse 305-3 BASIC INFORMATION REQUEST response.

        payload[0]  = 02h (sub-request echo)
        payload[1]  = DATA01: Operation status
        payload[2]  = DATA02: Content displayed
        payload[3]  = DATA03: Selection signal type 1
        payload[4]  = DATA04: Selection signal type 2
        payload[5]  = DATA05: Display signal type
        payload[6]  = DATA06: Video mute (00=off, 01=on)
        payload[7]  = DATA07: Sound mute (00=off, 01=on)
        payload[8]  = DATA08: Onscreen mute (00=off, 01=on)
        payload[9]  = DATA09: Freeze status (00=off, 01=on)
        """
        # Power
        op_status = payload[1]
        new_power = POWER_STATUS.get(op_status)
        if new_power is not None:
            old_power = self.get_state("power")
            if old_power == "warming" and new_power not in (
                "on", "off", "cooling"
            ):
                pass  # Stay in warming until a definitive state
            elif new_power != old_power:
                self.set_state("power", new_power)
                log.info(f"[{self.device_id}] Power: {new_power}")
        else:
            log.debug(
                f"[{self.device_id}] Unknown operation status 0x{op_status:02X}"
            )

        # Input
        input_name = _input_from_signal(
            payload[3], payload[4], self._input_family
        )
        if input_name and input_name != self.get_state("input"):
            self.set_state("input", input_name)
            log.info(f"[{self.device_id}] Input: {input_name}")

        # Mutes and freeze
        self.set_state("picture_mute", payload[6] == 0x01)
        self.set_state("sound_mute", payload[7] == 0x01)
        self.set_state("onscreen_mute", payload[8] == 0x01)
        self.set_state("freeze", payload[9] == 0x01)

    def _parse_error_status(self, payload: bytes) -> None:
        """Parse 009. ERROR STATUS REQUEST (12 bytes of bit fields)."""
        if len(payload) < 4:
            return
        issues = []
        d1 = payload[0]
        if d1 & 0x01:
            issues.append("cover")
        if d1 & 0x02:
            issues.append("temperature")
        if d1 & 0x08 or d1 & 0x10:
            issues.append("fan")
        if d1 & 0x20:
            issues.append("power")
        if d1 & 0x40:
            issues.append("lamp_off")
        if d1 & 0x80:
            issues.append("lamp_replace")
        d2 = payload[1]
        if d2 & 0x01:
            issues.append("lamp_hours_exceeded")
        if d2 & 0x02:
            issues.append("formatter")
        d3 = payload[2]
        if d3 & 0x02:
            issues.append("fpga")
        if d3 & 0x04:
            issues.append("temp_sensor")
        if d3 & 0x08:
            issues.append("lamp_missing")
        if d3 & 0x10:
            issues.append("lamp_data")
        if d3 & 0x20:
            issues.append("mirror_cover")
        d4 = payload[3]
        if d4 & 0x04:
            issues.append("dust")
        if d4 & 0x20:
            issues.append("ballast")
        if d4 & 0x40:
            issues.append("iris")
        if d4 & 0x80:
            issues.append("lens")

        status = ", ".join(issues) if issues else "ok"
        old_status = self.get_state("error_status")
        self.set_state("error_status", status)
        if status != old_status:
            if status != "ok":
                log.warning(f"[{self.device_id}] Errors: {status}")
            else:
                log.info(f"[{self.device_id}] Errors cleared")

    # --- Polling ---

    async def poll(self) -> None:
        if not self.transport or not self.transport.connected:
            return
        try:
            # Every poll: basic status (power, input, mutes, freeze)
            await self._send(0x00, CMD_BASIC_INFO, bytes([0x02]))

            # Every 4th poll: lamp, filter, errors, eco
            self._poll_count += 1
            if self._poll_count % 4 == 0:
                if not self._base_model_read:
                    await self._send(0x00, CMD_BASIC_INFO, bytes([0x00]))
                await self._send(0x03, CMD_LAMP_INFO, bytes([0x00, 0x01]))
                await self._send(0x03, CMD_LAMP_INFO, bytes([0x00, 0x04]))
                await self._send(0x03, CMD_FILTER_INFO)
                await self._send(0x00, CMD_ERROR_STATUS)
                await self._send(0x03, CMD_ECO_REQ, bytes([0x07]))
                # Refresh the picture/volume settings so the device_settings
                # read back their current on-device values.
                await self._query_gains()
        except ConnectionError:
            log.warning(f"[{self.device_id}] Poll failed — not connected")

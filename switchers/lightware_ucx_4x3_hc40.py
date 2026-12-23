"""Lightware Taurus UCX-4x3-HC40. Native LW3 and two independent serial bridges.

The UCX series manual, rev. 4, sections 5.14, 8 and 12.2, defines the
physical ports, LW3 addresses and serial protocol. Python checks and applies
the bound device's line settings and correlates signed replies with requests.
Node subscriptions carry live changes; reconnect restores them and polling
backs them up. The downstream driver owns its own transparent TCP stream.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from openavc.drivers.base import BaseDriver, CommandParamError, ConnectionFaultError

try:
    from openavc.drivers.base import CommandRefusedError
except ImportError:
    CommandRefusedError = RuntimeError


class SettingRefused(CommandRefusedError):
    """A bound device's line setting the serial port can't take."""


class BridgeNotSetUp(CommandRefusedError):
    """A serial port set up differently from what the bound device needs:
    a setting on the switcher this driver reads and never changes."""


# The line settings a serial port takes: each key, its default and noun, the
# written setting's text (upper-cased) it takes with the value written to the
# port, and the words for what it takes. Data bits are 8 only.
SERIAL_BAUDS = ("9600", "19200", "38400", "57600", "115200")
LINE_RULES = (
    ("baudrate", 9600, "baud", {baud: baud for baud in SERIAL_BAUDS},
     ", ".join(SERIAL_BAUDS[:-1]) + f" or {SERIAL_BAUDS[-1]} baud"),
    ("bytesize", 8, "data bits", {"8": "8"}, "8"),
    ("parity", "N", "parity", {"N": "None", "NONE": "None", "O": "Odd", "ODD": "Odd",
                               "E": "Even", "EVEN": "Even"}, "none, odd or even"),
    ("stopbits", 1, "stop bits", {"1": "1", "1.0": "1", "2": "2", "2.0": "2"}, "1 or 2"),
)
# How a refusal names a written setting that is a word, not a number.
PARITY_WORDS = {"N": "none", "E": "even", "O": "odd", "M": "mark", "S": "space", "": "blank"}
# The flow control a bound device asks for; anything else (none, blank, a
# value with no reading) opens with none, as a directly wired device does.
FLOW_ASKED = {"hardware": "hardware", "rtscts": "hardware", "rts/cts": "hardware",
              "software": "software", "xonxoff": "software", "xon/xoff": "software"}
# The flags OpenAVC 0.40.0 and earlier hand on in place of flow_control.
LEGACY_FLOW = (("rtscts", "hardware"), ("dsrdtr", "hardware"), ("xonxoff", "software"))


def _setup_refusal(exc: Exception) -> Exception:
    """What prepare_bridge_port raises for a failed setup. A setting the port
    can't take, or a port set up differently, keeps the bound device offline:
    it would be dialled at settings that never reach it. Anything else (no
    answer, a read that failed) is raised as it was, and the device connects."""
    if not isinstance(exc, (SettingRefused, BridgeNotSetUp)):
        return exc
    then = " Then press Reconnect on this device." if isinstance(exc, BridgeNotSetUp) else ""
    fault = ConnectionFaultError(f"{exc}{then}", code="invalid_config")
    fault.__cause__ = exc
    return fault

OUTPUTS = 3
SERIALS = 2
WIRES = {
    "identify": "CALL /V1/MANAGEMENT/UI:identifyMe()",
    "reboot": "CALL /V1/SYS:restart()",
    "set_device_label": "SET /V1/MANAGEMENT/LABEL.DeviceLabel={label}",
    "set_video_route": "CALL /V1/MEDIA/VIDEO/XP:switch(I{input}:O{output})",
    "disconnect_video_output": "CALL /V1/MEDIA/VIDEO/XP:switch(0:O{output})",
    "set_video_route_all": "CALL /V1/MEDIA/VIDEO/XP:switchAll(I{input})",
    "set_video_mute": "SET /V1/MEDIA/VIDEO/XP/O{output}.Mute={state}",
    "set_video_lock": "SET /V1/MEDIA/VIDEO/XP/O{output}.Lock={state}",
    "set_output_5v": "SET /V1/MEDIA/VIDEO/O{output}.Output5VMode={state}",
    "set_input_hdcp": "SET /V1/MEDIA/VIDEO/I{input}/HDCP.AllowedHdcpVersion={version}",
    "set_output_hdcp_mode": "SET /V1/MEDIA/VIDEO/O{output}.HdcpMode={mode}",
    "set_output_signal_type": "SET /V1/MEDIA/VIDEO/O{output}.OutputSignalType={signal_type}",
    "set_embedded_audio_mute": "SET /V1/MEDIA/VIDEO/O{output}.EmbeddedAudioMute={state}",
    "set_audio_route": "CALL /V1/MEDIA/AUDIO/XP:switch(I{input}:O4)",
    "disconnect_audio_output": "CALL /V1/MEDIA/AUDIO/XP:switch(0:O4)",
    "set_analog_volume_percent": "SET /V1/MEDIA/AUDIO/O4.VolumePercent={level}",
    "set_analog_volume_db": "SET /V1/MEDIA/AUDIO/O4.VolumedB={level}",
    "set_analog_balance": "SET /V1/MEDIA/AUDIO/O4.Balance={level}",
    "step_analog_volume_db": "CALL /V1/MEDIA/AUDIO/O4:stepVolumedB({step})",
    "step_analog_volume_percent": "CALL /V1/MEDIA/AUDIO/O4:stepVolumePercent({step})",
    "set_analog_mute": "SET /V1/MEDIA/AUDIO/O4.Mute={state}",
    "set_edid": "CALL /V1/EDID:switch({source}:E{input})",
    "set_edid_all": "CALL /V1/EDID:switchAll({source})",
    "copy_edid": "CALL /V1/EDID:copy({source}:U{slot})",
    "reset_edid": "CALL /V1/EDID:reset()",
    "cec_send": "CALL /V1/MEDIA/VIDEO/O{output}/CEC:send({command})",
    "cec_user_control": "CALL /V1/MEDIA/VIDEO/O{output}/CEC:sendUserControlClick({command})",
    "select_usb_host": "CALL /V1/MEDIA/USB/XP:switch({host}:H1)",
}
VERSION = "/V1/MANAGEMENT/UID/PACKAGE.Version"
SERIAL_FIELDS = {
    "baudrate": "Baudrate",
    "parity": "Parity",
    "stopbits": "StopBits",
    "databits": "DataBits",
}
VIDEO_FIELDS = {
    "ConnectedSource": ("source", "source"),
    "Mute": ("mute", "bool"),
    "Lock": ("lock", "bool"),
}
OUTPUT_FIELDS = {
    "HdcpMode": ("hdcp_mode", "str"),
    "Output5VMode": ("output_5v", "str"),
    "OutputSignalType": ("signal_type", "str"),
    "EmbeddedAudioMute": ("embedded_audio_mute", "bool"),
}
AUDIO_FIELDS = {
    "VolumePercent": ("audio_volume_percent", "float"),
    "VolumedB": ("audio_volume_db", "float"),
    "Balance": ("audio_balance", "int"),
    "Mute": ("audio_mute", "bool"),
}


def _escape(value: Any) -> str:
    return "".join("\\" + c if c in "\\{}#%()\t" else c for c in str(value))


def _unescape(value: str) -> str:
    return re.sub(r"\\(.)", r"\1", value)


def _value(value: str, kind: str) -> Any:
    if kind == "bool":
        if value not in ("true", "false"):
            raise ValueError("Expected true or false")
        return value == "true"
    if kind == "source":
        return int(value.removeprefix("I") or "0")
    return {"float": float, "int": int, "str": _unescape}[kind](value)


def _one_line(line: str) -> str:
    """The line as it goes out. A line break in a value is refused: what
    follows it would run as a second command.
    """
    if "\r" in line or "\n" in line:
        raise CommandParamError("A name or value must be on one line. Take out the line break.")
    return line


class LightwareTaurusDriver(BaseDriver):
    DRIVER_INFO = {
        "manufacturer": "Lightware",
        "category": "switcher",
        "author": "OpenAVC",
        "transport": "tcp",
        "protocols": ["lightware_lw3"],
        "id": "lightware_ucx_4x3_hc40",
        "name": "Lightware Taurus UCX-4x3-HC40",
        "version": "1.0.4",
        "min_platform_version": "0.36.0",
        "source_url": "https://assets.prod.pim.lightware.com/assets/File-Downloads/Guides-and-Manuals/User-Manual/UCX_series_UserManual.pdf",
        "verified": False,
        "simulated": True,
        "delimiter": "\r\n",
        "description": "Routes USB-C and HDMI sources to three displays, selects the computer using the room USB "
        "peripherals, and controls analog audio. Two RS-232 connectors provide two-way serial "
        "control with automatic line setup.",
        "tags": [
            "taurus",
            "usb-c",
            "matrix-switcher",
            "usb-switcher",
            "lw3",
            "serial-bridge",
            "rs232",
            "cec",
        ],
        "ports": [6107],
        "compatible_models": [
            {
                "manufacturer": "Lightware",
                "models": ["UCX-4x3-HC40"],
                "confidence": "untested",
                "notes": "Built from the manufacturer manual. Serial-over-IP must be enabled in "
                "Lightware Device Controller. The downstream driver supplies baud rate, "
                "parity and stop bits; hardware testing is outstanding.",
            }
        ],
        "bridge": {
            "ports": [
                {
                    "id": "serial:1",
                    "kind": "serial",
                    "label": "RS-232 1 (P1)",
                    "passthrough_port": 8001,
                },
                {
                    "id": "serial:2",
                    "kind": "serial",
                    "label": "RS-232 2 (P2)",
                    "passthrough_port": 8002,
                },
            ]
        },
        "default_config": {"host": "", "port": 6107, "poll_interval": 60},
        "config_schema": {
            "host": {"type": "string", "required": True, "label": "IP Address"},
            "port": {
                "type": "integer",
                "default": 6107,
                "label": "LW3 TCP Port",
                "min": 1,
                "max": 65535,
            },
            "poll_interval": {
                "type": "integer",
                "default": 60,
                "min": 0,
                "label": "Status Refresh (sec)",
                "description": "How often every value is checked again. Changes are "
                "also reported as they happen.",
            },
        },
        "help": {
            "overview": "Controls this four-input Taurus, its built-in Welcome Screen, three HDMI outputs and "
            "shared USB hub. Use either RS-232 connector for a projector, display or other serial "
            "device with its own driver.",
            "setup": "1. Connect the UCX-4x3-HC40 to the control network and enter its IP address. For control "
            "and automatic line setup, enable LW3 on TCP 6107 in Lightware Device Controller (LDC). "
            "This driver uses the raw LW3 connection; it does not sign in to the web interface.\n"
            "2. In LDC, open Settings > Network and enable Serial over IP for each RS-232 port you "
            "will use. Allow TCP 6107 and the selected serial ports (8001 for P1, 8002 for P2) from "
            "the OpenAVC server.\n"
            "3. Connect TX to the serial device's RX, RX to TX, and ground to ground. Use eight data "
            "bits, no flow control, and 9600, 19200, 38400, 57600 or 115200 baud.\n"
            "4. Add the connected equipment with its own serial driver. Choose Through a bridge, "
            "select this UCX-4x3-HC40, then select its RS-232 connector. Set the equipment's baud "
            "rate, parity and stop bits in that device's connection settings. The bridge applies "
            "changed values and checks the device's reply before the downstream connection opens.\n"
            "5. Check Serial Setup for that port on the UCX-4x3-HC40 device page. If it reports a "
            "mismatch or failed setup, correct the settings and reconnect the downstream device. "
            "OpenAVC may still open its network connection after a setup failure; that alone does not "
            "prove serial communication works.\n"
            "6. Use one controlling driver per serial connector. Keep LARA or other controllers from "
            "writing to the same equipment at the same time. Test both a command and the equipment's "
            "returned status.\n"
            "Serial replies require an open downstream connection and are not buffered while it is "
            "closed. After reconnecting, request status from the serial device. Serial settings "
            "are checked again whenever the bridge reconnects. A device using software flow control "
            "must have that function disabled.\n"
            "Simulation covers the switcher and serial setup. It does not create the physical serial "
            "network ports; test a connected serial device separately.",
            "connection": "Check the IP address and LW3 service. For serial equipment, check Serial Setup, "
            "Serial over IP in LDC, the selected connector and the TX/RX wiring. A network "
            "connection does not prove a serial reply was received. Enable just the serial "
            "service you need in LDC; keep web sign-in and other network settings unchanged.",
        },
        "discovery": {
            "oui": ["a8:d2:36"],
            "port_open": [6107],
            "manufacturer_alias": ["lightware", "lightware visual engineering"],
        },
        "state_variables": {
            "device_label": {
                "type": "string",
                "label": "Device Label",
                "help": "Custom label set on the unit (DeviceLabel property).",
            },
            "firmware": {
                "type": "string",
                "label": "Firmware Version",
                "help": "Package firmware version reported by "
                "/V1/MANAGEMENT/UID/PACKAGE.Version.",
            },
            "audio_volume_percent": {
                "type": "number",
                "label": "Analog Audio Out Volume (%)",
                "help": "Analog audio output volume as a 0–100% scale.",
                "min": 0,
                "max": 100,
                "unit": "%",
                "control": True,
            },
            "audio_volume_db": {
                "type": "number",
                "label": "Analog Audio Out Volume (dB)",
                "help": "Analog audio output volume in dB.",
                "min": -95.62,
                "max": 0,
                "unit": "dB",
                "control": True,
            },
            "audio_mute": {
                "type": "boolean",
                "label": "Analog Audio Out Mute",
                "help": "True when the analog audio output is muted.",
                "control": True,
            },
            "last_error": {"type": "string", "label": "Last Error"},
            "audio_source": {
                "type": "integer",
                "label": "Analog Audio Source",
                "min": 0,
                "max": 4,
                "control": True,
            },
            "audio_balance": {
                "type": "integer",
                "label": "Analog Audio Balance",
                "min": -100,
                "max": 100,
                "control": True,
            },
            "audio_crosspoint_mute": {
                "type": "boolean",
                "label": "Analog Audio Route Muted",
                "control": True,
            },
            "edid_status": {"type": "string", "label": "Emulated EDIDs"},
            "serial_1_baudrate": {
                "type": "enum",
                "label": "RS-232 1 Baud Rate",
                "values": ["9600", "19200", "38400", "57600", "115200"],
            },
            "serial_1_parity": {
                "type": "enum",
                "label": "RS-232 1 Parity",
                "values": ["None", "Odd", "Even"],
            },
            "serial_1_stopbits": {
                "type": "enum",
                "label": "RS-232 1 Stop Bits",
                "values": ["1", "2"],
            },
            "serial_1_databits": {
                "type": "integer",
                "label": "RS-232 1 Data Bits",
                "help": "Data bits reported by the device. OpenAVC supports eight "
                "data bits on this bridge.",
            },
            "serial_1_tcp_port": {"type": "integer", "label": "RS-232 1 Network Port"},
            "serial_1_setup": {
                "type": "string",
                "label": "RS-232 1 Serial Setup",
                "cloud_priority": "high",
            },
            "serial_2_baudrate": {
                "type": "enum",
                "label": "RS-232 2 Baud Rate",
                "values": ["9600", "19200", "38400", "57600", "115200"],
            },
            "serial_2_parity": {
                "type": "enum",
                "label": "RS-232 2 Parity",
                "values": ["None", "Odd", "Even"],
            },
            "serial_2_stopbits": {
                "type": "enum",
                "label": "RS-232 2 Stop Bits",
                "values": ["1", "2"],
            },
            "serial_2_databits": {
                "type": "integer",
                "label": "RS-232 2 Data Bits",
                "help": "Data bits reported by the device. OpenAVC supports eight "
                "data bits on this bridge.",
            },
            "serial_2_tcp_port": {"type": "integer", "label": "RS-232 2 Network Port"},
            "serial_2_setup": {
                "type": "string",
                "label": "RS-232 2 Serial Setup",
                "cloud_priority": "high",
            },
            "usb_host": {
                "type": "string",
                "label": "Computer Using USB Hub",
                "help": "U1/U2 are USB-C, U3/U4 are USB-B. 0 is disconnected.",
                "control": True,
                "cloud_priority": "high",
            },
            "usb_policy": {
                "type": "string",
                "label": "USB Host Selection Policy",
                "help": "Reports how the Taurus chooses the computer using the room "
                "peripherals.",
            },
            "usb_follow_output": {
                "type": "string",
                "label": "USB Follows Video Output",
                "help": "Applies when USB host selection is set to Follow video.",
            },
        },
        "child_entity_types": {
            "output": {
                "label": "Output",
                "label_plural": "Outputs",
                "id_format": {"type": "integer", "min": 1, "max": 3},
                "state_variables": {
                    "source": {
                        "type": "integer",
                        "label": "Connected Input",
                        "min": 0,
                        "max": 5,
                        "control": True,
                        "cloud_priority": "high",
                        "help": "1 and 2 are USB-C, 3 and 4 are "
                        "HDMI, 5 is the built-in Welcome "
                        "Screen, and 0 is disconnected.",
                    },
                    "mute": {
                        "type": "boolean",
                        "label": "Video Muted",
                        "help": "True when this output's video path "
                        "is muted (image blanked).",
                        "cloud_priority": "high",
                    },
                    "lock": {
                        "type": "boolean",
                        "label": "Crosspoint Locked",
                        "help": "True when this output's crosspoint "
                        "is locked against route changes.",
                    },
                    "hdcp_mode": {
                        "type": "string",
                        "label": "HDCP Mode",
                        "help": "Output HDCP mode (Auto "
                        "encrypts only when the input "
                        "is encrypted; Always forces "
                        "HDCP).",
                    },
                    "output_5v": {
                        "type": "string",
                        "label": "5V Mode",
                        "help": "HDMI +5V policy. Follow signal "
                        "present requires firmware "
                        "2.22.9 or later.",
                    },
                    "signal_type": {
                        "type": "string",
                        "label": "Signal Type",
                        "help": "Forced output signal type (Auto or DVI).",
                    },
                    "embedded_audio_mute": {
                        "type": "boolean",
                        "label": "HDMI Audio Muted",
                        "control": True,
                    },
                },
                "summary_fields": ["source", "mute"],
                "instances": {"count": 3, "label": "HDMI Output {id}"},
            },
            "input": {
                "label": "Input",
                "label_plural": "Inputs",
                "id_format": {"type": "integer", "min": 1, "max": 4},
                "state_variables": {
                    "signal": {
                        "type": "boolean",
                        "label": "Signal Present",
                        "help": "True when this input reports a "
                        "valid sync/signal (SignalPresent).",
                        "cloud_priority": "high",
                    },
                    "hdcp_version": {
                        "type": "string",
                        "label": "Allowed HDCP Version",
                        "help": "HDCP version this input "
                        "advertises to sources (HDCP "
                        "1.4 / HDCP 2.2 / Off).",
                    },
                },
                "summary_fields": ["signal"],
                "instances": {"count": 4, "label": "Input {id}"},
            },
        },
        "routing": {
            "destination_child_type": "output",
            "command": "set_video_route",
            "planes": [{"label": "Video", "route_property": "source"}],
        },
        "commands": {
            "identify": {
                "label": "Identify (Flash LEDs)",
                "help": "Flash the front-panel LEDs for 10 seconds to physically locate this "
                "unit.",
                "params": {},
            },
            "reboot": {
                "label": "Reboot",
                "help": "Restart the unit. Active connections will be terminated.",
                "params": {},
                "confirm": "Restart this switcher? Video and serial connections will be "
                "interrupted.",
            },
            "set_device_label": {
                "label": "Set Device Label",
                "help": "Set a custom device label (max 49 ASCII characters).",
                "params": {
                    "label": {
                        "type": "string",
                        "required": True,
                        "label": "Device Label",
                        "pattern": "^[\\x20-\\x7e]{1,49}$",
                    }
                },
                "sets": {"device_label": "{label}"},
            },
            "set_video_route": {
                "label": "Route Video Source to Output",
                "help": "Select a source for one HDMI output. USB-C 1 and the Welcome "
                "Screen cannot be routed at the same time on different outputs.",
                "params": {
                    "input": {
                        "type": "enum",
                        "required": True,
                        "default": 1,
                        "min": 1,
                        "label": "Input",
                        "max": 5,
                        "values": [
                            {"value": 1, "label": "USB-C 1"},
                            {"value": 2, "label": "USB-C 2"},
                            {"value": 3, "label": "HDMI 3"},
                            {"value": 4, "label": "HDMI 4"},
                            {"value": 5, "label": "Welcome Screen"},
                        ],
                    },
                    "output": {
                        "type": "child_id",
                        "required": True,
                        "default": 1,
                        "min": 1,
                        "label": "Output",
                        "child_type": "output",
                        "max": 3,
                    },
                },
                "sets": {"source": "{input}"},
            },
            "disconnect_video_output": {
                "label": "Disconnect Video Output",
                "help": "Disconnect any video source from the specified output.",
                "params": {
                    "output": {
                        "type": "child_id",
                        "required": True,
                        "default": 1,
                        "min": 1,
                        "label": "Output",
                        "child_type": "output",
                        "max": 3,
                    }
                },
                "sets": {"source": 0},
            },
            "set_video_route_all": {
                "label": "Route Video to All Outputs",
                "help": "Select a source for all HDMI outputs. USB-C 1 and the Welcome "
                "Screen cannot be routed at the same time on different "
                "outputs.",
                "params": {
                    "input": {
                        "type": "enum",
                        "required": True,
                        "default": 1,
                        "min": 1,
                        "label": "Input",
                        "max": 5,
                        "values": [
                            {"value": 1, "label": "USB-C 1"},
                            {"value": 2, "label": "USB-C 2"},
                            {"value": 3, "label": "HDMI 3"},
                            {"value": 4, "label": "HDMI 4"},
                            {"value": 5, "label": "Welcome Screen"},
                        ],
                    }
                },
                "confirm": "Route this input to every HDMI output?",
            },
            "set_video_mute": {
                "label": "Set Video Mute",
                "help": "Mute or unmute the specified video output port.",
                "params": {
                    "output": {
                        "type": "child_id",
                        "required": True,
                        "default": 1,
                        "min": 1,
                        "label": "Output",
                        "child_type": "output",
                        "max": 3,
                    },
                    "state": {
                        "type": "boolean",
                        "required": True,
                        "label": "Mute State",
                        "default": False,
                    },
                },
                "sets": {"mute": "{state}"},
            },
            "set_video_lock": {
                "label": "Lock Video Output",
                "help": "Lock the video output crosspoint to prevent route changes.",
                "params": {
                    "output": {
                        "type": "child_id",
                        "required": True,
                        "default": 1,
                        "min": 1,
                        "label": "Output",
                        "child_type": "output",
                        "max": 3,
                    },
                    "state": {
                        "type": "boolean",
                        "required": True,
                        "label": "Lock State",
                        "default": False,
                    },
                },
                "sets": {"lock": "{state}"},
            },
            "set_output_5v": {
                "label": "Set HDMI Output +5V",
                "help": "HDMI +5V policy. Follow signal present requires firmware 2.22.9 or "
                "later.",
                "params": {
                    "output": {
                        "type": "child_id",
                        "required": True,
                        "default": 1,
                        "min": 1,
                        "label": "Output",
                        "child_type": "output",
                        "max": 3,
                    },
                    "state": {
                        "type": "enum",
                        "required": True,
                        "values": [
                            "On",
                            "Auto",
                            "Off",
                            "Follow signal present",
                        ],
                        "label": "5V Mode",
                    },
                },
                "sets": {"output_5v": "{state}"},
            },
            "set_input_hdcp": {
                "label": "Set Input HDCP Allowed Version",
                "help": "Choose which HDCP version the input port advertises to sources.",
                "params": {
                    "input": {
                        "type": "child_id",
                        "required": True,
                        "default": 1,
                        "min": 1,
                        "label": "Input",
                        "max": 4,
                        "child_type": "input",
                    },
                    "version": {
                        "type": "enum",
                        "required": True,
                        "values": ["HDCP 1.4", "HDCP 2.2", "Off"],
                        "label": "HDCP Version",
                    },
                },
                "sets": {"hdcp_version": "{version}"},
            },
            "set_output_hdcp_mode": {
                "label": "Set Output HDCP Mode",
                "help": "Auto encrypts only when the input is encrypted; Always "
                "forces HDCP.",
                "params": {
                    "output": {
                        "type": "child_id",
                        "required": True,
                        "default": 1,
                        "min": 1,
                        "label": "Output",
                        "child_type": "output",
                        "max": 3,
                    },
                    "mode": {
                        "type": "enum",
                        "required": True,
                        "values": ["Auto", "Always"],
                        "label": "HDCP Mode",
                    },
                },
                "sets": {"hdcp_mode": "{mode}"},
            },
            "set_output_signal_type": {
                "label": "Set Output Signal Type",
                "help": "Force the output signal type (HDMI auto-detect or DVI).",
                "params": {
                    "output": {
                        "type": "child_id",
                        "required": True,
                        "default": 1,
                        "min": 1,
                        "label": "Output",
                        "child_type": "output",
                        "max": 3,
                    },
                    "signal_type": {
                        "type": "enum",
                        "required": True,
                        "values": ["Auto", "DVI"],
                        "label": "Signal Type",
                    },
                },
                "sets": {"signal_type": "{signal_type}"},
            },
            "set_embedded_audio_mute": {
                "label": "Set Embedded Audio Mute",
                "help": "Mute or unmute the audio embedded in the HDMI output.",
                "params": {
                    "output": {
                        "type": "child_id",
                        "required": True,
                        "default": 1,
                        "min": 1,
                        "label": "Output",
                        "child_type": "output",
                        "max": 3,
                    },
                    "state": {
                        "type": "boolean",
                        "required": True,
                        "label": "Mute State",
                        "default": False,
                    },
                },
                "sets": {"embedded_audio_mute": "{state}"},
            },
            "set_audio_route": {
                "label": "Route Audio Source to Output",
                "help": "Select the de-embedded audio input feeding the analog output "
                "(O4).",
                "params": {
                    "input": {
                        "type": "enum",
                        "required": True,
                        "default": 1,
                        "min": 1,
                        "label": "Input",
                        "max": 4,
                        "values": [
                            {"value": 1, "label": "Audio input I1"},
                            {"value": 2, "label": "Audio input I2"},
                            {"value": 3, "label": "Audio input I3"},
                            {"value": 4, "label": "Audio input I4"},
                        ],
                    }
                },
                "sets": {"audio_source": "{input}"},
            },
            "disconnect_audio_output": {
                "label": "Disconnect Audio Output",
                "help": "Disconnect any audio source from the specified audio output.",
                "params": {},
                "sets": {"audio_source": 0},
            },
            "set_analog_volume_percent": {
                "label": "Set Analog Output Volume (%)",
                "help": "Set the analog audio output level in whole percent (0–100).",
                "params": {
                    "level": {
                        "type": "integer",
                        "required": True,
                        "min": 0,
                        "max": 100,
                        "label": "Volume (%)",
                    }
                },
                "sets": {"audio_volume_percent": "{level}"},
            },
            "set_analog_volume_db": {
                "label": "Set Analog Output Volume (dB)",
                "help": "Set the analog output from -95.62 to 0 dB. The switcher rounds "
                "up to a 0.375 dB step and reports the applied level.",
                "params": {
                    "level": {
                        "type": "number",
                        "required": True,
                        "min": -95.62,
                        "max": 0,
                        "label": "Volume (dB)",
                    }
                },
            },
            "set_analog_balance": {
                "label": "Set Analog Output Balance",
                "help": "Set the analog audio balance (-100 = full left, 0 = center, "
                "100 = full right).",
                "params": {
                    "level": {
                        "type": "integer",
                        "required": True,
                        "min": -100,
                        "max": 100,
                        "label": "Balance",
                    }
                },
                "sets": {"audio_balance": "{level}"},
            },
            "step_analog_volume_db": {
                "label": "Step Analog Output Volume (dB)",
                "help": "Increment or decrement the analog output volume by the "
                "given dB step.",
                "params": {
                    "step": {
                        "type": "number",
                        "required": True,
                        "default": -1,
                        "label": "Step (dB)",
                    }
                },
            },
            "step_analog_volume_percent": {
                "label": "Step Analog Output Volume (%)",
                "help": "Increment or decrement the analog output volume by the "
                "given percentage step.",
                "params": {
                    "step": {
                        "type": "number",
                        "required": True,
                        "default": 5,
                        "label": "Step (%)",
                        "min": -100,
                        "max": 100,
                    }
                },
            },
            "set_analog_mute": {
                "label": "Set Analog Output Mute",
                "help": "Mute or unmute the analog audio output (Mute property on the port "
                "itself).",
                "params": {
                    "state": {
                        "type": "boolean",
                        "required": True,
                        "label": "Mute State",
                        "default": False,
                    }
                },
                "sets": {"audio_mute": "{state}"},
            },
            "set_edid": {
                "label": "Emulate EDID on Input Port",
                "help": "Select the EDID presented to a physical video input.",
                "params": {
                    "source": {
                        "type": "string",
                        "required": True,
                        "default": "F49",
                        "label": "EDID Source",
                        "description": "Factory F1-F159, user U1-U100 or dynamic "
                        "D1-D3.",
                        "pattern": "^(?:F(?:[1-9]|[1-9][0-9]|1[0-4][0-9]|15[0-9])|U(?:[1-9]|[1-9][0-9]|100)|D[1-3])$",
                    },
                    "input": {
                        "type": "enum",
                        "required": True,
                        "default": 1,
                        "min": 1,
                        "label": "Input",
                        "max": 4,
                        "values": [
                            {"value": 1, "label": "USB-C 1"},
                            {"value": 2, "label": "USB-C 2"},
                            {"value": 3, "label": "HDMI Input 3"},
                            {"value": 4, "label": "HDMI Input 4"},
                        ],
                    },
                },
            },
            "set_edid_all": {
                "label": "Emulate EDID on All Inputs",
                "help": "Emulate the same EDID source on every input port.",
                "params": {
                    "source": {
                        "type": "string",
                        "required": True,
                        "default": "F49",
                        "label": "EDID Source",
                        "pattern": "^(?:F(?:[1-9]|[1-9][0-9]|1[0-4][0-9]|15[0-9])|U(?:[1-9]|[1-9][0-9]|100)|D[1-3])$",
                        "description": "Factory F1-F159, user U1-U100 or "
                        "dynamic D1-D3.",
                    }
                },
                "confirm": "Replace the emulated EDID on all four video inputs?",
            },
            "copy_edid": {
                "label": "Copy EDID to User Memory",
                "help": "Copy an EDID into a user memory slot (U1..U100).",
                "params": {
                    "source": {
                        "type": "string",
                        "required": True,
                        "label": "Source EDID",
                        "pattern": "^(?:F(?:[1-9]|[1-9][0-9]|1[0-4][0-9]|15[0-9])|U(?:[1-9]|[1-9][0-9]|100)|D[1-3])$",
                        "description": "Factory F1-F159, user U1-U100 or dynamic "
                        "D1-D3.",
                    },
                    "slot": {
                        "type": "integer",
                        "required": True,
                        "default": 1,
                        "min": 1,
                        "max": 100,
                        "label": "User Slot",
                    },
                },
                "confirm": "Replace the EDID stored in this user slot?",
            },
            "reset_edid": {
                "label": "Reset Emulated EDIDs",
                "confirm": "Replaces every emulated EDID with the factory default.",
                "help": "Reset all emulated EDIDs to factory defaults.",
                "params": {},
            },
            "cec_send": {
                "label": "Send CEC Command",
                "help": "Send a raw CEC opcode on the HDMI output (e.g. 446D=Power on, 446C=Power "
                "off, 36=Standby, 446B=Power toggle, 4441=Volume up, 4442=Volume down, "
                "4443=Mute toggle, 4444=Play, 4445=Stop, 4446=Pause).\n",
                "params": {
                    "output": {
                        "type": "child_id",
                        "required": True,
                        "default": 1,
                        "min": 1,
                        "label": "Output",
                        "child_type": "output",
                        "max": 3,
                    },
                    "command": {
                        "type": "string",
                        "required": True,
                        "default": "446D",
                        "label": "CEC Hex Code",
                        "pattern": "^(?:[0-9A-Fa-f]{2}){1,16}$",
                    },
                },
            },
            "cec_user_control": {
                "label": "Send CEC User Control Click",
                "help": "Send a CEC push-button-style command (volume, navigation, etc.).",
                "params": {
                    "output": {
                        "type": "child_id",
                        "required": True,
                        "default": 1,
                        "min": 1,
                        "label": "Output",
                        "child_type": "output",
                        "max": 3,
                    },
                    "command": {
                        "type": "string",
                        "required": True,
                        "default": "4441",
                        "label": "CEC Hex Code",
                        "pattern": "^(?:[0-9A-Fa-f]{2}){1,16}$",
                    },
                },
            },
            "refresh": {
                "label": "Refresh Status",
                "help": "Read the switcher and serial settings again.",
                "params": {},
            },
            "query_firmware": {
                "label": "Read Firmware Version",
                "params": {},
                "help": "Read the running firmware package version.",
                "query_for": "firmware",
            },
            "select_usb_host": {
                "label": "Select Computer for Room USB",
                "help": "Move the shared USB peripherals to the selected computer. An "
                "active call may lose its camera and microphone. Automatic "
                "selection can change the host again.",
                "params": {
                    "host": {
                        "type": "enum",
                        "label": "Computer",
                        "required": True,
                        "values": [
                            {"value": "U1", "label": "USB-C 1"},
                            {"value": "U2", "label": "USB-C 2"},
                            {"value": "U3", "label": "USB-B 3"},
                            {"value": "U4", "label": "USB-B 4"},
                            {"value": "0", "label": "Disconnect USB hub"},
                        ],
                    }
                },
                "sets": {"usb_host": "{host}"},
            },
        },
        "actions": [
            {"id": "set_video_route"},
            {"id": "select_usb_host"},
            {"id": "set_video_mute"},
            {"id": "set_analog_volume_percent"},
            {"id": "set_analog_mute"},
            {"id": "identify"},
        ],
        "device_settings": {
            "device_label": {
                "type": "string",
                "label": "Device Label",
                "state_key": "device_label",
                "default": "Lightware",
                "setup": False,
                "help": "The name shown in Lightware Device Controller. Up to 49 ASCII "
                "characters.",
                "regex": "^[\\x20-\\x7e]{1,49}$",
            },
            "serial_1_baudrate": {
                "type": "enum",
                "label": "RS-232 1 Baud Rate",
                "state_key": "serial_1_baudrate",
                "values": ["9600", "19200", "38400", "57600", "115200"],
                "default": "9600",
                "setup": False,
                "help": "For a device connected Through a bridge, change this in "
                "the downstream device connection settings. Its settings "
                "are applied again on reconnect.",
            },
            "serial_1_parity": {
                "type": "enum",
                "label": "RS-232 1 Parity",
                "state_key": "serial_1_parity",
                "values": ["None", "Odd", "Even"],
                "default": "None",
                "setup": False,
                "help": "For a device connected Through a bridge, change this in "
                "the downstream device connection settings. Its settings "
                "are applied again on reconnect.",
            },
            "serial_1_stopbits": {
                "type": "enum",
                "label": "RS-232 1 Stop Bits",
                "state_key": "serial_1_stopbits",
                "values": ["1", "2"],
                "default": "1",
                "setup": False,
                "help": "For a device connected Through a bridge, change this in "
                "the downstream device connection settings. Its settings "
                "are applied again on reconnect.",
            },
            "serial_2_baudrate": {
                "type": "enum",
                "label": "RS-232 2 Baud Rate",
                "state_key": "serial_2_baudrate",
                "values": ["9600", "19200", "38400", "57600", "115200"],
                "default": "9600",
                "setup": False,
                "help": "For a device connected Through a bridge, change this in "
                "the downstream device connection settings. Its settings "
                "are applied again on reconnect.",
            },
            "serial_2_parity": {
                "type": "enum",
                "label": "RS-232 2 Parity",
                "state_key": "serial_2_parity",
                "values": ["None", "Odd", "Even"],
                "default": "None",
                "setup": False,
                "help": "For a device connected Through a bridge, change this in "
                "the downstream device connection settings. Its settings "
                "are applied again on reconnect.",
            },
            "serial_2_stopbits": {
                "type": "enum",
                "label": "RS-232 2 Stop Bits",
                "state_key": "serial_2_stopbits",
                "values": ["1", "2"],
                "default": "1",
                "setup": False,
                "help": "For a device connected Through a bridge, change this in "
                "the downstream device connection settings. Its settings "
                "are applied again on reconnect.",
            },
            "usb_policy": {
                "label": "USB Host Selection",
                "type": "enum",
                "values": ["Off", "First detect", "Last detect", "Follow video"],
                "state_key": "usb_policy",
                "default": "Off",
                "help": "Choose how the room peripherals select their host. Off leaves "
                "selection to the operator.",
            },
            "usb_follow_output": {
                "label": "Video Output Followed by USB",
                "type": "enum",
                "state_key": "usb_follow_output",
                "default": "O1",
                "values": ["O1", "O2", "O3"],
                "help": "When using Follow video, USB follows the computer on "
                "this HDMI output.",
            },
        },
    }
    HEALTH_INTERVAL_S = 30
    HEALTH_TIMEOUT_S = 5
    HEALTH_MAX_FAILURES = 2
    HEALTH_FAULT_MESSAGE = "The Taurus stopped answering status requests."

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._request_lock = asyncio.Lock()
        self._serial_lock = asyncio.Lock()
        self._pending: asyncio.Future | None = None
        self._signature = 0
        self._response_signature = None
        self._response_lines: list[str] = []
        self._paths: dict[str, tuple[str, str]] = {}
        self._declare_ports()

    def _declare_ports(self) -> None:
        for kind, count in (("input", 4), ("output", OUTPUTS)):
            self._register_children(kind, count)
        self._paths = {
            VERSION: ("firmware", "str"),
            "/V1/MANAGEMENT/LABEL.DeviceLabel": ("device_label", "str"),
            "/V1/EDID.EdidStatus": ("edid_status", "str"),
        }
        self._video_paths()
        for prop, spec in AUDIO_FIELDS.items():
            self._paths[f"/V1/MEDIA/AUDIO/O4.{prop}"] = spec
        self._paths.update(
            {
                "/V1/MEDIA/AUDIO/XP/O4.ConnectedSource": ("audio_source", "source"),
                "/V1/MEDIA/AUDIO/XP/O4.Mute": ("audio_crosspoint_mute", "bool"),
                "/V1/MEDIA/USB/XP/H1.ConnectedSource": ("usb_host", "str"),
                "/V1/MEDIA/USB/AUTOSELECT/H1.Policy": ("usb_policy", "str"),
                "/V1/MEDIA/USB/AUTOSELECT/H1.VideoFollowPort": (
                    "usb_follow_output",
                    "str",
                ),
            }
        )
        for n in range(1, SERIALS + 1):
            self._serial_paths(n)

    def _register_children(self, kind: str, count: int) -> None:
        for n in range(1, count + 1):
            label = (
                f"HDMI Output {n}"
                if kind == "output"
                else ("USB-C 1", "USB-C 2", "HDMI 3", "HDMI 4")[n - 1]
            )
            self.register_child(kind, n, {"label": label})

    def _add_paths(self, node: str, prefix: str, fields: dict) -> None:
        for prop, (key, kind) in fields.items():
            self._paths[f"{node}.{prop}"] = (prefix + key, kind)

    def _video_paths(self) -> None:
        for n in range(1, OUTPUTS + 1):
            self._add_paths(f"/V1/MEDIA/VIDEO/XP/O{n}", f"output.{n}.", VIDEO_FIELDS)
            self._add_paths(f"/V1/MEDIA/VIDEO/O{n}", f"output.{n}.", OUTPUT_FIELDS)
        for n in range(1, 5):
            self._paths[f"/V1/MEDIA/VIDEO/I{n}.SignalPresent"] = (
                f"input.{n}.signal",
                "bool",
            )
            self._paths[f"/V1/MEDIA/VIDEO/I{n}/HDCP.AllowedHdcpVersion"] = (
                f"input.{n}.hdcp_version",
                "str",
            )

    def _serial_paths(self, n: int) -> None:
        for key, prop in SERIAL_FIELDS.items():
            self._paths[f"/V1/MEDIA/SERIAL/P{n}.{prop}"] = (
                f"serial_{n}_{key}",
                "int" if key == "databits" else "str",
            )
        self._paths[f"/V1/MANAGEMENT/NETWORK/SERVICES/UART{n}.Port"] = (
            f"serial_{n}_tcp_port",
            "int",
        )
        self.set_state(
            f"serial_{n}_setup", "No downstream serial settings checked yet."
        )

    async def _post_connect(self) -> None:
        self._response_signature = None
        self._response_lines = []
        await self._get(VERSION)

    async def _initial_sync(self) -> None:
        # Only read/subscription requests on connect; do not change installation policies.
        nodes = sorted({path.rsplit(".", 1)[0] for path in self._paths})
        for node in nodes:
            await self._request("OPEN " + node)
        await self.poll()

    async def _close_session(self) -> None:
        if self._pending is not None and not self._pending.done():
            self._pending.set_exception(
                ConnectionError("The Taurus connection closed.")
            )
        self._response_signature = None
        self._response_lines = []

    async def _request(self, command: str) -> list[str]:
        _one_line(command)
        async with self._request_lock:
            if self.transport is None:
                raise ConnectionError("The Taurus is not connected.")
            self._signature = self._signature % 65535 + 1
            self._pending = asyncio.get_running_loop().create_future()
            try:
                await self.transport.send(
                    f"{self._signature:04X}#{command}\r\n".encode("ascii")
                )
                lines = await asyncio.wait_for(self._pending, 4)
            finally:
                self._pending.cancel()
                self._pending = None
            errors = [line for line in lines if re.match(r"^(?:nE|pE|mE|mF) ", line)]
            if errors:
                raise CommandRefusedError(
                    "Taurus refused the request: " + "; ".join(errors)
                )
            return lines

    async def _get(self, path: str) -> str:
        lines = await self._request("GET " + path)
        for line in lines:
            match = re.fullmatch(r"(?:pr|pw) " + re.escape(path) + r"=(.*)", line)
            if match:
                return _unescape(match[1])
        raise CommandRefusedError("Taurus returned no value for " + path)

    async def _write(self, path: str, value: Any) -> None:
        word = str(value).lower() if isinstance(value, bool) else str(value)
        await self._request(f"SET {path}={_escape(word)}")
        actual = await self._get(path)
        if path.endswith((".VolumePercent", ".VolumedB")):
            return  # The device can round a requested level; publish its actual reading.
        if actual != word:
            try:
                equal = abs(float(actual) - float(word)) < 0.01
            except ValueError:
                equal = False
            if not equal:
                raise CommandRefusedError(
                    f"Taurus kept {path} at {actual}; requested {word}."
                )

    async def on_data_received(self, data: bytes) -> None:
        # No await: older platforms may dispatch consecutive frames concurrently.
        for line in data.decode("ascii", "replace").splitlines():
            self._receive_line(line)

    def _receive_line(self, line: str) -> None:
        if re.fullmatch(r"\{[0-9A-Fa-f]{4}", line):
            self._response_signature = int(line[1:], 16)
            self._response_lines = []
            return
        if line == "}":
            self._finish_response()
            return
        if self._response_signature is not None and not line.startswith("CHG "):
            self._response_lines.append(line)
        self._read_property(line)

    def _finish_response(self) -> None:
        if self._response_signature == self._signature:
            self._resolve_pending()
        self._response_signature = None
        self._response_lines = []

    def _resolve_pending(self) -> None:
        if self._pending is not None and not self._pending.done():
            self._pending.set_result(self._response_lines[:])

    def _read_property(self, line: str) -> None:
        match = re.fullmatch(r"(?:pr|pw|CHG) ([^=]+)=(.*)", line)
        if not match or match[1] not in self._paths:
            return
        key, kind = self._paths[match[1]]
        try:
            self._publish(key, _value(match[2], kind))
        except ValueError:
            self.set_state(
                "last_error", "Taurus returned an invalid value for " + match[1]
            )

    def _publish(self, key: str, value: Any) -> None:
        if key.startswith(("input.", "output.")):
            kind, child, prop = key.split(".", 2)
            self.set_child_state(kind, int(child), prop, value)
        else:
            self.set_state(key, value)

    async def poll(self) -> None:
        errors = []
        for path in self._paths:
            try:
                await self._get(path)
            except CommandRefusedError as exc:
                errors.append(str(exc))
        self.set_state("last_error", "; ".join(errors[:3]))

    async def refresh_children(self) -> None:
        await self.poll()

    async def _liveness_probe(self) -> None:
        try:
            await self._get(VERSION)
        except CommandRefusedError:
            pass  # An error reply also proves the control connection is answering.

    async def send_command(
        self, command: str, params: dict[str, Any] | None = None
    ) -> Any:
        if command == "query_firmware":
            return await self._get(VERSION)
        if command == "refresh":
            await self.poll()
            return
        if command not in WIRES:
            raise CommandRefusedError("Unknown Taurus command: " + command)
        template = WIRES[command]
        values = self._command_values(params)
        wire = template.format(**values)
        await self._send_wire(wire)
        if command != "reboot":
            await self._read_after(command, values)

    def _command_values(self, params: dict | None) -> dict:
        values = {
            k: str(v).lower() if isinstance(v, bool) else v
            for k, v in (params or {}).items()
        }
        if "label" in values:
            values["label"] = _escape(values["label"])
        return values

    async def _send_wire(self, wire: str) -> None:
        if wire.startswith("SET "):
            path, value = wire[4:].split("=", 1)
            await self._write(path, _unescape(value))
        else:
            await self._request(wire)

    async def _read_after(self, command: str, values: dict[str, Any]) -> None:
        for path in self._readback_paths(command, values):
            await self._get(path)

    def _readback_paths(self, command: str, values: dict) -> list[str]:
        if command == "select_usb_host":
            return ["/V1/MEDIA/USB/XP/H1.ConnectedSource"]
        if command == "set_video_route_all":
            return [
                f"/V1/MEDIA/VIDEO/XP/O{n}.ConnectedSource"
                for n in range(1, OUTPUTS + 1)
            ]
        if command in ("set_video_route", "disconnect_video_output"):
            return [f"/V1/MEDIA/VIDEO/XP/O{values['output']}.ConnectedSource"]
        if command in ("set_audio_route", "disconnect_audio_output"):
            return ["/V1/MEDIA/AUDIO/XP/O4.ConnectedSource"]
        if "analog_volume" in command:
            return [
                "/V1/MEDIA/AUDIO/O4.VolumePercent",
                "/V1/MEDIA/AUDIO/O4.VolumedB",
            ]
        if "edid" in command:
            return ["/V1/EDID.EdidStatus"]
        return []

    async def set_device_setting(self, name: str, value: Any) -> None:
        usb = {"usb_policy": "Policy", "usb_follow_output": "VideoFollowPort"}
        if name in usb:
            await self._write("/V1/MEDIA/USB/AUTOSELECT/H1." + usb[name], value)
            return
        if name == "device_label":
            await self._write("/V1/MANAGEMENT/LABEL.DeviceLabel", value)
            return
        match = re.fullmatch(r"serial_(\d+)_(baudrate|parity|stopbits)", name)
        if not match or name not in self.DRIVER_INFO["device_settings"]:
            raise CommandRefusedError("Unknown Taurus setting: " + name)
        await self._write(
            f"/V1/MEDIA/SERIAL/P{match[1]}.{SERIAL_FIELDS[match[2]]}", value
        )

    async def prepare_bridge_port(self, port_id: str, params: dict[str, Any]) -> None:
        ports = {
            p["id"]: n for n, p in enumerate(self.DRIVER_INFO["bridge"]["ports"], 1)
        }
        if port_id not in ports:
            raise CommandRefusedError("This Taurus has no serial port " + port_id)
        n = ports[port_id]
        async with self._serial_lock:
            try:
                desired = self._serial_values(params)
                await self._prepare_serial(n, desired)
            except (
                CommandRefusedError,
                ConnectionError,
                TimeoutError,
                ValueError,
            ) as exc:
                detail = (
                    str(exc) or "No reply from the switcher; check its LW3 connection."
                )
                self.set_state(f"serial_{n}_setup", "Setup failed: " + detail)
                raise _setup_refusal(exc)

    def _serial_values(self, params: dict[str, Any]) -> dict[str, str]:
        """The port's values for a bound device's line settings; a setting it
        can't take raises SettingRefused naming it."""
        values = {}
        for key, default, noun, takes, takes_words in LINE_RULES:
            raw = params.get(key, default)
            written = "" if raw is None else str(raw).strip().upper()
            if written not in takes:
                raise SettingRefused(
                    f"The Taurus's RS-232 port can't use "
                    f"{PARITY_WORDS.get(written, written)} {noun}. It takes {takes_words}."
                )
            values[key] = takes[written]
        asked = str(params.get("flow_control", "none")).strip().lower()
        flow = next((f for flag, f in LEGACY_FLOW if params.get(flag)), FLOW_ASKED.get(asked))
        if flow:
            raise SettingRefused(
                f"The Taurus's RS-232 port can't use {flow} flow control. It takes none."
            )
        return {"baudrate": values["baudrate"], "parity": values["parity"],
                "stopbits": values["stopbits"]}

    async def _prepare_serial(self, n: int, desired: dict[str, str]) -> None:
        actual_port = int(
            await self._get(f"/V1/MANAGEMENT/NETWORK/SERVICES/UART{n}.Port")
        )
        if actual_port != 8000 + n:
            raise BridgeNotSetUp(
                f"RS-232 {n} on the Taurus uses network port {actual_port}; this device "
                f"connects through {8000 + n}. Set it back to {8000 + n} on the Taurus."
            )
        bits = await self._get(f"/V1/MEDIA/SERIAL/P{n}.DataBits")
        if bits != "8":
            raise BridgeNotSetUp(
                f"RS-232 {n} on the Taurus is set to {bits} data bits; this device "
                f"needs 8. Set it to 8 on the Taurus."
            )
        for field, wanted in desired.items():
            path = f"/V1/MEDIA/SERIAL/P{n}.{SERIAL_FIELDS[field]}"
            if await self._get(path) != wanted:
                await self._write(path, wanted)
        self.set_state(
            f"serial_{n}_setup",
            f"Line settings confirmed: {desired['baudrate']}, 8, {desired['parity']}, {desired['stopbits']}. Test the downstream reply.",
        )

"""AVPro Edge MXNet Dante, via the control box on the MENTOR network.

Python joins live endpoint subscriptions to the ordered channel bindings on
each matrix port. A port can span several devices and one source can occupy
multiple positions. A fixed YAML roster cannot express this join.

The CBOX answers queries. A Dante subscription routes audio, it does not
subscribe the control connection to changes. Poll the system and read back
after changes. A command echo alone never changes a route.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from typing import ClassVar

from openavc.drivers.base import BaseDriver, CommandParamError, ConnectionFaultError
from openavc.transport.frame_parsers import CallableFrameParser

try:
    from openavc.drivers.base import CommandRefusedError
except ImportError:
    CommandRefusedError = RuntimeError

_INFO = {
    "get_name": "config get name",
    "get_version": "config get version",
    "get_ipsetting": "config get ipsetting",
    "get_ipsetting2": "config get ipsetting2",
    "get_uptime": "config get uptime",
    "get_date": "config get date",
    "get_timezone": "config get timezone",
    "get_ntp": "config get ntp",
}
_STATUS = "dante get serverstatus"
_GRID = "dante get rowcol"
_DEVICES = "dante devicelist"
_LIST = "dante list"
_SIMPLE = {
    "get_name": "model",
    "get_version": "firmware",
    "get_date": "date",
    "get_timezone": "timezone",
    "get_ntp": "ntp",
}
_WRITES = {
    "route": "dante as IN{input} OUT{output}",
    "route_index": "dante asindex IN{input} OUT{output} {input_index} {output_index}",
    "unroute": "dante unas OUT{output}",
    "unroute_index": "dante unasindex OUT{output} {output_index}",
    "set_grid": "dante set rowcol {outputs} {inputs}",
    "bind_input_name": "dante bind IN{port} {endpoint} {channel}",
    "bind_output_name": "dante bind OUT{port} {endpoint} {channel}",
    "set_id": "dante set id {name} {endpoint}",
    "rename_tx": "dante set txchannel {name} {index} {endpoint}",
    "rename_rx": "dante set rxchannel {name} {index} {endpoint}",
    "describe_tx": "dante set txdescription {endpoint} {description}",
    "describe_rx": "dante set rxdescription {endpoint} {description}",
    "describe_tx_channel": "dante set txchdesc {index} {endpoint} {description}",
    "describe_rx_channel": "dante set rxchdesc {index} {endpoint} {description}",
    "set_sample_rate": "dante set samplerate {rate} {endpoint}",
    "set_encoding": "dante set encoding {bits} {endpoint}",
    "set_latency": "dante set latency {microseconds} {endpoint}",
    "remove_endpoint": "dante rm {endpoint}",
    "reboot_endpoint": "dante reboot {endpoint}",
    "factory_endpoint": "dante factory {endpoint}",
    "set_endpoint_dhcp": "dante set ip {endpoint} dhcp",
    "set_endpoint_static": "dante set ip {endpoint} static {address} {mask}",
    "set_av_static": "config set ip4addr static:{address}:{mask}:{gateway}",
    "set_av_dhcp": "config set ip4addr dhcp",
    "set_lan_static": "config set ip4addr2 static:{address}:{mask}:{gateway}",
    "set_lan_dhcp": "config set ip4addr2 dhcp",
    "set_lan_autoip": "config set ip4addr2 autoip",
    "reboot_cbox": "config set reboot",
    "factory_cbox": "config set restorefactory",
}
_PORT = re.compile(r"(IN|OUT)([1-9][0-9]*)")
_MAC = re.compile(r"[0-9A-Fa-f]{12}")
_STRUCTURE = re.compile(rb'\\.|[{}"]')


def _object_end(buf):
    depth = 0
    quoted = False
    for token in _STRUCTURE.finditer(buf):
        char = token[0]
        if char == b'"':
            quoted = not quoted
        if quoted:
            continue
        depth += {b"{": 1, b"}": -1}.get(char, 0)
        if depth == 0:
            return token.end()
    return None


def _frame(buf):
    # The removal notice is plain text. An object may arrive in pieces, next
    # to another object, or immediately after a banner without a newline.
    start = buf.find(b"{")
    if start != 0:
        return (b"", buf[start:]) if start > 0 else (None, b"")
    end = _object_end(buf)
    if end is None:
        return None, buf
    return buf[:end], buf[end:]


def _reply(data):
    try:
        doc = json.loads(data)
    except (ValueError, RecursionError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _matches(line, echo):
    if line == echo:
        return True
    # Older echo spellings for these two writes. Keep every argument exact.
    if line.startswith("dante set latency "):
        return echo == line.replace("set latency ", "set txlatency ", 1)
    if line.startswith("dante set rxdescription "):
        return echo == line.replace("set rxdescription ", "set txdescription ", 1)
    return False


def _accepted(doc, write=False):
    info = doc.get("info")
    if doc.get("code", 0) not in (0, "0"):
        raise CommandRefusedError(_reason(info))
    if write and not _success(info):
        raise CommandRefusedError(_reason(info))
    return info


def _success(info):
    if info is None:
        return True
    if not isinstance(info, str):
        return False
    return info.strip().upper() in ("", "OK", "RESET", "SUCCESS") or info.startswith(
        "IP Configuration(s) Applied."
    )


def _reason(info):
    if isinstance(info, str) and info.strip():
        return "Control box reply: " + " ".join(info.split())[:240]
    return "The control box refused the command."


def _server(info):
    if str(info) not in ("1", "0"):
        raise CommandRefusedError(
            "Check that the control box is running in Dante mode."
        )
    return str(info) == "1"


def _required(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing name or value")
    return value.strip()


def _positive(value):
    if not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise ValueError("Use a whole number greater than zero.")
    return int(value)


def _mac(value):
    address = _required(value).replace(":", "").replace("-", "").lower()
    if not _MAC.fullmatch(address):
        raise ValueError("Invalid device MAC address.")
    return address


def _text(value):
    if not isinstance(value, str):
        raise CommandParamError("Enter a text value.")
    if not value.strip() or not value.isprintable():
        raise CommandParamError(
            "Use a nonempty value on one line without control characters."
        )
    return value.strip()


def _ipv4(value, field):
    address = ipaddress.IPv4Address(value)
    if field == "mask":
        bits = bin(int(address))[2:].zfill(32)
        if "01" in bits:
            raise ValueError("Use a contiguous subnet mask.")
    return str(address)


def _word(name, value):
    text = _text(value)
    if name in ("address", "mask", "gateway"):
        return _ipv4(text, name)
    if name == "name" and re.search(r"\s", text):
        raise ValueError("Use a name without spaces.")
    return text


def _param(name, field, value):
    try:
        if name == "endpoint":
            return _mac(value)
        if field["type"] == "integer" or name in ("input", "output", "port"):
            return _positive(value)
        return _word(name, value)
    except ValueError as exc:
        raise CommandParamError(f"Check {field['label']}. {exc}") from exc


def _slot(value):
    parts = value.split("_")
    if len(parts) != 2:
        raise CommandParamError("Select a matrix channel.")
    try:
        return _positive(parts[0]), _positive(parts[1])
    except ValueError as exc:
        raise CommandParamError("Select a matrix channel.") from exc


def _indexed(command, p):
    out, rx = _slot(p["destination"])
    if command == "unroute_channel":
        return f"dante unasindex OUT{out} {rx}"
    inp, tx = _slot(p["source"])
    return f"dante asindex IN{inp} OUT{out} {tx} {rx}"


def _ethernet(prefix, info):
    parts = _required(info).split("/")
    if len(parts) != 4 or parts[0].lower() not in ("static", "dhcp", "autoip"):
        raise ValueError("Incomplete network settings")
    return {
        prefix + "_" + key: v
        for key, v in zip(("mode", "ip", "mask", "gateway"), parts)
    }


def _general(key, info):
    if key in _SIMPLE:
        return {_SIMPLE[key]: _required(info)}
    if key == "get_uptime":
        if not isinstance(info, dict):
            raise ValueError("Missing uptime")
        return {
            k: _required(info.get(field))
            for k, field in (
                ("uptime", "systemUptime"),
                ("clock", "currentTime"),
                ("load", "loadAverage"),
            )
        }
    return _ethernet("av" if key == "get_ipsetting" else "lan", info)


def _channel(entry):
    if isinstance(entry, str):
        return _required(entry)
    if isinstance(entry, dict):
        return _required(entry.get("name"))
    raise ValueError("Invalid channel")


def _object(value):
    if isinstance(value, dict):
        return value
    raise ValueError("Expected a complete record from the control box.")


def _check_channels(entries):
    if isinstance(entries, list):
        for ch in entries:
            _channel(ch)
        return
    raise ValueError("Incomplete device channels.")


def _roster(info):
    result = {}
    for key, entry in _object(info).items():
        item = _object(entry)
        mac = _mac(item.get("mac"))
        name = _required(item.get("id", key))
        if mac in result:
            raise ValueError("Repeated device address")
        _check_channels(item.get("txchannels", []))
        _check_channels(item.get("rxchannels", []))
        result[mac] = {**item, "id": name}
    return result


def _subscription(entry):
    if isinstance(entry, dict) and isinstance(entry.get("subscribe"), str):
        return entry["subscribe"].strip()
    return None


def _endpoint_values(item):
    tx = item.get("txchannels", [])
    rx = item.get("rxchannels", [])
    values = {
        "name": item["id"],
        "mac": item["mac"],
        "tx_count": len(tx),
        "rx_count": len(rx),
        "tx_names": ", ".join(map(_channel, tx)),
        "rx_names": ", ".join(map(_channel, rx)),
        "subscriptions": ", ".join(
            _channel(ch) + " ← " + _source_text(_subscription(ch)) for ch in rx
        ),
    }
    values.update(_attributes(item))
    return values


def _attributes(item):
    # A device list is a snapshot. Child updates merge, so omitted fields
    # must explicitly clear the previous assignment.
    values = {
        key: item[key] if isinstance(item.get(key), str) else ""
        for key in ("default_name", "ip", "version", "bindin", "bindout")
    }
    for key in ("is_host", "is_client", "selectedtx", "selectedrx"):
        values[key] = {"0": False, "1": True}.get(str(item.get(key)))
    # The device list contains a numeric heartbeat, with no expiry interval.
    beat = str(item.get("online", ""))
    values["heartbeat"] = int(beat) if re.fullmatch("[0-9]{1,19}", beat) else None
    return values


def _source_text(sub):
    if sub is None:
        return "Unknown"
    return sub or "Disconnected"


def _device_channels(item, mac, field):
    children = {}
    for i, ch in enumerate(item.get(field, []), 1):
        name = _channel(ch)
        values = {
            "name": f"{item['id']} · {name}",
            "device": item["id"],
            "mac": mac,
            "index": i,
            "channel": name,
        }
        if field == "rxchannels":
            values["subscription"] = _source_text(_subscription(ch))
        children[f"{mac}_{i}"] = values
    return children


def _devices(roster):
    children = {"endpoint": {}, "transmitter": {}, "receiver": {}}
    for mac, item in roster.items():
        children["endpoint"][mac] = _endpoint_values(item)
        children["transmitter"].update(_device_channels(item, mac, "txchannels"))
        children["receiver"].update(_device_channels(item, mac, "rxchannels"))
    return children


def _size(info):
    _object(info)
    rows, cols = _positive(info.get("rows")), _positive(info.get("cols"))
    if rows + cols > 16384:
        raise ValueError("Invalid matrix dimensions")
    return rows, cols


def _bindings(entries):
    slots = {}
    for entry in entries:
        _object(entry)
        index = _positive(entry.get("index"))
        if index in slots:
            raise ValueError("Duplicate position")
        slots[index] = (
            _required(entry.get("id")),
            _required(entry.get("name")),
            entry.get("sample_rate"),
        )
    return dict(sorted(slots.items()))


def _port_reply(prefix, value):
    if isinstance(value, list):
        return _bindings(value)
    route = value if isinstance(value, str) else "?"
    if prefix == "OUT" and re.fullmatch(r"(IN[1-9][0-9]*)?", route):
        return route
    raise ValueError("Invalid route")


def _check_inputs(ports, cols):
    if any(f"IN{i}" not in ports for i in range(1, cols + 1)):
        raise ValueError("Incomplete input list")


def _ports(info, rows, cols):
    ports = {}
    limits = {"IN": cols, "OUT": rows}
    for key, value in _object(info).items():
        match = _PORT.fullmatch(key)
        if not match:
            continue
        prefix, number = match.groups()
        if int(number) > limits[prefix]:
            raise ValueError("The grid changed during the read")
        ports[key] = _port_reply(prefix, value)
    _check_ports(ports, rows, cols)
    return ports


def _check_ports(ports, rows, cols):
    # A short reply must not erase the last complete channel roster.
    if any(f"OUT{i}" not in ports for i in range(1, rows + 1)):
        raise ValueError("Incomplete output list")
    if _shape(ports) != "Whole ports":
        _check_inputs(ports, cols)


def _index_ports(ports):
    origins = {}
    for key, slots in ports.items():
        if key.startswith("IN"):
            for index, (device, name, _) in slots.items():
                origins.setdefault(f"{name}@{device}", []).append((int(key[2:]), index))
    return origins


def _subscriptions(roster):
    sources = {}
    for item in roster.values():
        for ch in item.get("rxchannels", []):
            pair = item["id"], _channel(ch)
            sources[pair] = None if pair in sources else _subscription(ch)
    return sources


def _resolve(sub, origins):
    if sub is None:
        return "Unknown", ""
    if not sub:
        return "Disconnected", ""
    options = origins.get(sub, [])
    if not options:
        return "Outside matrix", ""
    if len(options) > 1:
        return "Ambiguous", ""
    port, index = options[0]
    return "Routed", f"{port}_{index}"


def _bound(port, num, index, entry):
    device, name, rate = entry
    props = {
        "port": num,
        "index": index,
        "device": device,
        "channel": name,
        "name": f"{port}.{index} · {device} · {name}",
    }
    props["sample_rate"] = _positive(rate) if rate is not None else None
    return props


def _position_data(port, num, slots, lookup):
    origins, subscriptions = lookup
    values = {}
    for index, entry in slots.items():
        props = _bound(port, num, index, entry)
        if port.startswith("OUT"):
            sub = subscriptions.get(entry[:2])
            status, src = _resolve(sub, origins)
            props.update(subscription=_source_text(sub), source=src, status=status)
        values[f"{num}_{index}"] = props
    return values


def _port_status(positions, ports):
    if not positions:
        return "Unassigned", 0
    states = {p["status"] for p in positions.values()}
    for state in ("Unknown", "Ambiguous", "Outside matrix"):
        if state in states:
            return state, 0
    if states == {"Disconnected"}:
        return "Disconnected", 0
    if "Disconnected" in states:
        return "Partial", 0
    return _whole_source(positions, ports)


def _source_indices(inputs, outputs):
    if len(inputs) == len(outputs):
        return outputs
    # Firmware 1.07 can feed every output stream from a stereo input.
    # Require a complete sequence of ordered repeats, even after a manual edit.
    if tuple(inputs) != (1, 2) or len(outputs) < 3:
        return []
    if outputs != list(range(1, len(outputs) + 1)):
        return []
    return [1 + i % 2 for i in range(len(outputs))]


def _whole_source(positions, ports):
    pairs = [_slot(p["source"]) for p in positions.values()]
    source = pairs[0][0]
    outputs = [p["index"] for p in positions.values()]
    expected = _source_indices(ports[f"IN{source}"], outputs)
    if pairs != [(source, index) for index in expected]:
        return "Split or remapped", 0
    return "Routed", source


def _port_state(port, slots, positions, ports):
    known = isinstance(slots, dict)
    label = ", ".join(f"{p['device']} · {p['channel']}" for p in positions.values())
    props = {
        "name": f"{port} · {label}" if label else port,
        "bindings_known": known,
        "bindings": label,
        "channel_count": len(positions),
    }
    if port.startswith("OUT"):
        status, source = _status_of_output(slots, positions, ports)
        subs = ", ".join(
            f"{p['index']}: {p['subscription']}" for p in positions.values()
        )
        props.update(
            source=source,
            status=status,
            subscriptions=subs,
            current=status != "Unknown",
        )
    return props


def _status_of_output(slots, positions, ports):
    if slots is None:
        return "Unknown", 0
    if isinstance(slots, str):
        if not slots:
            return "Disconnected", 0
        return "Routed", int(slots[2:])
    return _port_status(positions, ports)


def _mapping(info, size, roster):
    rows, cols = size
    ports = _ports(info, rows, cols)
    subs = _subscriptions(roster)
    origins = _index_ports(ports)
    children = {"input": {}, "output": {}, "input_channel": {}, "output_channel": {}}
    for prefix, kind, count in (("IN", "input", cols), ("OUT", "output", rows)):
        for num in range(1, count + 1):
            key = f"{prefix}{num}"
            slots = ports.get(key)
            entries = slots if isinstance(slots, dict) else {}
            positions = _position_data(key, num, entries, (origins, subs))
            children[kind + "_channel"].update(positions)
            props = _port_state(key, slots, positions, ports)
            if props.get("source", 0) > cols:
                raise ValueError("Unknown matrix input")
            children[kind][num] = props
    return children


def _shape(info):
    whole = any(isinstance(v, str) for k, v in info.items() if k.startswith("OUT"))
    detail = any(
        isinstance(v, (list, dict)) for k, v in info.items() if k.startswith("OUT")
    )
    if whole and detail:
        return "Ports and channels"
    return "Whole ports" if whole else "Channels"


def _probe_reply(data, query):
    doc = _reply(data)
    if doc.get("cmd") == query:
        return _accepted(doc)
    return None


async def _probe(reader, writer, query):
    parser = CallableFrameParser(_frame)
    writer.write((query + "\r\n").encode())
    await writer.drain()
    while chunk := await reader.read(4096):
        for data in parser.feed(chunk):
            reply = _probe_reply(data, query)
            if reply is not None:
                return reply
    raise ConnectionError("The control box closed the connection.")


class AVProEdgeMXNetDanteDriver(BaseDriver):
    DRIVER_INFO: ClassVar[dict] = {
        "id": "avproedge_mxnet_dante",
        "name": "AVPro Edge MXNet Dante",
        "manufacturer": "AVPro Edge",
        "category": "switcher",
        "version": "1.0.1",
        "author": "OpenAVC",
        "min_platform_version": "0.36.0",
        "source_url": "https://avproglobal.egnyte.com/dl/wgfnjhLP7P",
        "description": "Route Dante audio by matrix port or individual channel through an MXNet control box. View subscriptions, assign channels, name devices and adjust sample rate, encoding and latency.",
        "tags": ["dante", "mxnet", "audio", "matrix", "routing", "av-over-ip"],
        "transport": "tcp",
        "ports": [24],
        "protocols": ["mxnet_api"],
        "verified": False,
        "simulated": True,
        "compatible_models": [
            {
                "manufacturer": "AVPro Edge",
                "models": [
                    "AC-MXNET-CBOX-HA",
                    "AC-MXNET-DANTE-CBOX",
                    "AC-MXNET-DANTE-CBOX-HA",
                ],
                "confidence": "untested",
                "notes": "Use the AC-MXNET-CBOX-HA in Dante mode. The other names identify the Dante software and its control interface. For multiple channels per matrix port, use Dante firmware 1.07 or later.",
            }
        ],
        "discovery": {
            "port_open": [24],
            "manufacturer_alias": ["avpro edge", "avpro global", "avproedge"],
            "tcp_probe": {
                "port": 24,
                "send_ascii": "config get name\r\n",
                "expect_regex": r'"info"\s*:\s*"AC-MXNET-DANTE-CBOX(?:-HA)?"',
                "extract_manufacturer": "AVPro Edge",
                "extract": {
                    "model": {"regex": r'"info"\s*:\s*"(AC-MXNET-DANTE-CBOX(?:-HA)?)"'}
                },
                "timeout_ms": 2000,
            },
        },
        "help": {
            "overview": "Add the control box once. OpenAVC lists the Dante devices it manages and the channels assigned to each matrix port. Use Route input to output for a group, or Route one channel to split audio. The two matrix views use the channel order in MENTOR.",
            "setup": "1. Select Dante mode on the AC-MXNET-CBOX-HA. This mode needs a dedicated box. Switching modes interrupts MXNet video control.\n2. Connect AV/DANTE to the audio network and MENTOR/LAN to the control network. Enter the MENTOR/LAN address and TCP port 24.\n3. In MENTOR, expand each device and drag its transmit channels to inputs and receive channels to outputs. You can also use the Assign commands here. Refresh the system after making changes.\n4. Check sample rates and channel order. Matrix channel numbers start at 1 within each port. Device channel numbers start at 1 in the device list.",
            "connection": "If Discovery misses a renamed box, add its MENTOR/LAN address manually. Check Dante server online separately from the control connection. If only whole ports appear, use Route by channel number with the positions in MENTOR. When a channel appears on multiple inputs, check its subscription before choosing a route.",
        },
        "default_config": {
            "host": "",
            "port": 24,
            "poll_interval": 5,
            "reply_timeout": 8,
        },
        "config_schema": {
            "host": {
                "type": "string",
                "label": "MENTOR/LAN address",
                "required": True,
                "description": "Use the control network address shown in MENTOR.",
            },
            "port": {
                "type": "integer",
                "label": "TCP port",
                "default": 24,
                "required": True,
                "min": 1,
                "max": 65535,
            },
            "poll_interval": {
                "type": "integer",
                "label": "Refresh interval (seconds)",
                "default": 5,
                "min": 0,
                "description": "Read the server, devices and routes. Set to 0 for manual refresh and connection checks only.",
            },
            "reply_timeout": {
                "type": "integer",
                "label": "Reply timeout (seconds)",
                "default": 8,
                "min": 1,
                "max": 90,
                "advanced": True,
                "description": "Allow more time for large lists of Dante channels.",
            },
        },
        "state_variables": {
            "connected": {"type": "boolean", "label": "Connected"},
            "server_online": {
                "type": "boolean",
                "label": "Dante server online",
                "cloud_priority": "high",
            },
            "routes_current": {"type": "boolean", "label": "Route feedback complete"},
            "last_error": {
                "type": "string",
                "label": "Last error",
                "cloud_priority": "high",
            },
            "last_command": {"type": "string", "label": "Last change requested"},
            "last_result": {"type": "string", "label": "Control box reply"},
            "model": {"type": "string", "label": "Control box name"},
            "firmware": {"type": "string", "label": "Firmware version"},
            "uptime": {
                "type": "string",
                "label": "System uptime",
                "cloud_priority": "low",
            },
            "clock": {
                "type": "string",
                "label": "Current time",
                "cloud_priority": "low",
            },
            "load": {
                "type": "string",
                "label": "CPU load averages",
                "cloud_priority": "low",
            },
            "date": {
                "type": "string",
                "label": "Date and time",
                "cloud_priority": "low",
            },
            "timezone": {"type": "string", "label": "Time zone"},
            "ntp": {"type": "string", "label": "Time servers"},
            "input_count": {"type": "integer", "label": "Inputs", "min": 0},
            "output_count": {"type": "integer", "label": "Outputs", "min": 0},
            "endpoint_count": {"type": "integer", "label": "Dante devices", "min": 0},
            "routing_format": {"type": "string", "label": "Routing feedback format"},
            "av_mode": {"type": "string", "label": "AV/DANTE address mode"},
            "av_ip": {"type": "string", "label": "AV/DANTE IP address"},
            "av_mask": {"type": "string", "label": "AV/DANTE subnet mask"},
            "av_gateway": {"type": "string", "label": "AV/DANTE gateway"},
            "lan_mode": {"type": "string", "label": "MENTOR/LAN address mode"},
            "lan_ip": {"type": "string", "label": "MENTOR/LAN IP address"},
            "lan_mask": {"type": "string", "label": "MENTOR/LAN subnet mask"},
            "lan_gateway": {"type": "string", "label": "MENTOR/LAN gateway"},
        },
        "child_entity_types": {
            "endpoint": {
                "label": "Dante device",
                "label_plural": "Dante devices",
                "id_format": {"type": "string", "max_length": 64},
                "label_field": "name",
                "summary_fields": ["ip", "tx_count", "rx_count"],
                "state_variables": {
                    "name": {"type": "string", "label": "Device ID"},
                    "mac": {"type": "string", "label": "MAC address"},
                    "default_name": {"type": "string", "label": "Factory name"},
                    "ip": {"type": "string", "label": "IP address"},
                    "version": {"type": "string", "label": "Version"},
                    "bindin": {"type": "string", "label": "Matrix input"},
                    "bindout": {"type": "string", "label": "Matrix output"},
                    "tx_names": {"type": "string", "label": "Transmit channels"},
                    "rx_names": {"type": "string", "label": "Receive channels"},
                    "subscriptions": {
                        "type": "string",
                        "label": "Receive subscriptions",
                    },
                    "heartbeat": {
                        "type": "integer",
                        "label": "Reported online value",
                        "cloud_priority": "low",
                    },
                    "is_host": {"type": "boolean", "label": "Transmits audio"},
                    "is_client": {"type": "boolean", "label": "Receives audio"},
                    "selectedtx": {"type": "boolean", "label": "Transmitter selected"},
                    "selectedrx": {"type": "boolean", "label": "Receiver selected"},
                    "tx_count": {
                        "type": "integer",
                        "label": "Transmit channels",
                        "min": 0,
                    },
                    "rx_count": {
                        "type": "integer",
                        "label": "Receive channels",
                        "min": 0,
                    },
                },
            },
            "transmitter": {
                "label": "Transmit channel",
                "label_plural": "Transmit channels",
                "id_format": {"type": "string", "max_length": 64},
                "label_field": "name",
                "summary_fields": ["device", "channel"],
                "state_variables": {
                    "name": {"type": "string", "label": "Channel"},
                    "device": {"type": "string", "label": "Dante device"},
                    "channel": {"type": "string", "label": "Channel name"},
                    "mac": {"type": "string", "label": "MAC address"},
                    "index": {
                        "type": "integer",
                        "label": "Device channel number",
                        "min": 0,
                    },
                },
            },
            "receiver": {
                "label": "Receive channel",
                "label_plural": "Receive channels",
                "id_format": {"type": "string", "max_length": 64},
                "label_field": "name",
                "summary_fields": ["device", "channel"],
                "state_variables": {
                    "name": {"type": "string", "label": "Channel"},
                    "device": {"type": "string", "label": "Dante device"},
                    "channel": {"type": "string", "label": "Channel name"},
                    "mac": {"type": "string", "label": "MAC address"},
                    "index": {
                        "type": "integer",
                        "label": "Device channel number",
                        "min": 0,
                    },
                    "subscription": {
                        "type": "string",
                        "label": "Subscribed source",
                        "control": True,
                    },
                },
            },
            "input": {
                "label": "Input",
                "label_plural": "Inputs",
                "id_format": {"type": "integer", "min": 1},
                "label_field": "name",
                "summary_fields": ["channel_count", "bindings"],
                "state_variables": {
                    "name": {"type": "string", "label": "Port"},
                    "channel_count": {
                        "type": "integer",
                        "label": "Assigned channels",
                        "min": 0,
                    },
                    "bindings": {"type": "string", "label": "Channel assignments"},
                    "bindings_known": {
                        "type": "boolean",
                        "label": "Assignments reported",
                    },
                },
            },
            "input_channel": {
                "label": "Input position",
                "label_plural": "Input positions",
                "id_format": {"type": "string", "max_length": 64},
                "label_field": "name",
                "summary_fields": ["device", "channel", "sample_rate"],
                "state_variables": {
                    "name": {"type": "string", "label": "Matrix channel"},
                    "device": {"type": "string", "label": "Dante device"},
                    "channel": {"type": "string", "label": "Channel name"},
                    "port": {"type": "integer", "label": "Input number", "min": 0},
                    "index": {"type": "integer", "label": "Position on port", "min": 0},
                    "sample_rate": {
                        "type": "integer",
                        "label": "Sample rate",
                        "unit": "Hz",
                    },
                },
            },
            "output": {
                "label": "Output",
                "label_plural": "Outputs",
                "id_format": {"type": "integer", "min": 1},
                "label_field": "name",
                "summary_fields": ["status", "source"],
                "state_variables": {
                    "name": {"type": "string", "label": "Port"},
                    "channel_count": {
                        "type": "integer",
                        "label": "Assigned channels",
                        "min": 0,
                    },
                    "bindings": {"type": "string", "label": "Channel assignments"},
                    "bindings_known": {
                        "type": "boolean",
                        "label": "Assignments reported",
                    },
                    "source": {
                        "type": "integer",
                        "label": "Routed input",
                        "control": True,
                        "min": 0,
                        "help": "Zero means no single input is confirmed. Check route status.",
                    },
                    "status": {
                        "type": "string",
                        "label": "Route status",
                        "cloud_priority": "high",
                    },
                    "subscriptions": {"type": "string", "label": "Channel sources"},
                    "current": {"type": "boolean", "label": "Route known"},
                },
            },
            "output_channel": {
                "label": "Output position",
                "label_plural": "Output positions",
                "id_format": {"type": "string", "max_length": 64},
                "label_field": "name",
                "summary_fields": ["device", "channel", "sample_rate"],
                "state_variables": {
                    "name": {"type": "string", "label": "Matrix channel"},
                    "device": {"type": "string", "label": "Dante device"},
                    "channel": {"type": "string", "label": "Channel name"},
                    "port": {"type": "integer", "label": "Output number", "min": 0},
                    "index": {"type": "integer", "label": "Position on port", "min": 0},
                    "sample_rate": {
                        "type": "integer",
                        "label": "Sample rate",
                        "unit": "Hz",
                    },
                    "subscription": {"type": "string", "label": "Subscribed source"},
                    "source": {
                        "type": "string",
                        "label": "Routed input channel",
                        "control": True,
                    },
                    "status": {"type": "string", "label": "Subscription status"},
                },
            },
        },
        "routing": {
            "planes": [
                {
                    "label": "Audio ports",
                    "destination_child_type": "output",
                    "source_child_type": "input",
                    "command": "route",
                    "destination_param": "output",
                    "source_param": "input",
                    "route_property": "source",
                },
                {
                    "label": "Audio channels",
                    "destination_child_type": "output_channel",
                    "source_child_type": "input_channel",
                    "command": "route_channel",
                    "destination_param": "destination",
                    "source_param": "source",
                    "route_property": "source",
                },
            ]
        },
        "quick_actions": ["route", "route_channel", "unroute", "refresh"],
        "actions": [
            {
                "id": "test_connection",
                "kind": "setup",
                "label": "Test Dante connection",
                "icon": "plug-zap",
                "availability": "always",
            }
        ],
        "commands": {
            "refresh": {
                "label": "Refresh system",
                "help": "Read both networks, the Dante server, devices, channel assignments and routes.",
                "query_for": "server_online",
            },
            "route": {
                "label": "Route input to output",
                "help": "Send all assigned channels. On firmware 1.07 or later, a stereo input feeds every channel of a multichannel output.",
                "params": {
                    "input": {
                        "type": "child_id",
                        "label": "Input",
                        "required": True,
                        "child_type": "input",
                    },
                    "output": {
                        "type": "child_id",
                        "label": "Output",
                        "required": True,
                        "child_type": "output",
                    },
                },
            },
            "route_channel": {
                "label": "Route one channel",
                "help": "Pick the named channels assigned to the matrix in MENTOR.",
                "params": {
                    "source": {
                        "type": "child_id",
                        "label": "Input channel",
                        "required": True,
                        "child_type": "input_channel",
                    },
                    "destination": {
                        "type": "child_id",
                        "label": "Output channel",
                        "required": True,
                        "child_type": "output_channel",
                    },
                },
            },
            "route_index": {
                "label": "Route by channel number",
                "help": "Count from 1 within each matrix port. Check the order in MENTOR.",
                "params": {
                    "input": {
                        "type": "child_id",
                        "label": "Input",
                        "required": True,
                        "child_type": "input",
                    },
                    "output": {
                        "type": "child_id",
                        "label": "Output",
                        "required": True,
                        "child_type": "output",
                    },
                    "input_index": {
                        "type": "integer",
                        "label": "Channel within input",
                        "required": True,
                        "min": 1,
                    },
                    "output_index": {
                        "type": "integer",
                        "label": "Channel within output",
                        "required": True,
                        "min": 1,
                    },
                },
            },
            "unroute": {
                "label": "Disconnect output",
                "help": "Stop every subscription on this matrix output.",
                "params": {
                    "output": {
                        "type": "child_id",
                        "label": "Output",
                        "required": True,
                        "child_type": "output",
                    }
                },
            },
            "unroute_channel": {
                "label": "Disconnect one channel",
                "params": {
                    "destination": {
                        "type": "child_id",
                        "label": "Output channel",
                        "required": True,
                        "child_type": "output_channel",
                    }
                },
            },
            "unroute_index": {
                "label": "Disconnect by channel number",
                "help": "Count from 1 within the matrix output.",
                "params": {
                    "output": {
                        "type": "child_id",
                        "label": "Output",
                        "required": True,
                        "child_type": "output",
                    },
                    "output_index": {
                        "type": "integer",
                        "label": "Channel within output",
                        "required": True,
                        "min": 1,
                    },
                },
            },
            "set_grid": {
                "label": "Resize matrix",
                "help": "Set output rows first and input columns second.",
                "params": {
                    "outputs": {
                        "type": "integer",
                        "label": "Output rows",
                        "required": True,
                        "min": 1,
                    },
                    "inputs": {
                        "type": "integer",
                        "label": "Input columns",
                        "required": True,
                        "min": 1,
                    },
                },
                "confirm": "Resize the matrix? Check channel assignments and routes afterward.",
            },
            "bind_input": {
                "label": "Assign a channel to an input",
                "help": "Pick a transmit channel. Assign each channel in the order you want in MENTOR.",
                "params": {
                    "port": {
                        "type": "child_id",
                        "label": "Input",
                        "required": True,
                        "child_type": "input",
                    },
                    "channel": {
                        "type": "child_id",
                        "label": "Device channel",
                        "required": True,
                        "child_type": "transmitter",
                    },
                },
            },
            "bind_input_name": {
                "label": "Assign an input by channel name",
                "help": "Use the exact transmit channel name the device reports.",
                "params": {
                    "port": {
                        "type": "child_id",
                        "label": "Input",
                        "required": True,
                        "child_type": "input",
                    },
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    },
                    "channel": {
                        "type": "string",
                        "label": "Channel name",
                        "required": True,
                    },
                },
            },
            "bind_output": {
                "label": "Assign a channel to an output",
                "help": "Pick a receive channel. Assign each channel in the order you want in MENTOR.",
                "params": {
                    "port": {
                        "type": "child_id",
                        "label": "Output",
                        "required": True,
                        "child_type": "output",
                    },
                    "channel": {
                        "type": "child_id",
                        "label": "Device channel",
                        "required": True,
                        "child_type": "receiver",
                    },
                },
            },
            "bind_output_name": {
                "label": "Assign an output by channel name",
                "help": "Use the exact receive channel name the device reports.",
                "params": {
                    "port": {
                        "type": "child_id",
                        "label": "Output",
                        "required": True,
                        "child_type": "output",
                    },
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    },
                    "channel": {
                        "type": "string",
                        "label": "Channel name",
                        "required": True,
                    },
                },
            },
            "set_id": {
                "label": "Rename Dante device",
                "help": "Use a unique name without spaces.",
                "params": {
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    },
                    "name": {
                        "type": "string",
                        "label": "New device ID",
                        "required": True,
                    },
                },
            },
            "rename_tx": {
                "label": "Rename transmit channel",
                "help": "Use a unique name without spaces on this device.",
                "params": {
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    },
                    "index": {
                        "type": "integer",
                        "label": "Channel number",
                        "required": True,
                        "min": 1,
                        "help": "Count from 1 in the device channel list, before assigning channels to matrix ports.",
                    },
                    "name": {
                        "type": "string",
                        "label": "New channel name",
                        "required": True,
                    },
                },
            },
            "describe_tx": {
                "label": "Set transmit device description",
                "params": {
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    },
                    "description": {
                        "type": "string",
                        "label": "Description",
                        "required": True,
                    },
                },
            },
            "describe_tx_channel": {
                "label": "Set transmit channel description",
                "params": {
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    },
                    "index": {
                        "type": "integer",
                        "label": "Channel number",
                        "required": True,
                        "min": 1,
                        "help": "Count from 1 in the device channel list, before assigning channels to matrix ports.",
                    },
                    "description": {
                        "type": "string",
                        "label": "Description",
                        "required": True,
                    },
                },
            },
            "rename_rx": {
                "label": "Rename receive channel",
                "help": "Use a unique name without spaces on this device.",
                "params": {
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    },
                    "index": {
                        "type": "integer",
                        "label": "Channel number",
                        "required": True,
                        "min": 1,
                        "help": "Count from 1 in the device channel list, before assigning channels to matrix ports.",
                    },
                    "name": {
                        "type": "string",
                        "label": "New channel name",
                        "required": True,
                    },
                },
            },
            "describe_rx": {
                "label": "Set receive device description",
                "params": {
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    },
                    "description": {
                        "type": "string",
                        "label": "Description",
                        "required": True,
                    },
                },
            },
            "describe_rx_channel": {
                "label": "Set receive channel description",
                "params": {
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    },
                    "index": {
                        "type": "integer",
                        "label": "Channel number",
                        "required": True,
                        "min": 1,
                        "help": "Count from 1 in the device channel list, before assigning channels to matrix ports.",
                    },
                    "description": {
                        "type": "string",
                        "label": "Description",
                        "required": True,
                    },
                },
            },
            "set_sample_rate": {
                "label": "Set sample rate",
                "help": "Enter a rate the device supports, such as 44100, 48000, 88200 or 96000.",
                "params": {
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    },
                    "rate": {
                        "type": "integer",
                        "label": "Sample rate",
                        "required": True,
                        "min": 1,
                        "unit": "Hz",
                    },
                },
                "confirm": "Change the sample rate? Audio may be interrupted.",
            },
            "set_encoding": {
                "label": "Set encoding",
                "help": "Common depths are 16, 24 and 32 bits. Check the device first.",
                "params": {
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    },
                    "bits": {
                        "type": "integer",
                        "label": "Encoding",
                        "required": True,
                        "min": 1,
                        "unit": "bits",
                    },
                },
                "confirm": "Change the encoding? Audio may be interrupted.",
            },
            "set_latency": {
                "label": "Set latency",
                "help": "Enter microseconds. For example, 1000 µs is 1 ms.",
                "params": {
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    },
                    "microseconds": {
                        "type": "integer",
                        "label": "Latency",
                        "required": True,
                        "min": 1,
                        "unit": "µs",
                    },
                },
                "confirm": "Change the latency? Audio may be interrupted.",
            },
            "remove_endpoint": {
                "label": "Remove Dante device",
                "params": {
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    }
                },
                "confirm": "Remove this device from the control box list?",
            },
            "reboot_endpoint": {
                "label": "Restart Dante device",
                "params": {
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    }
                },
                "confirm": "Restart this device and interrupt its audio?",
            },
            "factory_endpoint": {
                "label": "Reset Dante device",
                "params": {
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    }
                },
                "confirm": "Erase the selected Dante device settings and restore factory defaults?",
            },
            "set_endpoint_dhcp": {
                "label": "Use DHCP on the Dante device",
                "help": "The device will restart.",
                "params": {
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    }
                },
                "confirm": "Change the Dante device network settings? The device will restart.",
            },
            "set_endpoint_static": {
                "label": "Use a static IP on the Dante device",
                "help": "The device will restart.",
                "params": {
                    "endpoint": {
                        "type": "child_id",
                        "label": "Dante device",
                        "required": True,
                        "child_type": "endpoint",
                    },
                    "address": {
                        "type": "string",
                        "label": "IPv4 address",
                        "required": True,
                    },
                    "mask": {
                        "type": "string",
                        "label": "Subnet mask",
                        "required": True,
                    },
                },
                "confirm": "Change the Dante device network settings? The device will restart.",
            },
            "set_av_dhcp": {
                "label": "Use DHCP on the AV/DANTE port",
                "help": "Dante devices may become unreachable.",
                "confirm": "Change the AV/DANTE port network settings? Dante devices may become unreachable.",
            },
            "set_av_static": {
                "label": "Use a static IP on the AV/DANTE port",
                "help": "Dante devices may become unreachable.",
                "params": {
                    "address": {
                        "type": "string",
                        "label": "IPv4 address",
                        "required": True,
                    },
                    "mask": {
                        "type": "string",
                        "label": "Subnet mask",
                        "required": True,
                    },
                    "gateway": {
                        "type": "string",
                        "label": "Default gateway",
                        "required": True,
                    },
                },
                "confirm": "Change the AV/DANTE port network settings? Dante devices may become unreachable.",
            },
            "set_lan_dhcp": {
                "label": "Use DHCP on the MENTOR/LAN port",
                "help": "OpenAVC may lose contact. Update the connection with the new address.",
                "confirm": "Change the MENTOR/LAN port network settings? OpenAVC may lose contact. Update the connection with the new address.",
            },
            "set_lan_static": {
                "label": "Use a static IP on the MENTOR/LAN port",
                "help": "OpenAVC may lose contact. Update the connection with the new address.",
                "params": {
                    "address": {
                        "type": "string",
                        "label": "IPv4 address",
                        "required": True,
                    },
                    "mask": {
                        "type": "string",
                        "label": "Subnet mask",
                        "required": True,
                    },
                    "gateway": {
                        "type": "string",
                        "label": "Default gateway",
                        "required": True,
                    },
                },
                "confirm": "Change the MENTOR/LAN port network settings? OpenAVC may lose contact. Update the connection with the new address.",
            },
            "set_lan_autoip": {
                "label": "Use AutoIP on the MENTOR/LAN port",
                "help": "OpenAVC may lose contact. Update the connection with the new address.",
                "confirm": "Change the MENTOR/LAN port network settings? OpenAVC may lose contact. Update the connection with the new address.",
            },
            "reboot_cbox": {
                # Allow up to two minutes for restart. Hardware timing is unmeasured.
                "restarts_device_for": 120,
                "label": "Restart control box",
                "confirm": "Restart the control box and interrupt control of the Dante system?",
            },
            "factory_cbox": {
                "label": "Reset control box",
                "confirm": "Erase the control box settings and restore factory defaults? You may need to reconnect at a new address.",
            },
            "get_name": {"label": "Read Control box name", "query_for": "model"},
            "get_version": {"label": "Read Firmware version", "query_for": "firmware"},
            "get_ipsetting": {"label": "Read AV/DANTE network", "query_for": "av_ip"},
            "get_ipsetting2": {
                "label": "Read MENTOR/LAN network",
                "query_for": "lan_ip",
            },
            "get_uptime": {"label": "Read Uptime and CPU load", "query_for": "uptime"},
            "get_date": {"label": "Read Date and time", "query_for": "date"},
            "get_timezone": {"label": "Read Time zone", "query_for": "timezone"},
            "get_ntp": {"label": "Read Time servers", "query_for": "ntp"},
            "get_server_status": {
                "label": "Read Dante server status",
                "query_for": "server_online",
            },
            "get_grid": {"label": "Read Matrix size", "query_for": "input_count"},
            "get_endpoints": {
                "label": "Read Dante devices",
                "query_for": "endpoint_count",
            },
            "get_routes": {
                "label": "Read Channels and routes",
                "query_for": "routes_current",
            },
        },
    }
    HEALTH_INTERVAL_S = 30
    HEALTH_TIMEOUT_S = 95
    HEALTH_FAULT_MESSAGE = (
        "The MXNet control box stopped answering. Check the MENTOR/LAN connection."
    )

    def __init__(self, device_id, config, state, events):
        super().__init__(device_id, config, state, events)
        self._gate = asyncio.Lock()
        self._waiting = None
        self._active = False
        self._roster = {}
        self._tick = 0

    def _transport_kwargs(self, transport_type, kwargs):
        kwargs["delimiter"] = None
        return kwargs

    def _create_frame_parser(self):
        return CallableFrameParser(_frame, max_buffer=4194304)

    async def _post_connect(self):
        self._active = True
        self._tick = 0
        async with self._gate:
            try:
                await self._read_general("get_name")
                await self._status()
            except (CommandRefusedError, ValueError) as exc:
                raise ConnectionFaultError(
                    "Check the control box address and select Dante mode.",
                    code="invalid_config",
                ) from exc

    async def _initial_sync(self):
        async with self._gate:
            await self._refresh(True)

    async def _close_session(self):
        self._active = False
        self._invalidate()
        if self._waiting:
            _, future = self._waiting
            if not future.done():
                future.set_exception(ConnectionError("The control box disconnected."))

    async def on_data_received(self, data):
        if not self._waiting:
            return
        line, future = self._waiting
        doc = _reply(data)
        if not future.done() and _matches(line, doc.get("cmd")):
            future.set_result(doc)

    def _lost_reply(self):
        self._active = False
        self._invalidate()
        self._force_disconnect("no_response", self.HEALTH_FAULT_MESSAGE)

    async def _ask(self, line, write=False):
        # The lock belongs to the complete operation, including its read-back.
        # Lose the session on silence. No sequence number separates a late echo
        # from a new request for the same operation.
        if not self._active or not getattr(self.transport, "connected", False):
            raise ConnectionError("The MXNet control box is disconnected.")
        line = _text(line)
        response = asyncio.get_running_loop().create_future()
        self._waiting = (line, response)
        try:
            await self.transport.send((line + "\r\n").encode())
            doc = await asyncio.wait_for(
                response, float(self.config.get("reply_timeout", 8))
            )
        except TimeoutError as exc:
            self._lost_reply()
            raise ConnectionFaultError(
                self.HEALTH_FAULT_MESSAGE, code="no_response"
            ) from exc
        except asyncio.CancelledError:
            self._cancel_wait()
            raise
        finally:
            self._waiting = None
        return _accepted(doc, write)

    def _cancel_wait(self):
        if self._active and self.connected:
            self._lost_reply()

    async def _liveness_probe(self):
        if self._gate.locked():
            return
        async with self._gate:
            try:
                await self._ask("config get name")
            except CommandRefusedError:
                return

    async def _read_general(self, key):
        info = await self._ask(_INFO[key])
        self.set_states(_general(key, info))

    async def _status(self):
        try:
            online = _server(await self._ask(_STATUS))
        except (CommandRefusedError, ConnectionError):
            self._invalidate()
            raise
        self.set_state("server_online", online)
        if not online:
            self._invalidate()
        return online

    def _invalidate(self):
        self.set_state("routes_current", False)
        # Retain the picker entries, but invalidate every view of the route.
        unknown = {
            "endpoint": {
                "bindin": "",
                "bindout": "",
                "selectedtx": None,
                "selectedrx": None,
                "subscriptions": "",
            },
            "receiver": {"subscription": "Unknown"},
            "input": {"bindings_known": False, "bindings": ""},
            "output": {
                "bindings_known": False,
                "bindings": "",
                "source": 0,
                "current": False,
                "status": "Unknown",
                "subscriptions": "",
            },
            "output_channel": {
                "source": "",
                "status": "Unknown",
                "subscription": "Unknown",
            },
        }
        writes = [
            (kind, n, fields)
            for kind, fields in unknown.items()
            for n in self.list_children(kind)
        ]
        if writes:
            self.set_children_state_batch(writes)

    def _publish(self, groups):
        writes = []
        for kind, members in groups.items():
            for local_id, fields in members.items():
                self.register_child(kind, local_id, initial_state=fields)
                writes.append((kind, local_id, fields))
            for old in set(self.list_children(kind)) - members.keys():
                self.deregister_child(kind, old)
        if writes:
            self.set_children_state_batch(writes)

    async def _read_grid(self):
        rows, cols = _size(await self._ask(_GRID))
        self.set_states({"input_count": cols, "output_count": rows})
        return rows, cols

    async def _read_devices(self):
        roster = _roster(await self._ask(_DEVICES))
        groups = _devices(roster)
        self._publish(groups)
        self._roster = roster
        self.set_state("endpoint_count", len(roster))

    async def _routes(self):
        try:
            size = await self._read_grid()
            await self._read_devices()
            info = await self._ask(_LIST)
            groups = _mapping(info, size, self._roster)
            self._publish(groups)
            self.set_states(
                {
                    "routing_format": _shape(info),
                    "routes_current": all(
                        x["current"] for x in groups["output"].values()
                    ),
                }
            )
        except (ValueError, CommandRefusedError, ConnectionError):
            self._invalidate()
            raise

    async def _refresh(self, full):
        issues = []
        if await self._status():
            try:
                await self._routes()
            except (CommandRefusedError, ValueError) as exc:
                issues.append(f"Cannot read the current routing. {exc}")
        else:
            issues.append(
                "The control box is reachable but its Dante server is offline."
            )
        if full:
            for key in _INFO:
                try:
                    await self._read_general(key)
                except (CommandRefusedError, ValueError):
                    issues.append(
                        self.DRIVER_INFO["commands"][key]["label"] + " failed."
                    )
        self.set_state("last_error", " ".join(issues))
        return issues

    async def poll(self):
        async with self._gate:
            self._tick += 1
            try:
                await self._refresh(self._tick % 6 == 0)
            except (CommandRefusedError, ValueError) as exc:
                self._invalidate()
                self.set_state("last_error", str(exc))

    async def refresh_children(self):
        await self.send_command("get_routes")
        return {
            kind: len(self.list_children(kind))
            for kind in self.DRIVER_INFO["child_entity_types"]
        }

    def _line(self, command, params):
        fields = self.DRIVER_INFO["commands"][command].get("params", {})
        p = {k: _param(k, spec, params.get(k)) for k, spec in fields.items()}
        if command in ("route_channel", "unroute_channel"):
            return _indexed(command, p)
        if command in ("bind_input", "bind_output"):
            return self._bind(command, p)
        return _WRITES[command].format(**p)

    def _bind(self, command, p):
        kind, prefix = (
            ("transmitter", "IN") if command == "bind_input" else ("receiver", "OUT")
        )
        selected = self.get_child_state(kind, p["channel"])
        if not selected.get("channel"):
            raise CommandParamError("Refresh the device list and pick a channel.")
        return f"dante bind {prefix}{p['port']} {_mac(selected['mac'])} {_text(selected['channel'])}"

    async def _read(self, command):
        if command == "refresh":
            issues = await self._refresh(True)
            if issues:
                raise CommandRefusedError(" ".join(issues))
        elif command in _INFO:
            await self._read_general(command)
        elif command == "get_server_status":
            await self._status()
        elif not await self._status():
            raise CommandRefusedError("The Dante server is offline.")
        else:
            await self._routes()

    async def _write(self, command, params):
        line = self._line(command, params)
        if line.startswith("dante ") and not await self._status():
            raise CommandRefusedError(
                "The Dante server is offline. Check MENTOR before changing routes or devices."
            )
        await self._change(command, line)

    async def _change(self, command, line):
        self.set_states(
            {
                "last_command": self.DRIVER_INFO["commands"][command]["label"],
                "last_result": "Waiting for the control box",
            }
        )
        try:
            info = await self._ask(line, True)
        except (CommandRefusedError, ConnectionError) as exc:
            self.set_state("last_result", str(exc))
            raise
        self.set_state("last_result", info or "Acknowledged")
        try:
            await self._read_back(line)
        except (CommandRefusedError, ValueError, ConnectionError) as exc:
            raise CommandRefusedError(
                "The control box acknowledged the change. Check the result in MENTOR before sending it again."
            ) from exc

    async def _read_back(self, line):
        if line.startswith("dante "):
            await self._routes()
        elif line.startswith("config set ip4addr2 "):
            await self._read_general("get_ipsetting2")
        elif line.startswith("config set ip4addr "):
            await self._read_general("get_ipsetting")
        else:
            self._invalidate()

    async def _execute(self, command, params):
        if command not in self.DRIVER_INFO["commands"]:
            raise CommandParamError("Choose a command from the MXNet Dante driver.")
        if command.startswith("get_") or command == "refresh":
            await self._read(command)
        else:
            await self._write(command, params or {})

    async def send_command(self, command, params=None):
        async with self._gate:
            try:
                await self._execute(command, params)
            except (ValueError, CommandRefusedError, ConnectionError) as exc:
                self.set_state("last_error", str(exc))
                raise
            self.set_state("last_error", "")
            return True

    async def run_setup_action(self, action_id, params, progress):
        if action_id != "test_connection":
            raise ValueError("Choose Test Dante connection.")
        host = str(self.config.get("host", "")).strip()
        if not host:
            raise ValueError("Enter the MENTOR/LAN address.")
        await progress("Checking the control box…", 20)
        if self.connected:
            async with self._gate:
                model = await self._ask("config get name")
                online = await self._status()
        else:
            model, online = await self._check_address(host)
        await progress("Read the Dante server status.", 100)
        status = "online" if online else "offline"
        return {
            "success": True,
            "message": f"{model} answered. The Dante server is {status}.",
        }

    async def _check_address(self, host):
        port = int(self.config.get("port", 24))
        local_ip = self.local_address(host) if hasattr(self, "local_address") else None
        connection = asyncio.open_connection(
            host, port, local_addr=(local_ip, 0) if local_ip else None
        )
        reader, writer = await asyncio.wait_for(connection, 5)
        try:
            model = _required(
                await asyncio.wait_for(_probe(reader, writer, "config get name"), 5)
            )
            info = await asyncio.wait_for(_probe(reader, writer, _STATUS), 5)
            return model, _server(info)
        finally:
            writer.close()
            await writer.wait_closed()

"""MXNet Dante control box with a small, editable audio matrix.

The two source devices and the two receivers are examples. Subscriptions
belong to the receiver channels. Changing a binding is distinct from
changing the audio received by that channel.
"""

from __future__ import annotations

import json
from typing import ClassVar

from openavc.simulator.tcp_simulator import TCPSimulator


def _response(line, info=None, code=None):
    doc = {"cmd": line}
    if info is not None:
        doc["info"] = info
    if code is not None:
        doc["code"] = code
    return (json.dumps(doc, separators=(",", ":")) + "\r\n").encode()


def _example(name, num, tx, rx):
    return {
        "id": name,
        "default_name": name,
        "mac": f"02:00:00:00:01:{num:02x}",
        "version": "1.0.1",
        "ip": f"192.0.2.{num + 10}",
        "online": 1740673211,
        "is_host": int(tx),
        "is_client": int(rx),
        "selectedtx": int(tx),
        "selectedrx": int(rx),
        "txchannels": ["Audio_L", "Audio_R"] if tx else [],
        "rxchannels": [
            {"name": "OUT-L", "subscribe": ""},
            {"name": "OUT-R", "subscribe": ""},
        ]
        if rx
        else [],
    }


def _roster():
    items = [
        _example("Lectern", 1, True, False),
        _example("Player", 2, True, False),
        _example("Front", 3, False, True),
        _example("Rear", 4, False, True),
    ]
    return {ep["mac"].replace(":", ""): ep for ep in items}


def _mode(port):
    return "txchannels" if port.startswith("IN") else "rxchannels"


def _label(name):
    return name.get("name") if isinstance(name, dict) else name


def _at(items, position):
    n = int(position)
    if n < 1 or n > len(items):
        raise ValueError("Channel position is outside the list.")
    return items[n - 1]


def _num(value):
    if not value.isdecimal() or int(value) < 1:
        raise ValueError("Enter a positive number.")
    return int(value)


def _route_sources(inputs, count):
    # Model the 1.07 stereo route as successive left/right pairs.
    if len(inputs) == 2 and count > 2:
        return [inputs[i % 2] for i in range(count)]
    return inputs


class AVProEdgeMXNetDanteSimulator(TCPSimulator):
    SIMULATOR_INFO: ClassVar[dict] = {
        "driver_id": "avproedge_mxnet_dante",
        "name": "AVPro Edge MXNet Dante Simulator",
        "category": "switcher",
        "transport": "tcp",
        "default_port": 24,
        "delimiter": "\r\n",
        "initial_state": {
            "server_online": True,
            "summary_only": False,
            "last_command": "",
            "front_left": "",
            "front_right": "",
            "firmware": "1.07",
            "model": "AC-MXNET-DANTE-CBOX",
        },
        "controls": [
            {"type": "toggle", "key": "server_online", "label": "Dante server online"},
            {
                "type": "toggle",
                "key": "summary_only",
                "label": "Return whole ports only",
            },
            {"type": "indicator", "key": "front_left", "label": "Front left source"},
            {"type": "indicator", "key": "front_right", "label": "Front right source"},
            {"type": "indicator", "key": "last_command", "label": "Last command"},
        ],
        "delays": {"command_response": 0.005},
    }

    def __init__(self, device_id, config=None):
        super().__init__(device_id, config)
        self._line_mode = True
        self._example_system()

    def _example_system(self):
        self._devices = _roster()
        self._ports = {}
        self._settings = {}
        self._net = {
            "ipsetting": "dhcp/192.0.2.2/255.255.255.0/192.0.2.1",
            "ipsetting2": "dhcp/198.51.100.2/255.255.255.0/198.51.100.1",
        }
        self._resize(3, 3)
        for port, mac in zip(("IN1", "IN2", "OUT1", "OUT2"), self._devices):
            for channel in self._devices[mac][_mode(port)]:
                self._bind(port, mac, _label(channel))
        self._route(["as", "IN1", "OUT1"])
        self._indicators()

    def _resize(self, rows, cols):
        if rows + cols > 16384:
            raise ValueError("Matrix too large for this simulator.")
        self._size = {"rows": rows, "cols": cols}
        self._ports = {
            f"{prefix}{n}": self._ports.get(f"{prefix}{n}", [])
            for prefix, count in (("IN", cols), ("OUT", rows))
            for n in range(1, count + 1)
        }

    def _mac(self, token):
        if token.lower() in self._devices:
            return token.lower()
        for mac, item in self._devices.items():
            if token == item["id"]:
                return mac
        raise ValueError("Unknown Dante device.")

    def _bind(self, port, token, name):
        mac = self._mac(token)
        item = self._devices[mac]
        available = [_label(ch) for ch in item[_mode(port)]]
        pair = mac, available.index(name)
        if pair not in self._ports[port]:
            self._ports[port].append(pair)

    def _device_list(self):
        # Derive bindings from the current grid, including after a resize.
        devices = {mac: dict(item) for mac, item in self._devices.items()}
        for port, entries in self._ports.items():
            field = "bindin" if port.startswith("IN") else "bindout"
            for mac, _ in entries:
                devices[mac][field] = port
        return {ep["id"]: ep for ep in devices.values()}

    def _binding(self, port, mac, offset, index):
        item = self._devices[mac]
        rate = self._settings.get((mac, "samplerate"), 48000)
        return {
            "name": _label(item[_mode(port)][offset]),
            "id": item["id"],
            "index": index,
            "sample_rate": rate,
        }

    def _sub(self, pair):
        mac, offset = pair
        device = self._devices[mac]
        return device["txchannels"][offset] + "@" + device["id"]

    def _rx(self, pair):
        mac, offset = pair
        return self._devices[mac]["rxchannels"][offset]

    def _source(self, output):
        subs = [self._rx(p)["subscribe"] for p in output]
        if not subs:
            return ""
        matches = [
            name
            for name, inputs in self._ports.items()
            if name.startswith("IN")
            and subs == [self._sub(p) for p in _route_sources(inputs, len(subs))]
        ]
        return matches[0] if len(matches) == 1 else ""

    def _matrix(self):
        if self.state["summary_only"]:
            return {
                port: self._source(entries)
                for port, entries in self._ports.items()
                if port.startswith("OUT")
            }
        return {
            port: [self._binding(port, m, o, n) for n, (m, o) in enumerate(entries, 1)]
            for port, entries in self._ports.items()
        }

    def _route(self, args):
        op, src, dest = args[:3]
        inputs = self._ports[src]
        outputs = self._ports[dest]
        if not inputs or not outputs:
            raise ValueError("Assign channels to both ports first.")
        if op == "asindex":
            source = _at(inputs, args[3])
            target = _at(outputs, args[4])
            self._rx(target)["subscribe"] = self._sub(source)
            return None
        for source, target in zip(_route_sources(inputs, len(outputs)), outputs):
            self._rx(target)["subscribe"] = self._sub(source)
        return "OK"

    def _clear(self, args):
        entries = self._ports[args[1]]
        if args[0] == "unasindex":
            entries = [_at(entries, args[2])]
        for pair in entries:
            self._rx(pair)["subscribe"] = ""

    def _indicators(self):
        channels = self._devices.get("020000000103", {}).get("rxchannels", [])
        for index, key in enumerate(("front_left", "front_right")):
            self.set_state(
                key, channels[index]["subscribe"] if index < len(channels) else ""
            )

    def _general(self, words):
        item = words[2]
        if words[1] == "get":
            status = {
                "version": self.state["firmware"],
                "name": self.state["model"],
                "date": "2025-04-25 16:00:05",
                "timezone": "UTC+0",
                "ntp": "0.us.pool.ntp.org/1.us.pool.ntp.org",
                "uptime": {
                    "systemUptime": "up 4 days 21:18",
                    "currentTime": "12:05:41",
                    "loadAverage": "2.59, 0.00, 2.86",
                },
            }
            return {**status, **self._net}[item]
        if item == "restorefactory":
            self._example_system()
            return "RESET"
        if item == "reboot":
            return None
        key = {"ip4addr": "ipsetting", "ip4addr2": "ipsetting2"}[item]
        value = words[3].replace(":", "/")
        if value in ("dhcp", "autoip"):
            value += "/" + self._net[key].split("/", 1)[1]
        self._net[key] = value
        return None

    def _rename(self, mac, key, name, index):
        item = self._devices[mac]
        if key == "id":
            self._change_id(item, name)
            return

        channels = item[key + "s"]
        _at(channels, index)
        if name in [_label(ch) for ch in channels]:
            raise ValueError("That channel name is already in use.")
        if key == "rxchannel":
            channels[index - 1]["name"] = name
        else:
            channels[index - 1] = name

    def _change_id(self, item, name):
        names = [e["id"] for e in self._devices.values() if e is not item]
        if name in names:
            raise ValueError("That device ID is already in use.")
        item["id"] = name

    def _names(self, words):
        key, name = words[:2]
        index = _num(words[2]) if key != "id" else 1
        mac = self._mac(words[-1])
        before = [
            self._sub((mac, i)) for i in range(len(self._devices[mac]["txchannels"]))
        ]
        self._rename(mac, key, name, index)
        after = [self._sub((mac, i)) for i in range(len(before))]
        renamed = dict(zip(before, after))
        for item in self._devices.values():
            for ch in item["rxchannels"]:
                ch["subscribe"] = renamed.get(ch["subscribe"], ch["subscribe"])
        return "OK"

    def _format(self, key, words):
        mac = self._mac(words[2])
        value = _num(words[1])
        if key == "samplerate" and value not in (44100, 48000, 88200, 96000):
            return "This device does not support this sample rate."
        if key == "encoding" and value not in (16, 24, 32):
            return "This device does not support this encoding."
        self._settings[mac, key] = value
        return "OK"

    def _setting(self, words):
        key = words[0]
        if key == "rowcol":
            self._resize(_num(words[1]), _num(words[2]))
            return None
        if key in ("id", "txchannel", "rxchannel"):
            return self._names(words)
        if key in ("samplerate", "encoding", "latency"):
            return self._format(key, words)
        if key == "ip":
            mac = self._mac(words[1])
            self._devices[mac]["ip"] = (
                words[3] if words[2] == "static" else "192.0.2.100"
            )
            return "IP Configuration(s) Applied. Device(s) will now reboot for changes to take effect."
        return self._describe(key, words)

    def _describe(self, key, words):
        if key in ("txdescription", "rxdescription"):
            self._settings[self._mac(words[1]), key] = " ".join(words[2:])
        elif key in ("txchdesc", "rxchdesc"):
            mac = self._mac(words[2])
            index = _num(words[1])
            _at(self._devices[mac][key[:2] + "channels"], index)
            self._settings[mac, key, index] = " ".join(words[3:])
        else:
            raise ValueError("Unknown setting.")
        return "OK"

    def _manage(self, op, token):
        mac = self._mac(token)
        if op == "reboot":
            return "OK"
        for port, entries in self._ports.items():
            self._ports[port] = [p for p in entries if p[0] != mac]
        self._settings = {k: v for k, v in self._settings.items() if k[0] != mac}
        if op == "rm":
            del self._devices[mac]
        else:
            self._devices[mac] = _roster()[mac]
        return "OK"

    def _audio(self, words):
        op = words[0]
        if op == "get":
            return {
                "rowcol": self._size,
                "serverstatus": int(self.state["server_online"]),
            }[words[1]]
        if op == "devicelist":
            return self._device_list()
        if op == "list":
            return self._matrix()
        return self._change(words)

    def _change(self, words):
        op = words[0]
        if op == "set":
            return self._setting(words[1:])
        if op == "bind":
            self._bind(words[1], words[2], " ".join(words[3:]))
            return "OK"
        if op in ("as", "asindex"):
            return self._route(words)
        if op in ("unas", "unasindex"):
            return self._clear(words)
        if op in ("rm", "factory", "reboot"):
            return self._manage(op, words[1])
        raise ValueError("Unknown command.")

    def handle_command(self, data):
        line = data.decode("utf8", errors="replace").strip()
        self.set_state("last_command", line)
        try:
            return self._dispatch(line)
        except (KeyError, ValueError, IndexError) as exc:
            return _response(line, str(exc), 1)

    def _dispatch(self, line):
        words = line.split()
        if words[0] == "config":
            return _response(line, self._general(words), 0)
        if words[0] != "dante":
            raise ValueError("Unknown command.")
        if not self.state["server_online"] and line != "dante get serverstatus":
            raise ValueError("Dante server unavailable.")
        info = self._audio(words[1:])
        self._indicators()
        return self._ack(words, line, info)

    def _ack(self, words, line, info):
        if words[1] == "rm":
            return f"devDantDel:{words[2]}\r\n".encode() + _response(line, info)
        if words[1:3] == ["set", "latency"]:
            return _response(line.replace("set latency ", "set txlatency ", 1), None, 0)
        if words[1:3] == ["set", "rxdescription"]:
            return _response(
                line.replace("set rxdescription ", "set txdescription ", 1), info, 0
            )
        return _response(line, info)

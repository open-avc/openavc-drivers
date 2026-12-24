"""Local switcher simulator with separate allocation, command and field sockets."""

from __future__ import annotations

import asyncio
import struct
from contextlib import suppress
from typing import ClassVar

from openavc.simulator.tcp_simulator import TCPSimulator

_OK = bytes.fromhex("08 00 00 00 01 00 00 00")
_NO = bytes.fromhex("08 00 00 00 00 00 00 00")
_BUS = 0x20000
_ME = 0x70000
_FTB = 0x7000A
_MEMORY = 0x80001
_STILL = 0xA0002


def _float(value):
    return struct.unpack("<I", struct.pack("<f", value))[0]


def _packet(code, values):
    return struct.pack("<II", 8 + 8 * len(values), code) + b"".join(
        struct.pack("<II", key, value) for key, value in values.items()
    )


async def _read(reader):
    size = await reader.readexactly(4)
    length = int.from_bytes(size, "little")
    if not 8 <= length <= 65536 or length % 4:
        raise ConnectionError("Invalid frame size")
    return size + await reader.readexactly(length - 4)


async def _ports(on_field, on_command):
    # Bind both sides before advertising the pair. Either parity may
    # come back from the OS when the first listener asks for port 0.
    for _ in range(32):
        first = await asyncio.start_server(on_field, "127.0.0.1", 0)
        port = first.sockets[0].getsockname()[1]
        try:
            if port % 2 and port < 65535:
                second = await asyncio.start_server(on_command, "127.0.0.1", port + 1)
                return port, [first, second]
        except OSError:
            pass
        first.close()
        await first.wait_closed()
    raise OSError("The simulator could not reserve two adjacent ports.")


class _ModelResponder(asyncio.DatagramProtocol):
    def __init__(self, simulator):
        self._sim = simulator

    def connection_made(self, transport):
        self._transport = transport

    def datagram_received(self, data, addr):
        reply = self._sim.model_reply(data)
        if reply:
            self._transport.sendto(reply, addr)


class DatavideoDvipSimulator(TCPSimulator):
    SIMULATOR_INFO: ClassVar[dict] = {
        "driver_id": "datavideo_dvip",
        "name": "Datavideo DVIP Switchers Simulator",
        "category": "switcher",
        "transport": "tcp",
        "default_port": 5009,
        "initial_state": {
            "program": 1,
            "preview": 2,
            "background": True,
            "transition_type": "Mix",
            "busy": False,
            "refuse": False,
            "model": "SE-3200",
            "report_model": True,
        },
        "controls": [
            {"key": "model", "type": "indicator", "label": "Switcher"},
            {"key": "program", "type": "slider", "label": "Program input", "min": 0, "max": 12, "step": 1},
            {"key": "preview", "type": "slider", "label": "Preview input", "min": 0, "max": 12, "step": 1},
            {"key": "background", "type": "toggle", "label": "Include background"},
            {"key": "transition_type", "type": "indicator", "label": "Transition type"},
            {"key": "report_model", "type": "toggle", "label": "Answer model requests"},
            {"key": "busy", "type": "toggle", "label": "All controller pairs occupied"},
            {"key": "refuse", "type": "toggle", "label": "Reject changes"},
        ],
    }

    def __init__(self, device_id, config=None):
        super().__init__(device_id, config)
        self._delimiter = None
        self._line_mode = False
        self._servers = []
        self._channels = set()
        self._sessions = set()
        self._pair_port = 0
        self._saved = {}
        self._stills = {1: 1}
        self._buffers = {}
        model = self.config.get("model", "SE-3200")
        self._udp = None
        self.set_state("model", "SE-3200" if model == "Automatic" else model)
        self._count = {"SE-650": 4, "SE-1200MU": 6}.get(model, 12)
        self._pgm = _BUS + (148 if self._count == 12 else 86)
        self._bg = _BUS + (139 if self._count == 12 else 79)
        self._fade = _BUS + (195 if self._count == 12 else 133)
        self._values = self._initial()
        self._saved[1] = self._snapshot()

    def _initial(self):
        large = self._count == 12
        result = {_BUS + i: 0 for i in range(206 if large else 166)}
        result.update({self._pgm: 1, self._pgm + 1: 2, self._bg: 1, _BUS: 1})
        for section, size in ((5, 20), (6, 45), (7, 15), (8, 7), (10, 6)):
            result.update({section * 65536 + i: 0 for i in range(size)})
        for engine in (_ME, _ME + 5, _FTB):
            result[engine] = 8
            result[engine + 3] = 30
        result.update(self._input_defaults(large))
        if large:
            for start in (0x20100, 0x20200):
                result.update({start + i: 0 for i in range(148)})
        return result

    def _input_defaults(self, large):
        result = {}
        for i in range(self._count):
            channel = 0x30000 + 16 * i
            result.update({channel + j: 0 for j in range(14)})
            result[channel + 3] = 1
            result[channel + 1] = _float(1)
            result[channel + 2] = _float(100)
            result[(10 if large else 7) + i] = 0
        return result

    def _snapshot(self):
        return {a: v for a, v in self._values.items() if 2 <= a >> 16 <= 6}

    def set_state(self, key, value):
        if key in ("program", "preview"):
            return self._select_input(key, int(value))
        if key == "background":
            self._values[self._bg] = int(value)
        super().set_state(key, value)

    def _select_input(self, key, number):
        if 0 <= number <= self._count:
            self._values[self._pgm + int(key == "preview")] = number
            super().set_state(key, number)

    def _sync(self):
        for i, bus in enumerate(("program", "preview")):
            super().set_state(bus, self._values[self._pgm + i])
        super().set_state("background", bool(self._values[self._bg]))
        mode = self._values[self._pgm + 2]
        super().set_state("transition_type", {0: "Mix", 1: "Wipe", 2: "Clip", 3: "DVE"}.get(mode, "Unknown"))

    def _take(self):
        p = self._pgm
        v = self._values
        if v[self._bg]:
            v[p], v[p + 1] = v[p + 1], v[p]
        for i in range(4 if self._count == 12 else 2):
            if v[self._bg + 1 + i]:
                v[_BUS + 19 + i * 30] ^= 1
        if v[p - 1]:
            v[p - 2] ^= 1
        v[_BUS + 1] = 0

    def _finish(self, addr):
        v = self._values
        if addr == _ME:
            self._take()
        elif addr == _FTB and v[self._fade]:
            v[self._fade + 2] = _float(0 if v[self._fade + 1] else 100)
            v[self._fade + 1] ^= 1
        elif addr == _ME + 5:
            for i in range(2):
                if v[self._fade - 6 + i]:
                    v[self._fade - 42 + 18 * i] ^= 1

    def _transition(self, addr, op):
        if op in (1, 3, 5, 6):
            self._finish(addr)
        self._values[addr] = 8
        self._values[addr + 2] = {0: 0, 2: 4, 4: 1, 7: 0}.get(op, 3)

    def _storage(self, addr, op):
        v = self._values
        base = addr & 0xFFFF0000
        slot = v[base]
        index = v[base + 1]
        store = self._saved if addr == _MEMORY else self._stills
        result = 0
        if op == 1:
            result = self._recall(addr, store.get(slot), index)
        elif op == 2:
            store[slot] = self._snapshot() if addr == _MEMORY else self._buffers.get(index, 0)
        elif addr == _STILL and op == 3:
            self._buffers[index] = v[self._pgm]
        else:
            result = self._delete(store, slot)
        v.update({addr: 0, addr + 1: 2 if result else 0, addr + 2: result})

    def _recall(self, addr, stored, index):
        if stored is None:
            return 2
        if addr == _MEMORY:
            self._values.update(stored)
        else:
            self._buffers[index] = stored
        return 0

    def _delete(self, store, slot):
        if slot not in store:
            return 2
        del store[slot]
        return 0

    def _set(self, changes):
        if self.get_state("refuse") or not changes.keys() <= self._values.keys():
            return _NO
        self._values.update(changes)
        for addr, value in changes.items():
            if addr in (_ME, _ME + 5, _FTB):
                self._transition(addr, value)
            elif addr in (_MEMORY, _STILL):
                self._storage(addr, value)
            elif addr == _BUS + 1 and value == _float(100):
                self._take()
        self._sync()
        return _OK

    def handle_command(self, data):
        if data == bytes.fromhex("08 00 00 00 01 00 aa 55"):
            occupied = self.get_state("busy") or self._channels
            return struct.pack("<II", 8, 0xAA550000 | (65535 if occupied else self._pair_port))
        return _NO

    def _reply(self, packet):
        code = struct.unpack_from("<I", packet, 4)[0]
        if code == 1 and len(packet) % 8 == 0:
            return self._set(dict(struct.iter_unpack("<II", packet[8:])))
        if code == 0:
            keys = [k for (k,) in struct.iter_unpack("<I", packet[8:])]
            if set(keys) <= self._values.keys():
                return _packet(1, {k: self._values[k] for k in keys})
        return _NO

    async def _read_messages(self, reader, buffer=None):
        try:
            return [await _read(reader)]
        except (EOFError, OSError):
            return None

    def model_reply(self, data):
        if self._silenced or not self.get_state("report_model"):
            return None
        if data != bytes.fromhex("00 12 81 41 47 45 54 5F 4D 4F 44 45 4C 5F 4E 41 4D 45"):
            return None
        self.log_protocol("in", data)
        name = self.get_state("model").encode("ascii")
        reply = struct.pack(">HBB16s", 20, 129, 65, name)
        self.log_protocol("out", reply)
        return reply

    async def start(self, port):
        self._pair_port, self._servers = await _ports(self._fields, self._commands)
        try:
            await super().start(port)
            self._udp, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: _ModelResponder(self), local_addr=("127.0.0.1", self.port)
            )
        except BaseException:
            await self.stop()
            raise

    async def stop(self):
        if self._udp:
            self._udp.close()
            self._udp = None
        for server in self._servers:
            server.close()
        for writer in list(self._channels):
            writer.close()
        await super().stop()
        await asyncio.gather(*(s.wait_closed() for s in self._servers))
        await asyncio.gather(*self._sessions, return_exceptions=True)
        self._servers = []

    async def _serve(self, reader, writer, handler):
        self._channels.add(writer)
        task = asyncio.current_task()
        self._sessions.add(task)
        try:
            await handler(reader, writer)
        except (OSError, EOFError, TimeoutError):
            pass
        finally:
            self._channels.discard(writer)
            self._sessions.discard(task)
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def _commands(self, reader, writer):
        await self._serve(reader, writer, self._command_loop)

    async def _fields(self, reader, writer):
        await self._serve(reader, writer, self._field_loop)

    async def _command_loop(self, reader, writer):
        while self._running:
            packet = await _read(reader)
            self.log_protocol("in", packet)
            if not self._silenced:
                response = self._reply(packet)
                writer.write(response)
                self.log_protocol("out", response)
                await writer.drain()

    async def _field_loop(self, reader, writer):
        previous = {}
        while self._running:
            if not self._silenced:
                delta = {k: v for k, v in self._values.items() if previous.get(k) != v}
                previous.update(delta)
                message = _packet(0, delta)
                writer.write(message)
                if delta:
                    self.log_protocol("out", message)
                await writer.drain()
                await self._ack(reader)
            await asyncio.sleep(0.02)

    async def _ack(self, reader):
        packet = await asyncio.wait_for(_read(reader), 4)
        if len(packet) % 8:
            raise ConnectionError("Expected a field reply")
        if len(packet) > 8:
            self.log_protocol("in", packet)
            self._set(dict(struct.iter_unpack("<II", packet[8:])))

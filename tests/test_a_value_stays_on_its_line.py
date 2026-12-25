"""A value with a line break in it never sends a device a second command.

Most text protocols end a command at a line break, so a name, a message or a
path placed in a command as it came sends whatever follows its line break as a
command of its own. A script, a variable, another device's text and the REST
API can all carry one. The platform holds a YAML driver's values to one line;
a Python driver builds its own lines, so it refuses the value (or escapes it)
where it sends.

Every Python driver that ships a simulator runs against it over a real
connection. Each command parameter and device setting that takes text is sent
``<text>, line break, <text>``, through the platform's own check of the value
first, and what the driver writes to its connection is read: the text after
the break must never stand at the start of a line there.

``A_BREAK_IS_ORDINARY`` lists the drivers whose protocol carries a line break
inside a message, with how. A driver there that no longer sends one is named
too, so the list stays true.
"""

from __future__ import annotations

import asyncio
import json
from functools import partial
from pathlib import Path

import pytest

from _platform_probe import driver_info, load_driver, python_drivers
from _simulated_device import CONFIG, class_with, required_config
from catalog_files import simulator_files

REPO_ROOT = Path(__file__).resolve().parent.parent

# driver id -> how its messages are framed, so a line break inside one is text.
A_BREAK_IS_ORDINARY: dict[str, str] = {
    "behringer_wing": "OSC: a string runs to its null byte",
    "bss_soundweb_london": "binary: text carries its length, inside a checksummed frame",
    "qlab": "OSC: a string runs to its null byte",
    "racklink_rlnk": "binary: a frame carries its length and a checksum",
    "visual_productions_cuecore3": "OSC: a string runs to its null byte",
    "wolfvision_cynap": "binary: a frame carries its length",
}

# Text a driver might take: a word, a number, an address. The second half is
# what must not start a line.
_TEXTS = ("zqjx", "7391", "192.0.2.73")
_BREAKS = ("\n", "\r")
_FILLERS = ("1", "zq", "192.0.2.5", "00:11:22:33:44:55", "2026-01-01 10:00:00", "/zq")

# A command is given up on once it has written nothing for this long, or after
# the cap: some ask the device several things before they send the value.
_SILENCE = 0.3
_COMMAND_CAP = 3.0
_CONNECT_TIMEOUT = 30
# A wait this short is a gap between commands.
_PACING = 1.0


def _transports(info: dict) -> set[str]:
    return {t for t in (info.get("transport"), *(info.get("transports") or [])) if t}


def _cases() -> dict[str, Path]:
    """Every Python driver with a simulator, except those that only speak HTTP:
    a request carries its values percent-encoded or in a body."""
    simulated = {path.name.removesuffix("_sim.py") for path in simulator_files(REPO_ROOT)}
    return {path.stem: path for path, module in python_drivers()
            if path.stem in simulated and _transports(driver_info(module) or {}) != {"http"}}


class _Wire:
    """What the driver writes to its connections, apart from what its
    simulator, in the same process, writes back."""

    def __init__(self, monkeypatch, sim_port: int) -> None:
        # Each write on its own: two of them side by side are not one line.
        self.sent: list[bytes] = []
        self.wrote = asyncio.Event()
        wire = self
        write = asyncio.StreamWriter.write

        def stream_write(writer, data):
            here = writer.get_extra_info("sockname") or ("", 0)
            if here[1] != sim_port:
                wire.sent.append(bytes(data).lower())
                wire.wrote.set()
            return write(writer, data)

        monkeypatch.setattr(asyncio.StreamWriter, "write", stream_write)
        from openavc.transport.udp import UDPTransport

        for name in ("send", "send_to"):
            send = getattr(UDPTransport, name)

            async def udp_send(transport, data, *where, _send=send):
                wire.sent.append(bytes(data).lower())
                wire.wrote.set()
                return await _send(transport, data, *where)

            monkeypatch.setattr(UDPTransport, name, udp_send)

    async def writes_again(self, sending: asyncio.Future) -> bool:
        """Wait for the next write. False once the call is over, or has
        written nothing for a while."""
        self.wrote.clear()
        wrote = asyncio.ensure_future(self.wrote.wait())
        await asyncio.wait({sending, wrote}, timeout=_SILENCE, return_when=asyncio.FIRST_COMPLETED)
        wrote.cancel()
        return wrote.done() and not wrote.cancelled() and not sending.done()

    def starts_a_line(self, text: str) -> bool:
        return any(end + text.encode() in sent for sent in self.sent for end in (b"\n", b"\r"))

    def carries(self, text: str) -> bool:
        return any(text.encode() in sent for sent in self.sent)


def _shorten_pacing(monkeypatch) -> None:
    """The gaps a driver leaves between commands are for a device; its
    simulator answers in a fraction of them. Longer waits stay as they are."""
    sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda delay, *result: sleep(
        delay / 25 if delay <= _PACING else delay, *result))


def _text_params(commands: dict) -> list[tuple[str, str]]:
    return [(command, name) for command, cdef in commands.items()
            for name, pdef in (cdef.get("params") or {}).items()
            if (pdef or {}).get("type") not in ("integer", "number", "float", "boolean", "file")]


def _live_options(driver, pdef: dict) -> list:
    """What the parameter's picker offers right now, as the driver publishes it."""
    raw = driver.get_state(pdef["options_state"]) if pdef.get("options_state") else None
    try:
        options = json.loads(raw) if isinstance(raw, str) else []
    except ValueError:
        return []
    return [o.get("value") if isinstance(o, dict) else o for o in options]


def _fillers(driver, pdef: dict) -> list:
    """Plain values for a parameter that is not the one being tried."""
    if pdef.get("default") not in (None, ""):
        return [pdef["default"]]
    kind = pdef.get("type")
    if values := pdef.get("values"):
        return [values[0]["value"] if isinstance(values[0], dict) else values[0]]
    if options := _live_options(driver, pdef):
        return [options[0], options[-1], _FILLERS[0]]
    if kind == "child_id":
        return list(driver.list_children(pdef.get("child_type", "")))[:1] or [1]
    if kind in ("integer", "number", "float"):
        return [pdef.get("min", 1)]
    return [True] if kind == "boolean" else list(_FILLERS)


class _Driver:
    """A connected driver and the values that reach it: every command
    parameter and device setting that takes text."""

    def __init__(self, driver, wire: _Wire) -> None:
        self.driver, self.wire = driver, wire
        self.commands = driver.DRIVER_INFO.get("commands") or {}
        self.settings = driver.DRIVER_INFO.get("device_settings") or {}

    def _fillings(self, command: str, name: str):
        """Plain values for the command's other parameters, a set at a time."""
        pdefs = self.commands[command]["params"]
        others = {n: _fillers(self.driver, p or {}) for n, p in pdefs.items() if n != name}
        for turn in range(max(map(len, others.values()), default=1)):
            yield {n: choices[turn % len(choices)] for n, choices in others.items()}

    def _command_calls(self, value: str):
        from openavc.core.command_gates import coerce_child_id_params, validate_command_params

        for command, name in _text_params(self.commands):
            for others in self._fillings(command, name):
                try:
                    params = coerce_child_id_params(self.driver, command, others | {name: value})
                    params = validate_command_params(self.driver, command, params)
                except ValueError:
                    continue
                yield f"{command}.{name}", partial(self.driver.send_command, command, params)

    def _setting_calls(self, value: str):
        from openavc.drivers.param_validation import validate_device_setting_value

        for key, sdef in self.settings.items():
            try:
                checked = validate_device_setting_value(key, sdef, value)
            except ValueError:
                continue
            if isinstance(checked, str):
                yield f"setting {key}", partial(self.driver.set_device_setting, key, checked)

    def calls(self, value: str) -> list:
        """(what takes it, the call) for ``value``, as the platform hands it
        to the driver. Nothing for a value the platform refuses itself."""
        return [*self._command_calls(value), *self._setting_calls(value)]

    async def sends(self, call, seen) -> bool:
        """Make the call and say whether ``seen()`` came true. It is given up
        on as soon as it has: what a simulator answers is not the question."""
        if not self.driver.connected:
            await asyncio.wait_for(self.driver.connect(), _CONNECT_TIMEOUT)
        self.wire.sent.clear()
        sending = asyncio.ensure_future(call())
        try:
            async with asyncio.timeout(_COMMAND_CAP):
                while not seen() and await self.wire.writes_again(sending):
                    pass
        except TimeoutError:
            pass
        sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)
        return seen()

    async def broken_out(self, text: str) -> set[str]:
        """What let ``text`` start a line after a line break. A value whose
        plain text never reaches the wire (one the driver looks up, or
        refuses) is not in question."""
        reached = {what for what, call in self.calls(text)
                   if await self.sends(call, partial(self.wire.carries, text))}
        broken = [call for end in _BREAKS for call in self.calls(text + end + text) if call[0] in reached]
        return {what for what, call in broken
                if await self.sends(call, partial(self.wire.starts_a_line, text))}


async def _try_driver(driver_id: str, path: Path, monkeypatch) -> set[str]:
    from openavc.core.event_bus import EventBus
    from openavc.core.state_store import StateStore

    driver_cls = class_with(load_driver(str(path)), "DRIVER_INFO")
    sim_cls = class_with(load_driver(str(path.with_name(f"{driver_id}_sim.py"))), "SIMULATOR_INFO")
    sim = sim_cls(device_id="line")
    await sim.start(0)
    state, events = StateStore(), EventBus()
    state.set_event_bus(events)
    config = required_config(driver_cls) | {
        "host": "127.0.0.1", "port": sim.port, "poll_interval": 0, "verify_timeout": 2.0,
    } | CONFIG.get(driver_id, {})
    driver = driver_cls(device_id="line", config=config, state=state, events=events)
    driver.udp_redirect = ("127.0.0.1", sim.port)
    wire = _Wire(monkeypatch, sim.port)
    _shorten_pacing(monkeypatch)
    try:
        await asyncio.wait_for(driver.connect(), _CONNECT_TIMEOUT)
        children = driver.DRIVER_INFO.get("child_entity_types") or {}
        if children and not any(driver.list_children(kind) for kind in children):
            # A roster read by the first poll (a switch's ports) is what the
            # commands name their target from.
            await asyncio.wait_for(driver.poll(), _CONNECT_TIMEOUT)
        tried = _Driver(driver, wire)
        return set().union(*[await tried.broken_out(text) for text in _TEXTS])
    finally:
        await driver.disconnect()
        await sim.stop()


@pytest.mark.parametrize("driver_id", _cases())
def test_a_line_break_in_a_value_starts_no_command(driver_id, monkeypatch):
    broke = asyncio.run(_try_driver(driver_id, _cases()[driver_id], monkeypatch))
    if driver_id in A_BREAK_IS_ORDINARY:
        assert broke, f"{driver_id} sends no line break any more: take it off A_BREAK_IS_ORDINARY"
        return
    assert not broke, (
        f"{driver_id}: a line break in these values sent the rest as a second command: "
        f"{sorted(broke)}. Refuse it where the driver sends."
    )

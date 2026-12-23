"""A switch command that cuts a port refuses the port OpenAVC is reached through.

Turning PoE off or shutting a port down on a network switch can cut the very
connection the command was sent over, and nothing can undo it remotely: the
room is offline, and a server powered by that port is off, until somebody goes
there. A switch driver's cut commands carry a ``force`` parameter and refuse
such a port without it. A port with several devices behind it is an uplink; a
port with one device behind it is as bad when that device is the server.

Each driver runs against its own simulator over a real socket, with this
computer's network adapters replaced by ones the test names:

* the port the server's own adapter is learned on is refused, and nothing on
  the switch changes;
* ``force`` sends the cut anyway;
* another device's port is cut without asking.

A driver whose switch says where a session comes from is held to that too: a
server behind address translation (a Docker container) shows the switch its
host's address, which none of its own adapters has.

``SWITCHES`` names, per driver, a port of its simulator with one device on it.
A driver with a ``force`` parameter on a port command and no row here fails.
"""

from __future__ import annotations

import asyncio
import re
from collections import namedtuple
from copy import deepcopy
from pathlib import Path

import pytest

from _platform_probe import driver_info, load_driver, python_drivers
from _simulated_device import CONFIG, class_with, required_config

REPO_ROOT = Path(__file__).resolve().parent.parent

# path: the driver file. port: a child id with one device on it, mac: that
# device's address. cuts: each guarded command and its other parameters.
# held: what the simulated switch holds about its ports. first: a command sent
# before a cut that needs it. apart: guarded commands with a test of their own.
Switch = namedtuple("Switch", "path port mac cuts held first apart", defaults=({}, frozenset()))

SWITCHES = {
    "netgear_m4250_m4350": Switch(
        "utility/netgear_m4250_m4350.py", 10002, "B8:27:EB:11:22:33",
        {"poe_disable_port": {}, "port_disable": {}},
        lambda sim: sim._ports),
    "avproedge_mxnet_switch": Switch(
        "utility/avproedge_mxnet_switch.py", 10003, "18:8a:6a:00:00:11",
        {"poe_disable_port": {}, "port_disable": {}, "poe_cycle_port": {},
         "set_poe_max_power": {"watts": 1}},
        lambda sim: sim._ports),
    "luminex_gigacore_gen2": Switch(
        "utility/luminex_gigacore_gen2.py", 1, "02:00:5e:00:53:11",
        {"set_port_enabled": {"enabled": False}, "set_poe_enabled": {"value": False},
         "cycle_poe": {"off_seconds": 1}, "assign_port_group": {"group": 1},
         "set_poe_power_limit": {"value": 3}, "set_poe_power_limit_type": {"value": "user_defined"}},
        lambda sim: (sim._data["ports"], sim._data["poe"]),
        # A user limit under the port's draw counts only while the mode uses it.
        first={"set_poe_power_limit": ("set_poe_power_limit_type", {"value": "user_defined"}),
               "set_poe_power_limit_type": ("set_poe_power_limit", {"value": 3})},
        apart=frozenset({"set_rlinkx_enabled"})),
}

CASES = [(driver_id, command) for driver_id, switch in SWITCHES.items() for command in switch.cuts]


def _guarded_commands(info: dict) -> set[str]:
    """The commands that act on a port and carry a ``force`` parameter."""
    return {
        name for name, command in (info.get("commands") or {}).items()
        if "force" in (command.get("params") or {})
        and any(p.get("type") == "child_id" for p in command["params"].values())
    }


def test_every_driver_with_a_force_on_a_port_command_is_held_here():
    guarded = {}
    for path, module in python_drivers():
        if isinstance(module, Exception):
            continue  # its own check reports a driver that does not load
        info = driver_info(module) or {}
        if commands := _guarded_commands(info):
            guarded[info["id"]] = commands
    assert guarded == {name: set(switch.cuts) | switch.apart for name, switch in SWITCHES.items()}


def _adapters(*macs: str) -> dict:
    """What psutil reports for a computer with these adapters."""
    import psutil

    address = namedtuple("address", "family address")
    return {f"eth{n}": [address(psutil.AF_LINK, mac)] for n, mac in enumerate(macs)}


def _run(driver_id: str, monkeypatch, macs: tuple[str, ...], act) -> None:
    """``act(driver, sim)`` with the driver connected to its simulator, on a
    computer whose adapters have ``macs``."""
    switch = SWITCHES[driver_id]
    driver_cls = class_with(load_driver(switch.path), "DRIVER_INFO")
    sim_cls = class_with(load_driver(switch.path.replace(".py", "_sim.py")), "SIMULATOR_INFO")
    import psutil
    from openavc.core.event_bus import EventBus
    from openavc.core.state_store import StateStore

    adapters = _adapters(*macs)
    monkeypatch.setattr(psutil, "net_if_addrs", lambda: adapters)

    async def session():
        sim = sim_cls(device_id="switch")
        await sim.start(0)
        state, events = StateStore(), EventBus()
        state.set_event_bus(events)
        config = required_config(driver_cls) | {
            "host": "127.0.0.1", "port": sim.port, "poll_interval": 0, "poe_cycle_seconds": 1,
        } | CONFIG.get(driver_id, {})
        driver = driver_cls(device_id="switch", config=config, state=state, events=events)
        try:
            await driver.connect()
            await driver.refresh_children()
            await act(driver, sim)
        finally:
            await driver.disconnect()
            await sim.stop()

    asyncio.run(session())


async def _prepare(driver, driver_id: str, command: str) -> None:
    switch = SWITCHES[driver_id]
    if command in switch.first:
        first, params = switch.first[command]
        await driver.send_command(first, {"port": switch.port, **params})


async def _refusal(driver, command: str, params: dict) -> str:
    from openavc.drivers.base import CommandParamError, CommandRefusedError

    with pytest.raises((CommandRefusedError, CommandParamError)) as refused:
        await driver.send_command(command, params)
    return str(refused.value)


@pytest.mark.parametrize("driver_id,command", CASES)
def test_the_port_the_server_is_on_is_refused(driver_id, command, monkeypatch):
    switch = SWITCHES[driver_id]

    async def act(driver, sim):
        await _prepare(driver, driver_id, command)
        before = deepcopy(switch.held(sim))
        said = await _refusal(driver, command, {"port": switch.port, **switch.cuts[command]})
        assert "OpenAVC" in said, said
        assert switch.held(sim) == before, "the switch was changed by a command it refused"

    # Windows writes an adapter's address with dashes.
    _run(driver_id, monkeypatch, ("00:00:00:00:00:00", switch.mac.upper().replace(":", "-")), act)


@pytest.mark.parametrize("driver_id,command", CASES)
def test_force_and_another_devices_port_are_sent(driver_id, command, monkeypatch):
    switch = SWITCHES[driver_id]
    params = {"port": switch.port, **switch.cuts[command]}

    async def forced(driver, sim):
        await _prepare(driver, driver_id, command)
        await driver.send_command(command, {**params, "force": True})

    async def plain(driver, sim):
        await _prepare(driver, driver_id, command)
        await driver.send_command(command, params)

    _run(driver_id, monkeypatch, (switch.mac,), forced)
    _run(driver_id, monkeypatch, ("02:00:5e:00:53:ff",), plain)


# What the NETGEAR switch answers about a session, and a server its own
# adapters do not name: the address the switch sees is the Docker host's, or
# the session arrives through the network's router.
@pytest.mark.parametrize("arp_type", ["Dynamic", "Gateway"])
def test_the_switchs_own_record_of_the_session_is_read(arp_type, monkeypatch):
    switch = SWITCHES["netgear_m4250_m4350"]

    async def act(driver, sim):
        seen_as = "192.0.2.10" if arp_type == "Dynamic" else "198.51.100.7"
        sim.set_state("session_address", seen_as)
        sim._arp = [("192.0.2.10", switch.mac, arp_type)]
        said = await _refusal(driver, "poe_disable_port", {"port": switch.port})
        assert re.search(r"OpenAVC\b.*1/0/2\b", said), said

    _run("netgear_m4250_m4350", monkeypatch, ("02:42:ac:11:00:02",), act)


def test_rlinkx_stays_on_in_a_redundant_path(monkeypatch):
    """Turning off what keeps a ring from looping is refused where the switch
    says there is one, whichever device is on the port."""
    async def act(driver, sim):
        off = {"port": 1, "enabled": False}
        sim._data["rlinkx"]["ports"][0]["state"] = "redundant"
        assert "redundant path" in await _refusal(driver, "set_rlinkx_enabled", off)
        assert sim._data["ports"]["port"][0]["rlinkx"]["enabled"] is True
        await driver.send_command("set_rlinkx_enabled", {**off, "force": True})
        await driver.send_command("set_rlinkx_enabled", {"port": 1, "enabled": True})
        sim._data["rlinkx"]["ports"][0]["state"] = "non-redundant"
        await driver.send_command("set_rlinkx_enabled", off)

    _run("luminex_gigacore_gen2", monkeypatch, (), act)

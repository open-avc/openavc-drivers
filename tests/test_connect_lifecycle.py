"""Real-platform connect/disconnect lifecycle smoke for every Python driver that
ships a simulator.

This drives the REAL platform end to end: a real ``StateStore`` /
``EventBus``, the driver's own ``BaseDriver`` subclass, and the driver's own
simulator, connected over a real loopback socket. It checks that a driver's
``connect()`` actually runs the platform's connection hooks and emits the
canonical ``device.connected.<id>`` / ``device.disconnected.<id>`` lifecycle,
for every Python driver, the same way; the rest of a driver is proven on the
equipment.

For each driver it asserts the whole arc:
    connect  -> ``device.connected.<id>`` event + ``connected`` state True
    a drop -> ``device.disconnected.<id>`` event + ``connected`` state False
    connect again -> ``device.connected.<id>`` event, and every sub-unit the
        driver named the first time has its name back, though the platform
        cleared it meanwhile as it does after a simulation
    one command (the first parameter-free one, if any) runs without raising
    disconnect -> ``device.disconnected.<id>`` event + ``connected`` state False

Because it runs the real platform (``openavc.*``, simulator included), the whole
module skips when ``openavc`` is not importable: in this repo's isolated CI
(stdlib + pyyaml + pydantic) it skips cleanly; it runs in the workspace where
``openavc`` is installed alongside.

Adding a driver is automatic: ship a ``<driver>_sim.py`` next to ``<driver>.py``
and it is picked up. Drivers whose simulator needs specific config get a
``CONFIG`` entry; drivers not yet green get a ``_KNOWN_GAPS`` entry whose reason
prints in the skip output (never a silent drop).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from _simulated_device import CONFIG, class_with, load, required_config
from catalog_files import simulator_files

REPO_ROOT = Path(__file__).resolve().parent.parent




# --- Drivers whose smoke is not green yet — skipped LOUDLY with the reason. ---
#
# Empty, and worth keeping that way: every Python driver that ships a simulator
# is covered. Anything added here must carry a reason that prints in the skip
# output, so a gap is tracked rather than silently dropped.
_KNOWN_GAPS: dict[str, str] = {}


# Budget for a single connect(), so one that hangs fails here instead of
# holding up the run. The platform itself sets no limit: a device whose
# protocol mandates pacing between commands legitimately spends seconds in its
# handshake and initial sync — the Atlona MS-series requires 500 ms per
# command, so its identity read alone is ~9 s. A tighter budget here reports
# healthy drivers as broken rather than measuring anything the product cares
# about.
_CONNECT_TIMEOUT = 30

# Drivers whose pacing alone comes near that, with the budget each gets.
_PACED_CONNECT_TIMEOUT = {
    # Reads 2412 values 10 ms apart as it connects: 24.1 s of pacing, 25.7 s
    # measured on an idle machine and past 30 s on a busy one.
    "allenheath_dlive": 90,
}


def _discover() -> list[tuple[str, str]]:
    """Every ``<driver>_sim.py`` that has a sibling ``<driver>.py`` Python
    driver, as ``(driver_id, relative_driver_path)``.

    No port here. Each simulator is started on port 0 and asked what it bound.
    Only the TCP base used to read an ephemeral port back, so this file kept a
    hardcoded pool from 19000 upward instead; the datagram and HTTP bases read
    theirs back too now. That pool was the product's OWN simulated-device
    range, 19000-19499, so the sweep collided with any running OpenAVC
    instance that had simulation on: the two drivers that happened to sort
    first failed on every single run, on a developer machine, forever. Asking
    the OS removes the collision with the product, with a parallel test run,
    and with anything else on the box."""
    out: list[tuple[str, str]] = []
    for sim_path in simulator_files(REPO_ROOT):
        driver_id = sim_path.name[: -len("_sim.py")]
        driver_path = sim_path.with_name(driver_id + ".py")
        if not driver_path.exists():
            continue  # YAML-paired auto-sim: no Python driver to drive
        out.append((driver_id, str(driver_path.relative_to(REPO_ROOT))))
    return out


_CASES = _discover()


# --- Platform gate: skip the whole module unless openavc is importable ---

try:
    # One import covers both halves now: the driver sims import
    # ``openavc.simulator.tcp_simulator``, which ships inside the same package
    # the install exposes. This used to need the checkout root added to
    # ``sys.path`` by hand, because ``simulator`` was a second top-level package
    # that no install carried.
    import openavc  # noqa: F401  (the real platform)

    from openavc.core.event_bus import EventBus
    from openavc.core.state_store import StateStore
    from openavc.drivers.spec import CHILD_RESERVED_PROPS
except ModuleNotFoundError:
    # Name the number. A sweep covering zero drivers reads exactly like one
    # covering forty otherwise -- which is how a genuinely broken driver sat
    # green in this repo's isolated CI (stdlib + pyyaml + pydantic, no
    # platform) for as long as anyone cared to look.
    #
    # And when a run PROMISED the platform, saying the number is not enough:
    # the CI job that installs the platform to get this coverage would still
    # report green having run none of it, which is the same false green one
    # level up. Same carve-out, same env var, same helper as every other
    # check that needs the platform -- two files answering "is the platform
    # here" differently is how they would come to disagree.
    from _platform_probe import (  # noqa: E402
        REQUIRE_PLATFORM_ENV,
        platform_required,
    )

    if platform_required():
        raise AssertionError(
            f"{REQUIRE_PLATFORM_ENV}=1 promised the openavc platform, but it is "
            f"not importable, so ALL {len(_CASES)} driver(s) would have been "
            "skipped and no connect/disconnect coverage would have run."
        )
    pytest.skip(
        f"connect-lifecycle smoke SKIPPED ALL {len(_CASES)} driver(s): "
        "requires the openavc platform (run from the workspace with openavc "
        f"installed). NO connect/disconnect coverage ran. Set "
        f"{REQUIRE_PLATFORM_ENV}=1 to make its absence a failure.",
        allow_module_level=True,
    )


def _record_what_is_said_of_children(driver) -> dict[tuple, set[str]]:
    """Fills, as the driver registers its children, with the readings it
    gives each one at registration."""
    said: dict[tuple, set[str]] = {}
    register = driver.register_child

    def recording(child_type, local_id, initial_state=None, schema=None):
        register(child_type, local_id, initial_state=initial_state, schema=schema)
        given = {prop for prop, value in (initial_state or {}).items() if value is not None}
        said.setdefault((child_type, local_id), set()).update(given - set(CHILD_RESERVED_PROPS))

    driver.register_child = recording
    return said


async def _still_unsaid(driver, said: dict[tuple, set[str]]) -> list[str]:
    """What the driver said of its children the first time and has not said
    again. A driver may list its children in the background, so it has a few
    seconds to."""
    missing: list[str] = []
    for _ in range(100):
        missing = [
            f"{child_type}.{local_id}.{prop}"
            for (child_type, local_id), props in said.items()
            if driver.is_child_registered(child_type, local_id)
            for prop in sorted(props)
            if driver.get_child_state(child_type, local_id).get(prop) is None
        ]
        if not missing:
            break
        await asyncio.sleep(0.1)
    return missing


async def _drop(driver, driver_id: str, seen: list[str]) -> None:
    """The connection closes under the driver.

    This is what an unanswered liveness probe calls, and it runs the same
    cleanup a transport that saw the close runs, for a UDP driver too, whose
    transport never sees one. The cleanup ends with device.disconnected, the
    event that starts the reconnect, so a driver whose session close cuts it
    short leaves its device offline until someone presses Reconnect.
    """
    driver._force_disconnect()
    for _ in range(50):
        if "device.disconnected.smoke" in seen:
            return
        await asyncio.sleep(0.1)
    raise AssertionError(
        f"{driver_id}: a drop emitted no device.disconnected, so no reconnect would start"
    )


async def _send_one_command(driver) -> None:
    """The first command with no required parameter, through the real send
    path: it must not raise."""
    commands = driver.DRIVER_INFO.get("commands", {}) or {}
    for name, command in commands.items():
        params = (command.get("params") or {}).values()
        if not any((param or {}).get("required") for param in params):
            await asyncio.wait_for(driver.send_command(name), timeout=5)
            return


async def _run_smoke(driver_id: str, driver_rel: str) -> None:
    driver_mod = load(f"_lc_{driver_id}", REPO_ROOT / driver_rel)
    sim_mod = load(f"_lc_{driver_id}_sim", (REPO_ROOT / driver_rel).with_name(f"{driver_id}_sim.py"))
    driver_cls = class_with(driver_mod, "DRIVER_INFO")
    sim_cls = class_with(sim_mod, "SIMULATOR_INFO")
    assert driver_cls is not None, f"{driver_rel}: no BaseDriver subclass"
    assert sim_cls is not None, f"{driver_id}_sim.py: no BaseSimulator subclass"

    sim = sim_cls(device_id="smoke")
    # Port 0: the OS picks a free one and the simulator reports what it bound.
    await sim.start(0)
    bound = getattr(sim, "port", None)
    assert bound, (
        f"{driver_id}: the simulator reported port {bound!r} after start(0). "
        f"Every simulator base is supposed to read an ephemeral port back off "
        f"the socket it bound; a platform old enough to predate that needs the "
        f"fix before this sweep can run."
    )

    state = StateStore()
    events = EventBus()
    state.set_event_bus(events)
    seen: list[str] = []
    events.on("device.connected.*", lambda name, payload=None: seen.append(name))
    events.on("device.disconnected.*", lambda name, payload=None: seen.append(name))

    config = required_config(driver_cls)
    config.update({"host": "127.0.0.1", "port": bound, "poll_interval": 0, "verify_timeout": 2.0})
    config.update(CONFIG.get(driver_id, {}))
    driver = driver_cls(device_id="smoke", config=config, state=state, events=events)
    # What the platform does under simulation: a datagram the driver sends
    # beside its transport (a wake) goes to the simulator, not the network.
    driver.udp_redirect = ("127.0.0.1", bound)
    said_of_children = _record_what_is_said_of_children(driver)
    connect_timeout = _PACED_CONNECT_TIMEOUT.get(driver_id, _CONNECT_TIMEOUT)

    try:
        await asyncio.wait_for(driver.connect(), timeout=connect_timeout)
        await asyncio.sleep(0.25)  # let any on-connect sync / first push settle

        assert "device.connected.smoke" in seen, f"{driver_id}: no device.connected event"
        assert state.get("device.smoke.connected") is True, f"{driver_id}: connected state not True"

        await _drop(driver, driver_id, seen)
        assert state.get("device.smoke.connected") is False, f"{driver_id}: connected state not False after a drop"

        # What Stop Simulation does before the equipment connects: every
        # reading of every child goes, the names the driver gave them too.
        said = {child: set(props) for child, props in said_of_children.items()}
        driver.forget_child_readings()

        # Back up, as the reconnect would bring it. The drop comes before the
        # command because a first command can restart the device (a display's
        # power on, a player's reboot), which a reconnect straight after it
        # would find away.
        seen.clear()
        await asyncio.wait_for(driver.connect(), timeout=connect_timeout)
        assert "device.connected.smoke" in seen, f"{driver_id}: no device.connected event after a drop"
        missing = await _still_unsaid(driver, said)
        assert not missing, (
            f"{driver_id}: {len(missing)} reading(s) given when a child was first registered "
            f"are blank after a reconnect: {missing[:5]}. Call register_child for every child "
            f"on each connect; for one already registered it only fills what was cleared"
        )

        await _send_one_command(driver)
        await asyncio.wait_for(driver.disconnect(), timeout=5)
        await asyncio.sleep(0.1)
        assert "device.disconnected.smoke" in seen, f"{driver_id}: no device.disconnected event"
        assert state.get("device.smoke.connected") is False, f"{driver_id}: connected state not False"
    finally:
        try:
            await driver.disconnect()
        except Exception:
            pass
        try:
            await sim.stop()
        except Exception:
            pass


@pytest.mark.parametrize(
    "driver_id,driver_rel",
    _CASES,
    ids=[c[0] for c in _CASES],
)
def test_connect_lifecycle(driver_id, driver_rel):
    """Drive the real connect -> drop -> connect -> command -> disconnect arc
    against the driver's own simulator and assert the platform lifecycle
    events + connected state."""
    if driver_id in _KNOWN_GAPS:
        pytest.skip(_KNOWN_GAPS[driver_id])
    asyncio.run(_run_smoke(driver_id, driver_rel))

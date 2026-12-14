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
    connect again -> ``device.connected.<id>`` event
    one command (the first parameter-free one, if any) runs without raising
    disconnect -> ``device.disconnected.<id>`` event + ``connected`` state False

Because it runs the real platform (``openavc.*``, simulator included), the whole
module skips when ``openavc`` is not importable: in this repo's isolated CI
(stdlib + pyyaml + pydantic) it skips cleanly; it runs in the workspace where
``openavc`` is installed alongside.

Adding a driver is automatic: ship a ``<driver>_sim.py`` next to ``<driver>.py``
and it is picked up. Drivers whose simulator needs specific config get a
``_CONFIG`` entry; drivers not yet green get a ``_KNOWN_GAPS`` entry whose reason
prints in the skip output (never a silent drop).
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

from catalog_files import simulator_files

REPO_ROOT = Path(__file__).resolve().parent.parent




# --- Per-driver config the simulator expects (nothing here = generic path) ---
#
# host/port are always injected. These add what a driver needs to complete its
# handshake against its own simulator: credentials the sim checks, the identifier
# it answers under, or a switch to the plain-text scheme a sim serves. A driver
# whose device is HTTPS-only keeps its own scheme — its simulator terminates TLS
# with a self-signed cert instead (``"tls": True`` in SIMULATOR_INFO), so the
# driver only needs verification turned off, exactly as against real hardware.
_CONFIG: dict[str, dict] = {
    "haivision_makito_x4_decoder": {"username": "operator", "password": "smokepw", "verify_ssl": False},
    "haivision_makito_x4_encoder": {"username": "operator", "password": "smokepw", "verify_ssl": False},
    "spinetix_ibx440": {"verify_ssl": False},  # Simulator serves a self-signed certificate.
    "visionary_5_series_encoder": {"username": "admin", "password": "smokepw"},
    "visionary_5_series_decoder": {"username": "admin", "password": "smokepw"},
    "magewell_pro_convert_encoder": {"username": "Admin", "password": "smokepw"},
    "magewell_pro_convert_ndi_decoder": {"username": "Admin", "password": "smokepw"},
    "magewell_pro_convert_ip_decoder": {"username": "Admin", "password": "smokepw"},
    "magewell_ultra_encode": {"username": "Admin", "password": "smokepw"},
    "philips_hue": {"app_key": "smoke", "ssl": False},
    # The first param-free command is the Wake-on-LAN power_on, which refuses
    # to run with no MAC set (4.2.1), the way it does for an integrator.
    "lg_webos": {"ssl": False, "mac_address": "02:00:5e:00:53:01"},
    "tvone_coriomatrix": {"password": "adminpw"},
    "tvone_coriomaster": {"password": "adminpw"},
    "tvone_calico_pro": {"username": "admin", "password": "smokepw"},
    "crestron_nvx": {"password": "smokepw"},
    # Same sign-in as the NVX: a blank password is refused before it is sent;
    # the sim accepts any password but "invalid" when its config sets none.
    "crestron_airmedia3": {"password": "smokepw"},
    # VAPIX refuses a blank login before touching the camera; the sim accepts
    # any password while its auth check is off.
    "axis_vapix": {"username": "root", "password": "smokepw"},
    # Hikvision and Dahua lock an account after wrong tries, so a blank login
    # is refused before it is sent; their sims accept any password by default.
    "hikvision_isapi": {"username": "admin", "password": "smokepw"},
    "dahua_http": {"username": "admin", "password": "smokepw"},
    # QLab ignores the generic OSC reachability probe, which is why the
    # driver's own default_config turns it off; the login is its first answer.
    "qlab": {"verify_timeout": 0},
    # The WING's document has no /info, which the generic OSC probe sends, so
    # the driver turns it off and asks /? (the console's identity) instead.
    "behringer_wing": {"verify_timeout": 0},
    # The Pearl driver refuses a login with no account before touching the
    # device; the platform merges default_config (admin) in but this smoke
    # does not. The sim accepts any password while its auth check is off.
    "epiphan_pearl": {"username": "admin", "password": "smokepw"},
    # Same shape: the camera's Telnet shell wants both a username and a
    # password, and the driver refuses a login it knows cannot succeed before
    # opening the socket. There is no factory default to ship as one - the
    # camera makes you set a password at commissioning - so the smoke supplies
    # them. The sim accepts any credentials except the "invalid" sentinel.
    "vaddio_conferenceshot_av": {"username": "admin", "password": "smokepw"},
    # Reached over SSH on real hardware (its default_config says so), but the
    # SSH transport shells out to the OS client and no simulator here speaks the
    # protocol. The device serves the SAME CLI over telnet on 23, which is what
    # this sim emulates and what the driver's own "transports" list allows, so
    # the sweep drives the plain-text half. No password, as in a simulation
    # nobody typed one into: the CLI's login takes a blank one, since the sim
    # accepts anything but "invalid".
    "avproedge_mxnet_switch": {"transport": "tcp"},
    "dante_ddm": {
        "api_key": "smoke",
        "verify_ssl": False,
        "domain_name": "OpenAVC Domain",  # the domain the simulator publishes
    },
    # These two default to a transport their own simulator doesn't speak — the
    # NETGEAR switch to ssh, the TOA mixer to serial — while both simulators are
    # TCP servers. The platform's `transport` config override exists for exactly
    # this (see BaseDriver.connect), so the smoke uses it. That means it covers
    # each driver's lifecycle and protocol over the wire, NOT its ssh/serial
    # transport, which is what this harness is for.
    "netgear_m4250_m4350": {"transport": "tcp"},
    "toa_9000m2": {"transport": "tcp"},
    # Serial only, like the TOA mixer; tcp is also what a bridge's
    # pass-through and simulation connect it over.
    "promethean_activpanel_le": {"transport": "tcp"},
    # Same case as the NETGEAR switch: the NAVigator's SIS interface is SSH on
    # 22023 and the SSH transport shells out to the OS client, while the
    # simulator serves the identical SIS grammar on a plain socket. The driver's
    # own "transports" list allows tcp for exactly this.
    "extron_nav": {"transport": "tcp"},
    # The DMP simulator serves its SSH/serial SIS session over a local TCP socket.
    "extron_dmp_128_plus": {"transport": "tcp"},
    "extron_in1808": {"transport": "tcp", "network_session": "Transparent serial server"},
    "extron_smp_352": {"transport": "tcp", "network_session": "Transparent serial server"},
    # Same again: the Parlé VBC 2800's Network API is served over SSH as user
    # control, and its simulator stands in for the session after the login.
    "biamp_parle_vbc2800": {"transport": "tcp"},
    # The MPX simulator serves the interactive shell after SSH sign-in.
    "biamp_mpx250": {"transport": "tcp"},
    # The TCC M refuses to send a login it knows cannot succeed (no password
    # is auth_failed before any request); its sim accepts anything but
    # "invalid" and serves HTTPS with its own certificate.
    "sennheiser_tccm": {"password": "smokepw"},
    # Spectera requires the device password; the simulator presents a local self-signed certificate.
    "sennheiser_spectera": {"password": "smokepw", "verify_ssl": False},
    # The phone's REST API never takes a blank admin password, so the driver
    # refuses to send one; the sim accepts any password but "invalid".
    "poly_trio": {"password": "smokepw"},
    # Model has no default (any default is wrong for four models of five), and
    # a camera with none set refuses to connect as invalid_config.
    "crestron_1beyond_camera": {"model": "i12"},
    # The camera's Digest sign-in needs a user and a password, and the driver
    # refuses one with either blank before sending it; this smoke does not
    # merge default_config (admin). The sim accepts any password but "invalid".
    "marshall_ptz": {"username": "admin", "password": "smokepw"},
    "marshall_zoom_box": {"username": "admin", "password": "smokepw"},
    "epiphan_ec20": {"username": "admin", "password": "smokepw"},
    # The API needs a username and password; a blank one is refused before it
    # is sent. The sim accepts any but "invalid" when its config sets none.
    "bose_videobar": {"username": "admin", "password": "smokepw"},
    "crestron_automate_vx": {"username": "admin", "password": "smokepw"},
    # The user is always jvc; a blank password is refused before it is sent.
    # The sim accepts any password but "invalid" when its config sets none.
    "jvc_ptz": {"password": "smokepw"},
}


# --- Drivers whose smoke is not green yet — skipped LOUDLY with the reason. ---
#
# Empty, and worth keeping that way: every Python driver that ships a simulator
# is covered. Anything added here must carry a reason that prints in the skip
# output, so a gap is tracked rather than silently dropped.
_KNOWN_GAPS: dict[str, str] = {}


# Budget for a single connect(). Matched to what the platform itself allows a
# driver (DeviceManager waits 30 s), because a device whose protocol mandates
# pacing between commands legitimately spends seconds in its handshake and
# initial sync — the Atlona MS-series requires 500 ms per command, so its
# identity read alone is ~9 s. A tighter budget here reports healthy drivers as
# broken rather than measuring anything the product cares about.
_CONNECT_TIMEOUT = 30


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


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    # Register BEFORE executing, which is what import itself does. A module
    # that is absent from sys.modules while its own body runs cannot be looked
    # up by name, and `@dataclass` does exactly that: under
    # `from __future__ import annotations` every annotation is a string, so
    # dataclasses resolves each one through `sys.modules[cls.__module__]` to
    # decide whether it is an InitVar — and got None here, failing the driver
    # at import with an AttributeError from inside the stdlib.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _class_with(module, marker: str):
    """The class defined in ``module`` carrying ``marker`` (``DRIVER_INFO`` for a
    driver, ``SIMULATOR_INFO`` for a simulator).

    Detection is by attribute, not ``issubclass``: conftest rolls the platform
    modules out of ``sys.modules`` after this test module is collected, so the
    ``BaseDriver`` / ``BaseSimulator`` captured at import time is a stale class
    object by the time the driver module is re-imported here — ``issubclass``
    against it would spuriously return False. The runtime uses the instances we
    build, so class identity never matters; only picking the right class does.
    The ``__module__`` guard skips the imported base classes."""
    found = [
        v
        for v in vars(module).values()
        if isinstance(v, type)
        and getattr(v, marker, None)
        and v.__module__ == module.__name__
    ]
    return found[0] if found else None


def _required_config(driver_cls) -> dict:
    """Fill config fields that are required and have no default, so the driver
    passes its own config validation. Never touches fields with defaults (that
    would clobber the credentials/scheme the paired sim expects)."""
    cfg: dict = {}
    schema = driver_cls.DRIVER_INFO.get("config", {}) or {}
    for key, spec in schema.items():
        if not isinstance(spec, dict) or key in ("host", "port"):
            continue
        if not spec.get("required") or spec.get("default") is not None:
            continue
        t = spec.get("type")
        cfg[key] = 1 if t in ("int", "number") else (False if t == "bool" else "x")
    return cfg


async def _run_smoke(driver_id: str, driver_rel: str) -> None:
    driver_mod = _load(f"_lc_{driver_id}", REPO_ROOT / driver_rel)
    sim_mod = _load(f"_lc_{driver_id}_sim", (REPO_ROOT / driver_rel).with_name(f"{driver_id}_sim.py"))
    driver_cls = _class_with(driver_mod, "DRIVER_INFO")
    sim_cls = _class_with(sim_mod, "SIMULATOR_INFO")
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

    config = _required_config(driver_cls)
    config.update({"host": "127.0.0.1", "port": bound, "poll_interval": 0, "verify_timeout": 2.0})
    config.update(_CONFIG.get(driver_id, {}))
    driver = driver_cls(device_id="smoke", config=config, state=state, events=events)
    # What the platform does under simulation: a datagram the driver sends
    # beside its transport (a wake) goes to the simulator, not the network.
    driver.udp_redirect = ("127.0.0.1", bound)

    try:
        await asyncio.wait_for(driver.connect(), timeout=_CONNECT_TIMEOUT)
        await asyncio.sleep(0.25)  # let any on-connect sync / first push settle

        assert "device.connected.smoke" in seen, f"{driver_id}: no device.connected event"
        assert state.get("device.smoke.connected") is True, f"{driver_id}: connected state not True"

        # A drop: the connection closes under the driver. This is what an
        # unanswered liveness probe calls, and it runs the same cleanup a
        # transport that saw the close runs, for a UDP driver too, whose
        # transport never sees one. The cleanup ends with
        # device.disconnected, the event that starts the reconnect, so a
        # driver whose session close cuts it short leaves its device offline
        # until someone presses Reconnect.
        driver._force_disconnect()
        for _ in range(50):
            if "device.disconnected.smoke" in seen:
                break
            await asyncio.sleep(0.1)
        assert "device.disconnected.smoke" in seen, (
            f"{driver_id}: a drop emitted no device.disconnected, so no reconnect would start"
        )
        assert state.get("device.smoke.connected") is False, f"{driver_id}: connected state not False after a drop"

        # Back up, as the reconnect would bring it. The drop comes before the
        # command because a first command can restart the device (a display's
        # power on, a player's reboot), which a reconnect straight after it
        # would find away.
        seen.clear()
        await asyncio.wait_for(driver.connect(), timeout=_CONNECT_TIMEOUT)
        assert "device.connected.smoke" in seen, f"{driver_id}: no device.connected event after a drop"

        commands = driver_cls.DRIVER_INFO.get("commands", {}) or {}
        param_free = [
            cid
            for cid, cmd in commands.items()
            if not any((p or {}).get("required") for p in (cmd.get("params") or {}).values())
        ]
        if param_free:
            # One command through the real send path — must not raise.
            await asyncio.wait_for(driver.send_command(param_free[0]), timeout=5)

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

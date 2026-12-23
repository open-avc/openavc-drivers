"""A simulator that serves its device on TCP and UDP serves both, or says it
could not.

Such a simulator opens two servers on one number. When something else on the
computer holds that number on UDP, a start that carried on with TCP alone
would leave a simulated device that never answers, with nothing saying why.

For every simulator here that opens a datagram server beside a stream one:
    a number the caller named, held on UDP -> the start fails, nothing listening
    port 0, the first number held on UDP -> both servers, on another number

Runs the real platform simulator, so it skips where ``openavc`` is not
importable, as ``test_connect_lifecycle.py`` does.
"""

from __future__ import annotations

import asyncio
import errno
import socket
from pathlib import Path
from typing import Any

import pytest

from _platform_probe import REQUIRE_PLATFORM_ENV, platform_required
from _simulated_device import class_with, load
from catalog_files import simulator_files

REPO_ROOT = Path(__file__).resolve().parent.parent

try:
    from openavc.simulator.datagram_server import DatagramServerMixin
except ModuleNotFoundError:
    if platform_required():
        raise AssertionError(
            f"{REQUIRE_PLATFORM_ENV}=1 promised the openavc platform, but it is not importable."
        ) from None
    pytest.skip("requires the openavc platform", allow_module_level=True)

# Opens its UDP server only for a device whose MAC address is known.
_CONFIG = {"smart_board_gx_plus_v4": {"mac_address": "02:00:5e:00:53:01"}}


def _two_server_simulators() -> list[str]:
    """Every simulator file that starts a datagram server itself, beside the
    stream server its base starts."""
    return sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in simulator_files(REPO_ROOT)
        if "self.start_datagram_server" in path.read_text(encoding="utf-8")
    )


_CASES = _two_server_simulators()


def _simulator(rel: str) -> Any:
    path = REPO_ROOT / rel
    cls = class_with(load(f"_two_{path.stem}", path), "SIMULATOR_INFO")
    assert issubclass(cls, DatagramServerMixin)
    return cls(device_id="two", config=_CONFIG.get(path.stem.removesuffix("_sim"), {}))


def _held_on_udp() -> socket.socket:
    """A UDP socket holding a number that is free on TCP."""
    while True:
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.bind(("127.0.0.1", 0))
        if _tcp_is_free(udp.getsockname()[1]):
            return udp
        udp.close()


def _tcp_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) != 0


def test_the_sweep_finds_the_simulators() -> None:
    assert "lighting/etc_paradigm_sim.py" in _CASES


@pytest.mark.parametrize("rel", _CASES)
def test_a_named_port_held_on_udp_is_refused(rel: str) -> None:
    async def start() -> None:
        sim = _simulator(rel)
        with _held_on_udp() as held:
            port = held.getsockname()[1]
            try:
                with pytest.raises(OSError):
                    await sim.start(port)
                assert _tcp_is_free(port), "the TCP server was left listening on its own"
            finally:
                await sim.stop()

    asyncio.run(start())


@pytest.mark.parametrize("rel", _CASES)
def test_port_zero_moves_off_a_number_held_on_udp(rel: str) -> None:
    async def start() -> None:
        sim = _simulator(rel)
        serve_datagrams = sim.start_datagram_server
        refused: list[int] = []

        async def first_one_is_held(port: int) -> None:
            # The number TCP picked is held on UDP, once.
            if not refused:
                refused.append(port)
                raise OSError(errno.EADDRINUSE, "Address already in use")
            await serve_datagrams(port)

        sim.start_datagram_server = first_one_is_held
        try:
            await sim.start(0)
            assert refused and sim.port != 0
            assert not _tcp_is_free(sim.port), "no TCP server on the reported number"
            udp = sim._udp_transport
            assert udp is not None, "no UDP server"
            assert udp.get_extra_info("sockname")[1] == sim.port
        finally:
            await sim.stop()

    asyncio.run(start())

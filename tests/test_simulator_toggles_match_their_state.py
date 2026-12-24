"""A toggle on a simulated device's page writes what its state key holds.

A toggle writes true and false unless it declares ``on_value`` and
``off_value``. Over a key the simulator keeps as ``"on"`` and ``"off"``, or as
1 and 0, one that declares neither shows ON whatever the word is, and pressing
it leaves a boolean where the simulator reads a word or a number.

For every toggle here whose key starts with a value: that value is one of the
two the toggle writes, of the same type.

Runs the real platform simulator for the Python ones, so it skips where
``openavc`` is not importable, as ``test_connect_lifecycle.py`` does.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from _platform_probe import REPO_ROOT, REQUIRE_PLATFORM_ENV, platform_required
from _simulated_device import class_with, load
from catalog_files import driver_files, simulator_files

try:
    import openavc.simulator.base  # noqa: F401
except ModuleNotFoundError:
    if platform_required():
        raise AssertionError(
            f"{REQUIRE_PLATFORM_ENV}=1 promised the openavc platform, but it is not importable."
        ) from None
    pytest.skip("requires the openavc platform", allow_module_level=True)


def _toggles(controls: Any) -> Iterator[dict[str, Any]]:
    """Every toggle in a ``controls:`` list, the ones inside a group included."""
    for control in controls or []:
        if control.get("type") == "toggle":
            yield control
        yield from _toggles(control.get("controls"))


def _simulated(path: Path) -> dict[str, Any]:
    """The controls and starting state one simulator declares."""
    if path.suffix == ".py":
        return class_with(load(f"_toggles_{path.stem}", path), "SIMULATOR_INFO").SIMULATOR_INFO
    return yaml.safe_load(path.read_text(encoding="utf-8")).get("simulator") or {}


def _mismatched(simulated: dict[str, Any]) -> list[str]:
    state = simulated.get("initial_state") or {}
    found = []
    for toggle in _toggles(simulated.get("controls")):
        writes = (toggle.get("on_value", True), toggle.get("off_value", False))
        starts = state.get(toggle["key"])
        if starts is not None and not any(type(starts) is type(v) and starts == v for v in writes):
            found.append(f"{toggle['key']} starts at {starts!r}; its toggle writes {writes[0]!r} and {writes[1]!r}")
    return found


_CASES = {
    path.relative_to(REPO_ROOT).as_posix(): path
    for path in (*driver_files(REPO_ROOT), *simulator_files(REPO_ROOT))
    if path.suffix == ".avcdriver" or path.name.endswith("_sim.py")
}


@pytest.mark.parametrize("rel", sorted(_CASES))
def test_a_toggle_writes_the_values_its_key_holds(rel: str) -> None:
    assert _mismatched(_simulated(_CASES[rel])) == [], (
        "declare on_value and off_value on the toggle, as the simulator keeps them"
    )


@pytest.mark.parametrize("toggle, starts, wrong", [
    ({}, True, False),
    ({}, 1, True),
    ({}, "off", True),
    ({"on_value": 1, "off_value": 0}, 0, False),
    ({"on_value": 1, "off_value": 0}, False, True),
    ({}, None, False),
])
def test_the_reading_tells_a_word_and_a_number_from_a_boolean(toggle, starts, wrong) -> None:
    group = {"type": "group", "controls": [{"type": "toggle", "key": "mute", **toggle}]}
    assert bool(_mismatched({"controls": [group], "initial_state": {"mute": starts}})) is wrong

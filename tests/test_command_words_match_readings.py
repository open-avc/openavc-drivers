"""A command's choices come back as the same words in the reading it sets.

A trigger, a condition or a panel binding is written with the words a command
offers: Set Source to ``HDMI1``, then "when Source is HDMI1". A driver whose
reading reports something else for the same input (the projector's own code
``30``, or the input's number) makes every such rule silently false. This runs
each driver against its own simulator on the real platform, sends every choice
of every command parameter that has a fixed list (or a picker the driver fills
from the device), has the driver read its simulator back, and requires the
reading the command set to show the choice: its value or the label the picker
shows for it (the command takes either), equal under the platform's own rule
for a reading against a written value (``condition_eval.same_value``: letter
case apart, booleans and numbers as such).

What it proves is that a driver's command and its reading use the same words.
It proves nothing about the device: the simulator is written from the same
reading of the protocol as the driver, so what bytes a device sends for an
input is settled on the equipment or from the manufacturer's document.

Which reading a command sets: the one its ``sets`` names for the parameter;
otherwise a reading whose name is made of the command's and the parameter's
own words (Set Input Source's Source, Set Audio Mode's Audio Mode), chosen
before anything is sent. A parameter that picks which thing a command acts on
(an endpoint, a target) names no such reading and is not judged, nor is a
reading its choices move fewer than twice. Two choices that send the same bytes
are one input under two names, so either may read back as the other. A choice
that reads back in another reading it moved is shown (a switcher's input
channel, which reads back as the channel while Program Source names what is on
it). A choice
the simulator refuses, or one the reading already held, moves nothing and
says nothing.

Runs on the real platform, so the module skips without one (and fails when
``OPENAVC_REQUIRE_PLATFORM`` promised one), as the connect/disconnect run does.
It runs only when ``OPENAVC_CHECK_COMMAND_WORDS=1`` asks for it: every driver
against its simulator takes about half an hour on one core, so CI gives it a
job of its own on every core (``-n auto``).
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import os

import pytest
import yaml

from _platform_probe import REQUIRE_PLATFORM_ENV, platform_required
from _simulated_device import CONFIG, class_with, load, required_config
from catalog_files import driver_files

REPO_ROOT = Path(__file__).resolve().parent.parent

if os.environ.get("OPENAVC_CHECK_COMMAND_WORDS") != "1":
    pytest.skip(
        "Command words SKIPPED: every driver against its simulator takes about half "
        "an hour on one core. Set OPENAVC_CHECK_COMMAND_WORDS=1 to run it (add -n auto).",
        allow_module_level=True,
    )

try:
    from openavc.core.command_gates import validate_command_params
    from openavc.core.condition_eval import same_value
    from openavc.core.event_bus import EventBus
    from openavc.core.state_store import StateStore
    from openavc.drivers.configurable import create_configurable_driver_class
    from openavc.simulator.yaml_auto import YAMLAutoSimulator
except ModuleNotFoundError:
    if platform_required():
        raise AssertionError(
            f"{REQUIRE_PLATFORM_ENV}=1 promised the openavc platform, but it is "
            "not importable, so no command's words were checked."
        ) from None
    pytest.skip(
        "Command words SKIPPED: needs the openavc platform. Set "
        f"{REQUIRE_PLATFORM_ENV}=1 to make its absence a failure.",
        allow_module_level=True,
    )

# A device has answered when nothing has been sent, received or written to its
# readings for this long; no wait runs past the cap. Quiet readings alone are
# not enough: most of a poll's replies change nothing, so the readings go quiet
# before the reply that matters arrives, and a choice is judged on the one
# before it.
SETTLE_S = 0.3
# A device that never stops talking (meters, a heartbeat) has answered once its
# readings have held this long.
HELD_S = 1.0
SETTLE_CAP_S = 3.0
POWER_WAIT_S = 8.0
CONNECT_TIMEOUT_S = 30.0

# The device's own pacing, which this check does not measure: module constants
# zeroed so one choice is not held behind the cooldown of the one before.
PACING = {"sharp_nec_display": ("INPUT_COOLDOWN_S", "POWER_COOLDOWN_S")}

# Simulator settings a run needs: a Samsung display restarts on Power On.
SIM_CONFIG = {"samsung_mdc": {"power_on_restart_s": 0}}

# Commands not swept: each turns the device off or restarts it, which ends the
# run's other choices, and none sets a reading a rule compares with a word.
NOT_SWEPT = ("power", "standby", "reboot", "restart", "reset", "shutdown", "sleep", "wake", "factory")

# Readings that are bookkeeping, never what a choice sets.
IGNORED_SUFFIXES = ("_options", "last_error", "offline_reason", "offline_detail")

# Choices whose reading does not show them, and why: (driver id,
# "command.param") -> (the choices, the reason), printed when the run skips
# them, so none is dropped silently. Any other choice of the pair is judged.
KNOWN_GAPS: dict[tuple[str, str], tuple[frozenset[str], str]] = {
    ("vmix", "set_output_source.source"): (
        frozenset({"Input"}),
        "Input with no input named puts the output on Preview, as vMix does",
    ),
    ("roland_v160hd", "set_aux.source"): (
        frozenset({"PGMLINK"}),
        "PGMLINK makes the AUX follow program, and the switcher reports the source "
        "on program, never PGMLINK",
    ),
}

# Readings a parameter sets whose names are not made of the command's words:
# (driver id, "command.param") -> the reading. Add one when a driver names a
# reading its own way.
ALSO_SETS: dict[tuple[str, str], str] = {
    ("optoma_projector", "set_aspect.aspect"): "aspect_ratio",
    ("planar_ultrares", "route.input"): "source",
}

# A pair whose first few choices move none of its readings sets none of them.
TRIES_BEFORE_GIVING_UP = 3


@dataclass
class ChoiceResult:
    choice: str
    label: str
    moved: dict[str, Any]
    sent: bytes


@dataclass
class Pair:
    """A command parameter with choices, and the readings it may set."""

    command_name: str
    command: dict
    param: str
    named: set[str]

    @property
    def key(self) -> str:
        return f"{self.command_name}.{self.param}"


@dataclass
class Session:
    driver: Any
    sim: Any
    state: Any
    info: dict
    sent: list[bytes] = field(default_factory=list)
    last_traffic: float = 0.0
    came_on: bool = False

    def text_readings(self) -> dict[str, str]:
        prefix = f"device.{self.driver.device_id}."
        return {
            key[len(prefix):]: value
            for key, value in self.state.snapshot().items()
            if key.startswith(prefix)
            and isinstance(value, str)
            and not key.endswith(IGNORED_SUFFIXES)
        }


def _choices(param: dict, session: Session) -> list[tuple[str, str]]:
    """(value, label) for a parameter's fixed choices, or the picker the driver filled."""
    source = param.get("options_state")
    if source:
        raw = session.state.get(f"device.{session.driver.device_id}.{source}")
        try:
            listed = json.loads(raw) if isinstance(raw, str) else []
        except ValueError:
            return []
    else:
        listed = param.get("values") or param.get("options") or []
    return [
        (str(v.get("value")), str(v.get("label") or v.get("value"))) if isinstance(v, dict) else (str(v), str(v))
        for v in listed
    ]


def _cases() -> list[tuple[str, Path]]:
    """Every YAML driver, and every Python driver that ships a simulator."""
    cases = []
    for path in driver_files(REPO_ROOT):
        if path.suffix == ".avcdriver" or path.with_name(path.stem + "_sim.py").exists():
            cases.append((path.stem, path))
    return cases


def _classes(path: Path) -> tuple[Any, Any, dict]:
    """(driver class, simulator, DRIVER_INFO) for one catalog file."""
    if path.suffix == ".avcdriver":
        info = yaml.safe_load(path.read_text(encoding="utf-8"))
        sim = YAMLAutoSimulator(info["id"], config={}, driver_def=info)
        return create_configurable_driver_class(info), sim, info
    module = load(f"_words_{path.stem}", path)
    for constant in PACING.get(path.stem, ()):
        setattr(module, constant, 0.0)
    driver_cls = class_with(module, "DRIVER_INFO")
    sim_cls = class_with(load(f"_words_{path.stem}_sim", path.with_name(path.stem + "_sim.py")), "SIMULATOR_INFO")
    sim = sim_cls(device_id="sim", config=SIM_CONFIG.get(path.stem, {}))
    return driver_cls, sim, driver_cls.DRIVER_INFO


def _config(driver_cls: Any, info: dict, port: int) -> dict:
    config = dict(info.get("default_config") or {})
    config.update(required_config(driver_cls))
    config.update(CONFIG.get(info["id"], {}))
    if info.get("transport") == "serial":
        config["transport"] = "tcp"  # what simulation and a bridge connect it over
    config.update({"host": "127.0.0.1", "port": port, "poll_interval": 0, "inter_command_delay": 0})
    return config


def _words(*names: str) -> set[str]:
    return {word for name in names for word in re.split(r"[^a-z0-9]+", name.lower()) if word}


# Reading types that hold a word. A true/false or a number reading is compared
# as one (``same_value``), so no choice can read back in it as a code.
WORD_TYPES = ("string", "text", "enum", None)


def _readings(info: dict) -> set[str]:
    """Every reading a driver declares that holds a word, its sub-units' included."""
    declared = dict(info.get("state_variables") or {})
    for child in (info.get("child_entity_types") or {}).values():
        declared.update((child or {}).get("state_variables") or {})
    return {name for name, spec in declared.items() if not isinstance(spec, dict) or spec.get("type") in WORD_TYPES}


# The words of an on/off choice. A parameter offering only these is compared
# through the truth words, so no choice can read back as a code.
SWITCH_WORDS = {"on", "off", "true", "false", "yes", "no", "enable", "disable", "enabled", "disabled", "toggle"}


def _values(spec: Any) -> list[Any]:
    """The values a parameter's fixed list offers."""
    listed = (spec.get("values") or spec.get("options") or []) if isinstance(spec, dict) else []
    return [v.get("value") if isinstance(v, dict) else v for v in listed]


def _is_switch(spec: dict) -> bool:
    values = _values(spec)
    return bool(values) and all(str(v).lower() in SWITCH_WORDS or isinstance(v, bool) for v in values)


def _choice_params(command: dict) -> list[str]:
    """A command's parameters that offer choices, on and off apart."""
    params = (command or {}).get("params") or {}
    return [
        param for param, spec in params.items()
        if isinstance(spec, dict) and spec.get("type") != "child_id"
        and any(spec.get(key) for key in ("values", "options", "options_state")) and not _is_switch(spec)
    ]


def _sets_named(command: dict, param: str) -> set[str]:
    """The readings a command's ``sets`` writes from this parameter."""
    sets = command.get("sets") or {}
    return {reading for reading, value in sets.items() if isinstance(value, str) and "{" + param in value}


def _word_named(name: str, param: str, others: list[str], readings: set[str]) -> set[str]:
    """Each reading named only with the command's and the parameter's words.
    Where another of the command's parameters shares a word with a reading
    (Colour, beside a channel kind), that parameter is the one it belongs to."""
    own = _words(name, param)
    return {
        r for r in readings
        if _words(r) <= own and (_words(r) & _words(param) or not any(_words(r) & _words(o) for o in others))
    }


def _named_for(info: dict, name: str, param: str, readings: set[str]) -> set[str]:
    """The readings a parameter may set: its ``sets`` entry, else those named
    with its words, plus a pairing ``ALSO_SETS`` adds by hand."""
    command = info["commands"][name]
    others = [p for p in _choice_params(command) if p != param]
    named = _sets_named(command, param) or _word_named(name, param, others, readings)
    also = ALSO_SETS.get((info.get("id"), f"{name}.{param}"))
    return named | {also} if also else named


def _choice_slots(info: dict):
    """(command name, parameter) for every parameter with choices, power and
    restart commands apart."""
    for name, command in (info.get("commands") or {}).items():
        if not any(word in name for word in NOT_SWEPT):
            yield from ((name, param) for param in _choice_params(command))


def _pairs(info: dict) -> list[Pair]:
    """Each parameter with choices that names a reading it may set."""
    readings = _readings(info)
    found = ((name, param, _named_for(info, name, param, readings)) for name, param in _choice_slots(info))
    return [Pair(name, info["commands"][name], param, named) for name, param, named in found if named]


async def _open(driver_cls: Any, sim: Any, info: dict) -> Session:
    await sim.start(0)
    state = StateStore()
    events = EventBus()
    state.set_event_bus(events)
    driver = driver_cls("words", _config(driver_cls, info, sim.port), state, events)
    driver.udp_redirect = ("127.0.0.1", sim.port)
    session = Session(driver, sim, state, info)
    await asyncio.wait_for(driver.connect(), timeout=CONNECT_TIMEOUT_S)
    _spy_on_traffic(session)
    await _settle(session)
    return session


def _spy_on_traffic(session: Session) -> None:
    """Record what the driver sends, and when anything last went either way."""
    transport = getattr(session.driver, "transport", None)
    if transport is None:
        return
    loop = asyncio.get_running_loop()
    send = getattr(transport, "send", None)
    if send is not None:

        async def recorded(data, *args, **kwargs):
            session.sent.append(bytes(data) if isinstance(data, (bytes, bytearray)) else str(data).encode())
            session.last_traffic = loop.time()
            return await send(data, *args, **kwargs)

        transport.send = recorded
    deliver = getattr(transport, "_on_data", None)
    if deliver is not None:

        def received(data):
            session.last_traffic = loop.time()
            return deliver(data)

        transport._on_data = received


async def _settle(session: Session, poll: bool = True) -> None:
    """Have the driver read the device (unless told not to), then wait for its
    readings to stop moving."""
    if poll:
        await _poll(session)
    await _wait_quiet(session)


async def _poll(session: Session) -> None:
    try:
        await asyncio.wait_for(session.driver.poll(), timeout=SETTLE_CAP_S)
    except Exception:  # noqa: BLE001 - a poll that fails is the driver's to report, not this check's
        pass


async def _wait_quiet(session: Session) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SETTLE_CAP_S
    last = session.state.snapshot()
    changed = loop.time()
    while loop.time() < deadline and not _answered(loop.time(), changed, session.last_traffic):
        await asyncio.sleep(0.05)
        now = session.state.snapshot()
        if now != last:
            last, changed = now, loop.time()


def _answered(now: float, changed: float, traffic: float) -> bool:
    held = now - changed
    return held >= HELD_S or (held >= SETTLE_S and now - traffic >= SETTLE_S)


async def _power_on_driver(session: Session) -> None:
    """Turn the device on through the driver, and wait until it reads on.
    A simulator starts off, and a remote-key choice can turn it off."""
    command = _power_command(session.info.get("commands") or {})
    if command is None or _is_on(session):
        return
    name, params = command
    try:
        await asyncio.wait_for(session.driver.send_command(name, _fill(session, session.info["commands"][name], params)), 10)
    except Exception:  # noqa: BLE001 - a model that refuses stays off; its choices then move nothing
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + POWER_WAIT_S
    while loop.time() < deadline and not _is_on(session):
        await _settle(session)
    await _settle(session)  # a device coming on fills in its other readings
    session.came_on = _is_on(session)


def _power_command(commands: dict) -> tuple[str, dict] | None:
    """The command that turns the device on: ``power_on``, else a power
    command whose choice is on."""
    if "power_on" in commands:
        return "power_on", {}
    for name, command in commands.items():
        on = _on_choice(command) if "power" in name else None
        if on:
            return name, on
    return None


def _on_choice(command: dict) -> dict | None:
    """{parameter: its "on" value} for a power command that offers one."""
    for param, spec in ((command or {}).get("params") or {}).items():
        on = next((str(v) for v in _values(spec) if str(v).casefold() == "on"), None)
        if on:
            return {param: on}
    return None


def _is_on(session: Session) -> bool:
    prefix = f"device.{session.driver.device_id}."
    return any(
        key[len(prefix):].rsplit(".", 1)[-1] in ("power", "power_state") and same_value(value, "on")
        for key, value in session.state.snapshot().items()
        if key.startswith(prefix)
    )


def _fill(session: Session, command: dict, params: dict) -> dict:
    """The rest of a command's parameters: the first display or zone, the first choice, a default."""
    filled = dict(params)
    for name, spec in (command.get("params") or {}).items():
        if name not in filled and isinstance(spec, dict):
            value = _default(session, spec)
            if value is not None:
                filled[name] = value
    return filled


def _default(session: Session, spec: dict) -> Any:
    """A value for a parameter the sweep does not set; None to leave it out."""
    if spec.get("type") == "child_id":
        children = session.driver.list_children(spec.get("child_type"))
        return children[0] if children else 1
    if not spec.get("required"):
        return None
    choices = _choices(spec, session)
    return choices[0][0] if choices else spec.get("default", spec.get("min", 1))


class _PollFor:
    """A YAML driver's poll cut to the queries that refresh the named readings,
    for as long as one pair is swept: a full poll of a large mixer takes
    seconds, and it would run once for every choice. A Python driver, or a
    poll with no query for them, polls whole."""

    def __init__(self, session: Session, named: set[str]):
        definition = getattr(session.driver, "_definition", None)
        polling = definition.get("polling") if isinstance(definition, dict) else None
        self.polling = polling if isinstance(polling, dict) else {}
        self.whole = self.polling.get("queries")
        wanted = [entry for entry in self.whole or [] if _query_for(entry) & named]
        self.cut = wanted or self.whole

    def __enter__(self):
        if self.whole is not None:
            self.polling["queries"] = self.cut

    def __exit__(self, *exc):
        if self.whole is not None:
            self.polling["queries"] = self.whole


def _query_for(entry: Any) -> set[str]:
    named = entry.get("query_for") if isinstance(entry, dict) else None
    if isinstance(named, str):
        return {named}
    return {str(name) for name in named} if isinstance(named, list) else set()


async def _send(session: Session, pair: Pair, choice: tuple[str, str]) -> ChoiceResult | None:
    """Send one choice and read back what it moved; None when refused."""
    before = session.text_readings()
    session.sent.clear()
    try:
        # The platform's dispatch first (a label becomes its value), as every
        # command a person sends goes through it.
        params = validate_command_params(
            session.driver, pair.command_name, _fill(session, pair.command, {pair.param: choice[0]})
        )
        await asyncio.wait_for(session.driver.send_command(pair.command_name, params), 5)
    except Exception:  # noqa: BLE001 - a refused choice moves nothing, which is not judged
        return None
    sent = b"".join(session.sent)
    # The reply to the command itself, then a read-back if it moved none.
    await _settle(session, poll=False)
    if not _moved(before, session.text_readings()).keys() & _keys_of(pair.named, session):
        await _settle(session)
    return ChoiceResult(choice[0], choice[1], _moved(before, session.text_readings()), sent)


async def _sweep(session: Session, pair: Pair, choices: list[tuple[str, str]]) -> list[ChoiceResult]:
    results: list[ChoiceResult] = []
    with _PollFor(session, pair.named):
        for tried, choice in enumerate(choices):
            if tried == TRIES_BEFORE_GIVING_UP and not _any_moved(results, pair.named, session):
                break
            result = await _send(session, pair, choice)
            if result is not None:
                results.append(result)
    return results


def _any_moved(results: list[ChoiceResult], named: set[str], session: Session) -> bool:
    keys = _keys_of(named, session)
    return any(result.moved.keys() & keys for result in results)


def _shown_by_label(results: list[ChoiceResult], reading: str) -> list[ChoiceResult]:
    """The choices the reading showed by their label, not their value."""
    def by_label(result: ChoiceResult) -> bool:
        value = _reads_as(result, reading)
        return value is not None and same_value(value, result.label) and not same_value(value, result.choice)

    return [r for r in results if r.label != r.choice and by_label(r)]


def _reading_now(session: Session, reading: str) -> str | None:
    return next((v for k, v in session.text_readings().items() if k.rsplit(".", 1)[-1] == reading), None)


async def _labels_taken(session: Session, pair: Pair, reading: str, results: list[ChoiceResult]) -> list[tuple[str, str]]:
    """Where the reading showed choices by their labels, the command must take
    a label too: send one and require the reading to show exactly what the
    choice's value read back as (a device that took the label as some other
    name reads back differently)."""
    by_label = _shown_by_label(results, reading)
    if len(by_label) < 2:
        return []
    target = by_label[0]  # the sweep left the reading on a later choice
    with _PollFor(session, {reading}):
        await _send(session, Pair(pair.command_name, pair.command, pair.param, {reading}), (target.label, target.label))
    shown = _reading_now(session, reading)
    if shown == _reads_as(target, reading):  # exactly what the value read back as
        return []
    return [(target.label, f"{pair.key}: the label {target.label!r} is not taken (the reading shows {shown!r})")]


def _moved(before: dict[str, str], after: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in after.items() if before.get(key) != value}


def _keys_of(named: set[str], session: Session) -> set[str]:
    """The reading keys under those names, a sub-unit's included."""
    return {key for key in session.text_readings() if key.rsplit(".", 1)[-1] in named}


def _moved_readings(named: set[str], results: list[ChoiceResult]) -> list[str]:
    """Those of the named readings the choices moved to two or more values: a
    reading that shows the same value whatever the choice is not one they set."""
    values: dict[str, set[str]] = {reading: set() for reading in named}
    for result in results:
        for key, value in result.moved.items():
            reading = key.rsplit(".", 1)[-1]
            if reading in values:
                values[reading].add(str(value))
    return sorted(reading for reading, seen in values.items() if len(seen) >= 2)


def _reads_as(result: ChoiceResult, reading: str) -> str | None:
    for key, value in result.moved.items():
        if key.rsplit(".", 1)[-1] == reading:
            return value
    return None


def _aliases(results: list[ChoiceResult]) -> dict[bytes, set[str]]:
    """The words of the choices that sent the same bytes: one input, two names."""
    same_bytes: dict[bytes, set[str]] = {}
    for result in (r for r in results if r.sent):
        same_bytes.setdefault(result.sent, set()).update((result.choice, result.label))
    return same_bytes


def _shows(result: ChoiceResult, value: str, aliases: dict[bytes, set[str]]) -> bool:
    """Whether the reading, or another reading the choice moved, shows it."""
    names = aliases.get(result.sent, set()) | {result.choice, result.label}
    return any(same_value(seen, word) for seen in (value, *result.moved.values()) for word in names)


def _mismatches(pair: Pair, reading: str, results: list[ChoiceResult]) -> list[tuple[str, str]]:
    aliases = _aliases(results)
    read = ((result, _reads_as(result, reading)) for result in results)
    return [
        (result.choice, f"{pair.key}: {result.choice!r} reads back as {value!r} in {reading}")
        for result, value in read
        if value is not None and not _shows(result, value, aliases)
    ]


async def _words_of(driver_cls: Any, sim: Any, info: dict, pairs: list) -> list[tuple[str, str, str]]:
    """(command.param, mismatch) for every choice whose reading shows another word."""
    session = await _open(driver_cls, sim, info)
    try:
        await _power_on_driver(session)
        found = []
        for pair in pairs:
            choices = _choices(pair.command["params"][pair.param], session)
            results = await _sweep(session, pair, choices)
            judged = _moved_readings(pair.named, results)
            print(f"{info['id']}: {pair.key} -> {', '.join(judged) or 'not judged'} ({len(results)} choices)")
            for reading in judged:
                wrong = _mismatches(pair, reading, results) + await _labels_taken(session, pair, reading, results)
                found += [(pair.key, choice, text) for choice, text in wrong]
            if session.came_on and not _is_on(session):
                await _power_on_driver(session)  # a choice turned it off
        return found
    finally:
        await _close(session)


async def _close(session: Session) -> None:
    for stop in (session.driver.disconnect, session.sim.stop):
        try:
            await stop()
        except Exception:  # noqa: BLE001 - teardown of a run that already failed
            pass


_CASES = _cases()


@pytest.mark.parametrize("driver_id,path", _CASES, ids=[case[0] for case in _CASES])
def test_command_choices_read_back_as_the_same_words(driver_id, path):
    driver_cls, sim, info = _classes(path)
    pairs = _pairs(info)
    if not pairs:
        pytest.skip("no command with choices sets a reading named for it")
    found = asyncio.run(_words_of(driver_cls, sim, info, pairs))
    gaps = {KNOWN_GAPS[(driver_id, pair)][1] for pair, choice, _ in found if _excused(driver_id, pair, choice)}
    wrong = [text for pair, choice, text in found if not _excused(driver_id, pair, choice)]
    assert not wrong, f"{driver_id}: a choice reads back as another word:\n  " + "\n  ".join(wrong)
    if gaps:
        pytest.skip(f"known: {'; '.join(sorted(gaps))}")


def _excused(driver_id: str, pair: str, choice: str) -> bool:
    choices, _ = KNOWN_GAPS.get((driver_id, pair), (frozenset(), ""))
    return choice in choices

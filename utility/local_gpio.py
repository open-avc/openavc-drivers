"""Local GPIO: the digital inputs and outputs of the computer OpenAVC runs on.

One device is one GPIO chip. The integrator lists the lines in use in two
tables, Inputs and Outputs, and each row becomes a child of the device under
its own name, so a page, a trigger or a macro never holds a line number: the
same project moves to a computer with other line numbers by changing the table.

Python because the gpio transport is offered to Python drivers only, and
because the children come from the tables.

Feedback is pushed: the platform reports an input when it settles on a new
value, and an output's value is read back after each change. Nothing is polled.

What an output does when nobody has commanded it:

* When OpenAVC starts, or the device's settings are saved, it goes to its At
  Start value.
* When the same device connects again (Reconnect, or a pause ended), it goes
  back to the value it was last set to, so a relay holding something on is not
  dropped. A pulse that was cut short counts as finished.
* A value set in simulation is never carried to the real output, nor the other
  way: simulation redirects this same driver object, so the remembered values
  are cleared when it changes sides (``_forget_other_side``).

Inputs are claimed before outputs, so a settings mistake on an input is found
before any relay moves.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any

from openavc.core.connection_fault import ConnectionFaultError
from openavc.drivers.base import BaseDriver, CommandRefusedError
from openavc.utils.logger import get_logger

log = get_logger(__name__)

INPUT = "input"
OUTPUT = "output"

# How an input is wired, as the pull setting and level the chip is asked for.
WIRING = {
    "contact_ground": {"bias": "pull_up", "active_low": True},
    "contact_supply": {"bias": "pull_down", "active_low": False},
    "signal_high": {"bias": "default", "active_low": False},
    "signal_low": {"bias": "default", "active_low": True},
}

# The same numbers DRIVER_INFO declares: the catalog reads only literals there.
DEFAULT_DEBOUNCE_MS = 50
DEFAULT_PULSE_S = 0.5
MIN_PULSE_S = 0.05
MAX_PULSE_S = 3600

# How often the end of a pulse is looked for once its time is up.
PULSE_CHECK_S = 0.02


class SettingsError(ValueError):
    """A table row that cannot be used, in words for the device card."""


@dataclass(frozen=True)
class Line:
    """One row of a table."""

    key: str
    name: str
    number: int
    row: dict[str, Any]


def line_key(name: str) -> str:
    """The id a row's name gives its input or output: ``Door Contact`` is
    ``door_contact``."""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def read_line(row: Any, kind: str) -> Line:
    """One table row as a ``Line``, or a ``SettingsError`` naming the row."""
    row = row if isinstance(row, dict) else {}
    name = str(row.get("name") or "").strip()
    if not name:
        raise SettingsError(f"An {kind} has no name. Name every row in the {kind.title()}s table.")
    key = line_key(name)
    if not key:
        raise SettingsError(f'The {kind} name "{name}" needs at least one letter from A to Z or a digit.')
    return Line(key, name, _line_number(row.get("line"), kind, name), row)


def _line_number(value: Any, kind: str, name: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = -1
    if number < 0:
        raise SettingsError(f'The {kind} "{name}" needs a line number, 0 or higher.')
    return number


def read_table(rows: Any, kind: str) -> list[Line]:
    """Every row of one table, refusing two with the same name."""
    lines: dict[str, Line] = {}
    for row in rows if isinstance(rows, list) else []:
        line = read_line(row, kind)
        if line.key in lines:
            raise SettingsError(
                f'Two {kind}s are named "{lines[line.key].name}" and "{line.name}". '
                f"Give each {kind} its own name."
            )
        lines[line.key] = line
    return list(lines.values())


def refuse_shared_lines(lines: list[Line]) -> None:
    """A line can be claimed once, so two rows naming one is a mistake."""
    used: dict[int, Line] = {}
    for line in lines:
        other = used.setdefault(line.number, line)
        if other is not line:
            raise SettingsError(f'"{other.name}" and "{line.name}" both use line {line.number}.')


def number_or(value: Any, default: float) -> float:
    """``value`` as a number, or ``default`` when it is blank or not one."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


class LocalGPIODriver(BaseDriver):
    """The inputs and outputs of one GPIO chip on this computer."""

    DRIVER_INFO = {
        "id": "local_gpio",
        "name": "Local GPIO (Contact Inputs and Relays)",
        "manufacturer": "Generic",
        "category": "utility",
        "version": "1.0.0",
        "author": "OpenAVC",
        "transport": "gpio",
        "description": (
            "Contact closure inputs, relays and other digital outputs wired to the "
            "computer OpenAVC runs on, such as a Raspberry Pi or an industrial PC "
            "with built-in IO."
        ),
        "source_url": "https://docs.kernel.org/userspace-api/gpio/chardev.html",
        "simulated": True,
        "verified": False,
        "min_platform_version": "0.42.1",
        "tags": [
            "gpio", "gpi", "gpo", "relay", "contact-closure", "dry-contact",
            "digital-input", "digital-output", "trigger", "raspberry-pi",
        ],
        "help": {
            "overview": (
                "Each input is on or off, for triggers and pages to follow. Each "
                "output can be turned on, turned off or pulsed from macros, "
                "triggers and panel buttons."
            ),
            "setup": (
                "Works when OpenAVC runs on Linux. After adding the device, fill "
                "in the Inputs and Outputs tables on its page. On a Raspberry Pi, "
                "the line is the GPIO number, not the pin's position on the "
                "header: GPIO 17 is line 17. On other computers, see the "
                "manufacturer's manual, or run gpioinfo to list each chip and its "
                "lines. Raspberry Pi pins carry 3.3 V signals only. Connect a "
                "load through a relay board, and a powered signal through an "
                "isolated input."
            ),
        },
        "default_config": {"chip": "/dev/gpiochip0", "inputs": [], "outputs": []},
        "config_schema": {
            "chip": {
                "type": "string",
                "label": "GPIO Chip",
                "default": "/dev/gpiochip0",
                "help": "For lines on a second chip, add another device.",
            },
            "inputs": {
                "type": "table",
                "label": "Inputs",
                "row_label": "input",
                "default": [],
                "help": "One row for each contact or signal wired to this computer.",
                "columns": {
                    "name": {
                        "type": "string", "label": "Name", "required": True,
                        "help": (
                            "Pages, triggers and macros find the input by this name. "
                            "Changing it later breaks what already uses it."
                        ),
                    },
                    "line": {"type": "integer", "label": "Line", "required": True, "min": 0},
                    "wiring": {
                        "type": "enum",
                        "label": "Wiring",
                        "default": "contact_ground",
                        "values": [
                            {"value": "contact_ground", "label": "Contact to ground"},
                            {"value": "contact_supply", "label": "Contact to 3.3 V"},
                            {"value": "signal_high", "label": "Signal, on when high"},
                            {"value": "signal_low", "label": "Signal, on when low"},
                        ],
                        "help": (
                            "A contact uses the computer's own pull resistor and is on "
                            "when closed. Use Signal for a board that drives the line itself."
                        ),
                    },
                    "debounce_ms": {
                        "type": "integer", "label": "Debounce (ms)",
                        "default": 50, "min": 0, "max": 5000,
                        "help": "How long a change must hold before it counts.",
                    },
                },
            },
            "outputs": {
                "type": "table",
                "label": "Outputs",
                "row_label": "output",
                "default": [],
                "help": "One row for each relay or other output wired to this computer.",
                "columns": {
                    "name": {
                        "type": "string", "label": "Name", "required": True,
                        "help": (
                            "Pages, triggers and macros find the output by this name. "
                            "Changing it later breaks what already uses it."
                        ),
                    },
                    "line": {"type": "integer", "label": "Line", "required": True, "min": 0},
                    "on_level": {
                        "type": "enum",
                        "label": "On When",
                        "default": "high",
                        "values": [
                            {"value": "high", "label": "Line is high"},
                            {"value": "low", "label": "Line is low"},
                        ],
                        "help": (
                            "Many plug-in relay boards switch on when the line is low. "
                            "If the relay works backwards, change this."
                        ),
                    },
                    "start": {
                        "type": "enum",
                        "label": "At Start",
                        "default": "off",
                        "values": [{"value": "off", "label": "Off"}, {"value": "on", "label": "On"}],
                        "help": (
                            "What the output is set to when OpenAVC starts and when these "
                            "settings are saved."
                        ),
                    },
                    "pulse_seconds": {
                        "type": "number", "label": "Pulse (s)",
                        "default": 0.5, "min": 0.05, "max": 3600,
                        "help": "How long Pulse Output lasts when the command gives no length.",
                    },
                },
            },
        },
        "state_variables": {},
        "child_entity_types": {
            "input": {
                "label": "Input",
                "label_plural": "Inputs",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["active", "line"],
                "state_variables": {
                    "name": {"type": "string", "label": "Name", "control": False},
                    "line": {"type": "integer", "label": "Line", "control": False},
                    "active": {
                        "type": "boolean", "label": "On", "control": True,
                        "help": "On while the contact is closed or the signal is present.",
                    },
                },
            },
            "output": {
                "label": "Output",
                "label_plural": "Outputs",
                "id_format": {"type": "string"},
                "label_field": "name",
                "summary_fields": ["active", "line"],
                "state_variables": {
                    "name": {"type": "string", "label": "Name", "control": False},
                    "line": {"type": "integer", "label": "Line", "control": False},
                    "active": {"type": "boolean", "label": "On", "control": True},
                },
            },
        },
        "commands": {
            "turn_on": {
                "label": "Turn Output On",
                "help": "Turn the output on and leave it on.",
                "params": {
                    "output": {"type": "child_id", "child_type": "output", "label": "Output", "required": True},
                },
            },
            "turn_off": {
                "label": "Turn Output Off",
                "help": "Turn the output off and leave it off.",
                "params": {
                    "output": {"type": "child_id", "child_type": "output", "label": "Output", "required": True},
                },
            },
            "toggle": {
                "label": "Toggle Output",
                "help": "Turn the output off if it is on, or on if it is off.",
                "params": {
                    "output": {"type": "child_id", "child_type": "output", "label": "Output", "required": True},
                },
            },
            "pulse": {
                "label": "Pulse Output",
                "help": "Turn the output on, then off again after the given time.",
                "params": {
                    "output": {"type": "child_id", "child_type": "output", "label": "Output", "required": True},
                    "seconds": {
                        "type": "number", "label": "Length (s)",
                        "min": 0.05, "max": 3600,
                        "help": "Leave blank to use the output's own Pulse setting.",
                    },
                },
            },
        },
        "quick_actions": ["pulse", "turn_on", "turn_off"],
    }

    def __init__(self, device_id: str, config: dict[str, Any], state: Any, events: Any) -> None:
        super().__init__(device_id, config, state, events)
        self._inputs: dict[int, Line] = {}
        self._outputs: dict[str, Line] = {}
        self._settings_problem = ""
        # The value each output rests at, by key: what it was last set to, and
        # off for one that is pulsing. Empty until an output is commanded.
        self._resting: dict[str, bool] = {}
        self._resting_simulated = False
        self._pulses: dict[str, asyncio.Task[None]] = {}
        self._read_tables()

    # --- the tables -----------------------------------------------------

    def _read_tables(self) -> None:
        """The lines the settings name. A row that cannot be used is kept for
        the connect to refuse, so the device card says it."""
        try:
            inputs = read_table(self.config.get("inputs"), INPUT)
            outputs = read_table(self.config.get("outputs"), OUTPUT)
            refuse_shared_lines(inputs + outputs)
        except SettingsError as exc:
            self._settings_problem = str(exc)
            return
        self._inputs = {line.number: line for line in inputs}
        self._outputs = {line.key: line for line in outputs}

    def set_project_child_entities(self, child_entities: dict[str, Any] | None) -> None:
        """The platform hands over the project's labels as the device is added:
        list the inputs and outputs now, so pages can be built before the
        device has ever connected."""
        super().set_project_child_entities(child_entities)
        self._list_children()

    def _list_children(self) -> None:
        for kind, lines in ((INPUT, self._inputs.values()), (OUTPUT, self._outputs.values())):
            for line in lines:
                self.register_child(
                    kind, line.key, initial_state={"name": line.name, "line": line.number},
                )

    async def refresh_children(self) -> dict[str, int]:
        self._list_children()
        return {"inputs": len(self._inputs), "outputs": len(self._outputs)}

    # --- connecting -----------------------------------------------------

    async def _pre_connect(self) -> None:
        if self._settings_problem:
            raise ConnectionFaultError(self._settings_problem, code="invalid_config")
        self._list_children()
        self._forget_other_side()

    def _forget_other_side(self) -> None:
        """Drop the remembered values when the device moved between the real
        lines and simulation."""
        simulated = bool(self.config.get("host") and self.config.get("port"))
        if simulated != self._resting_simulated:
            self._resting.clear()
        self._resting_simulated = simulated

    async def _post_connect(self) -> None:
        for line in self._inputs.values():
            await self._claim_input(line)
        for line in self._outputs.values():
            await self._claim_output(line)

    async def _claim_input(self, line: Line) -> None:
        wiring = WIRING.get(line.row.get("wiring"), WIRING["contact_ground"])
        debounce = number_or(line.row.get("debounce_ms"), DEFAULT_DEBOUNCE_MS)
        active = await self.transport.watch_input(
            line.number, self._input_changed, debounce=max(0.0, debounce) / 1000, **wiring,
        )
        self.set_child_state(INPUT, line.key, "active", active)

    async def _claim_output(self, line: Line) -> None:
        value = self._resting.get(line.key, line.row.get("start") == "on")
        await self.transport.claim_output(
            line.number, initial=value, active_low=line.row.get("on_level") == "low",
        )
        self._show_output(line)

    async def _close_session(self) -> None:
        # The platform cancels the tasks and the transport sets a line that was
        # pulsing back; the page should not go on showing it on.
        for key in self._pulses:
            self.set_child_state(OUTPUT, key, "active", self._resting.get(key, False))
        self._pulses.clear()

    # --- values -----------------------------------------------------------

    def _input_changed(self, number: int, active: bool) -> None:
        self.set_child_state(INPUT, self._inputs[number].key, "active", active)

    def _show_output(self, line: Line) -> None:
        self.set_child_state(OUTPUT, line.key, "active", self.transport.read(line.number))

    # --- commands ---------------------------------------------------------

    async def send_command(self, command: str, params: dict[str, Any] | None = None) -> Any:
        params = params or {}
        run = {
            "turn_on": self._turn_on,
            "turn_off": self._turn_off,
            "toggle": self._toggle,
            "pulse": self._pulse,
        }.get(command)
        if run is None:
            raise ValueError(f"Unknown command: {command}")
        line = self._output(params.get("output"))
        if self.transport is None or not self.transport.connected:
            raise ConnectionError(f"[{self.device_id}] Not connected")
        return await run(line, params)

    def _output(self, key: Any) -> Line:
        line = self._outputs.get(str(key or ""))
        if line is None:
            raise CommandRefusedError(f'There is no output "{key or ""}". Choose one from the Outputs table.')
        return line

    async def _turn_on(self, line: Line, params: dict[str, Any]) -> None:
        await self._set(line, True)

    async def _turn_off(self, line: Line, params: dict[str, Any]) -> None:
        await self._set(line, False)

    async def _toggle(self, line: Line, params: dict[str, Any]) -> None:
        await self._set(line, not self.transport.read(line.number))

    async def _set(self, line: Line, value: bool) -> None:
        self._end_pulse(line)
        await self.transport.set(line.number, value)
        self._resting[line.key] = value
        self._show_output(line)

    async def _pulse(self, line: Line, params: dict[str, Any]) -> None:
        own = number_or(line.row.get("pulse_seconds"), DEFAULT_PULSE_S)
        seconds = min(MAX_PULSE_S, max(MIN_PULSE_S, number_or(params.get("seconds"), own)))
        self._end_pulse(line)
        await self.transport.pulse(line.number, seconds)
        self._resting[line.key] = False
        self._show_output(line)
        self._pulses[line.key] = self.spawn_task(self._show_pulse_end(line, seconds))

    def _end_pulse(self, line: Line) -> None:
        task = self._pulses.pop(line.key, None)
        if task is not None:
            task.cancel()

    async def _show_pulse_end(self, line: Line, seconds: float) -> None:
        """The transport turns the output off by itself; show it when it has."""
        await asyncio.sleep(seconds)
        while self.transport.read(line.number):
            await asyncio.sleep(PULSE_CHECK_S)
        self._pulses.pop(line.key, None)
        self._show_output(line)

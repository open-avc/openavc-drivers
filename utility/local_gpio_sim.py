"""Local GPIO simulator: a simulated chip whose lines carry the names given in
the device's Inputs and Outputs tables. Each input is a switch on the card, and
each output is a light."""

from __future__ import annotations

from typing import Any

from openavc.simulator.gpio_simulator import GPIOSimulator


def line_names(config: dict[str, Any]) -> dict[int, str]:
    """The name each table row gives its line, by line number."""
    names: dict[int, str] = {}
    for table in ("inputs", "outputs"):
        for row in config.get(table) or []:
            try:
                names[int(row["line"])] = str(row["name"])
            except (KeyError, TypeError, ValueError):
                continue  # The driver refuses the row and says why.
    return names


class LocalGPIOSimulator(GPIOSimulator):
    SIMULATOR_INFO = {
        "driver_id": "local_gpio",
        "name": "Local GPIO Simulator",
        "category": "utility",
        "transport": "gpio",
    }

    def __init__(self, device_id: str, config: dict | None = None):
        super().__init__(device_id, config)
        self.LINE_LABELS = line_names(self.config)

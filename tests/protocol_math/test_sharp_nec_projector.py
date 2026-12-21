"""Input naming for the Sharp NEC projector driver, per model.

Each expected byte below is read off NEC's "Projector Control Command Reference
Manual Appendixes" (No. BDT140014, Revision 21.0), section 4 "Supplementary
Information by Command": the Base model type table (078-1 / 305-1), the Input
terminal table (018 INPUT SW CHANGE) and the Selection signal type table (078-3
/ 305-3), quoted cell by cell for a few models, never taken from the driver's
own tables. Frames follow the principal manual (BDT140013 Revision 7.1): 305-1
and 305-3 replies carry 10h data bytes after the 20h BFh header.
"""

from __future__ import annotations

import asyncio

from _platform_probe import load_driver

DRV = load_driver("projectors/sharp_nec_projector.py")
DRV.MIN_CMD_DELAY = 0  # the projector's pacing between commands, not measured here


def _frame(header: int, cmd: int, data: bytes) -> bytes:
    body = bytes([header, cmd, 0x00, 0x00, len(data)]) + data
    return body + bytes([sum(body) & 0xFF])


def _base_model_reply(d01: int, d02: int, d12: int, d13: int) -> bytes:
    """305-1 reply: 00h, DATA01, DATA02, the name in DATA03-11, DATA12, DATA13, DATA14-15."""
    return _frame(0x20, 0xBF, bytes([0x00, d01, d02]) + b"\x00" * 9 + bytes([d12, d13, 0, 0]))


def _basic_info_reply(type_1: int, type_2: int) -> bytes:
    """305-3 reply, power on, showing the input the two signal-type bytes name."""
    return _frame(0x20, 0xBF, bytes([0x02, 0x04, 0x00, type_1, type_2, 0xFF, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]))


class _Wire:
    connected = True

    def __init__(self):
        self.sent: list[bytes] = []

    async def send(self, data: bytes) -> None:
        self.sent.append(data)


def _driver():
    from openavc.core.event_bus import EventBus
    from openavc.core.state_store import StateStore

    driver = DRV.SharpNECProjectorDriver("pj1", {"host": "10.0.0.70", "port": 7142}, StateStore(), EventBus())
    driver.transport = _Wire()
    return driver


def _input_after(*frames: bytes):
    driver = _driver()

    async def run():
        for frame in frames:
            await driver.on_data_received(frame)

    asyncio.run(run())
    return driver.get_state("input")


def _switch_code(model_reply: bytes | None, word: str) -> int | None:
    """The terminal code Set Input sends for ``word`` (None when it sends nothing)."""
    driver = _driver()

    async def run():
        if model_reply:
            await driver.on_data_received(model_reply)
        await driver.send_command("set_input", {"input": word})

    asyncio.run(run())
    switches = [f for f in driver.transport.sent if f[:2] == bytes([0x02, 0x03])]
    return switches[0][6] if switches else None


# Base model type rows: NP-PA622U FFh 21h 00h 11h; NP-PA621U FFh 21h 00h 10h;
# NP-M420X FFh 13h 0Ah 10h; NP-M403X FFh 22h 00h 12h; NP-PX651X FFh 27h 00h 10h.
PA622U = _base_model_reply(0xFF, 0x21, 0x00, 0x11)
PA621U = _base_model_reply(0xFF, 0x21, 0x00, 0x10)
M420X = _base_model_reply(0xFF, 0x13, 0x0A, 0x10)
M403X = _base_model_reply(0xFF, 0x22, 0x00, 0x12)
PX651X = _base_model_reply(0xFF, 0x27, 0x00, 0x10)


def test_02h_07h_names_each_family_its_own_input():
    """Selection signal type, column 02h/07h: HDBaseT on the NP-PA622U row,
    ETHERNET on NP-PA621U, NETWORK on NP-M420X, LAN on NP-M403X."""
    assert _input_after(PA622U, _basic_info_reply(0x02, 0x07)) == "hdbaset"
    assert _input_after(PA621U, _basic_info_reply(0x02, 0x07)) == "ethernet"
    assert _input_after(M420X, _basic_info_reply(0x02, 0x07)) == "network"
    assert _input_after(M403X, _basic_info_reply(0x02, 0x07)) == "lan"


def test_pairs_the_families_disagree_on():
    """Selection signal type: 01h/06h is HDMI on NP-M420X and Component on
    NP-PX651X; 01h/23h is HDMI on NP-PX651X; 02h/21h is HDBaseT on NP-PX651X;
    01h/22h is DisplayPort on NP-PA622U and Computer3 on NP-PX651X."""
    assert _input_after(M420X, _basic_info_reply(0x01, 0x06)) == "hdmi1"
    assert _input_after(PX651X, _basic_info_reply(0x01, 0x06)) == "component"
    assert _input_after(PX651X, _basic_info_reply(0x01, 0x23)) == "hdmi1"
    assert _input_after(PX651X, _basic_info_reply(0x02, 0x21)) == "hdbaset"
    assert _input_after(PA622U, _basic_info_reply(0x01, 0x22)) == "displayport"
    assert _input_after(PX651X, _basic_info_reply(0x01, 0x22)) == "computer3"


def test_set_input_sends_each_familys_own_code():
    """Input terminal: HDBaseT is 20h on NP-PA622U; HDMI is 1Ah on NP-M420X and
    A1h on NP-PA622U; USB DISPLAY is 22h on NP-M420X; COMPUTER3 is 9Ch on NP-PX651X."""
    assert _switch_code(PA622U, "hdbaset") == 0x20
    assert _switch_code(M420X, "hdmi1") == 0x1A
    assert _switch_code(PA622U, "hdmi1") == 0xA1
    assert _switch_code(M420X, "usb_display") == 0x22
    assert _switch_code(PX651X, "computer3") == 0x9C


def test_an_input_the_model_does_not_have_is_not_sent():
    """Input terminal: the NP-PA622U row has no NETWORK, LAN or ETHERNET terminal
    (its 20h is HDBaseT), and no SLOT."""
    assert _switch_code(PA622U, "lan") is None
    assert _switch_code(PA622U, "slot") is None


def test_a_model_the_tables_do_not_list_reads_as_before():
    """A base model type no table lists (here 05h 99h 00h 10h, which no row of the
    table holds) leaves the general tables in use: 02h/07h reads as viewer and
    Set Input HDBaseT sends BFh, as before per-model naming."""
    unlisted = _base_model_reply(0x05, 0x99, 0x00, 0x10)
    assert _input_after(unlisted, _basic_info_reply(0x02, 0x07)) == "viewer"
    assert _input_after(_basic_info_reply(0x01, 0x21)) == "hdmi1"
    assert _switch_code(unlisted, "hdbaset") == 0xBF
    assert _switch_code(None, "hdbaset") == 0xBF


def test_set_input_offers_the_models_own_inputs():
    """Input terminal, the NP-PA622U row: COMPUTER, BNC, BNC(CV), BNC(Y/C),
    HDMI, HDMI2, DisplayPort and HDBaseT, and nothing else."""
    import json

    driver = _driver()

    async def run():
        await driver.on_data_received(PA622U)

    asyncio.run(run())
    offered = {option["value"] for option in json.loads(driver.get_state("input_options"))}
    assert offered == {"computer", "bnc", "bnc_cv", "bnc_yc", "hdmi1", "hdmi2", "displayport", "hdbaset"}

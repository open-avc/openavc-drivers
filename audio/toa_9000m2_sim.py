"""
Simulator for the TOA 9000M2 Series matrix mixer (toa_9000m2 driver).

The 9000M2 is write-then-echo: it confirms almost every command by echoing the
received frame back verbatim. The exceptions this simulator reproduces:

  * Fader step (0x93) echoes the RESULTING absolute position, not the step, so
    the sim tracks each fader's position and returns the new one.  A step
    moves one position per step ("One position varies per step"), so a step
    down and one back up land where they started, held to off .. +10 dB.
    The input and output faders are state with a slider each, so a fader
    moved in the Simulator UI stands in for one moved at the unit itself,
    which the driver reads when it connects.
  * Channel name request (F0) returns a C0 name response.
  * ANC get-reference (F3) returns a C2 level response.
  * ANC adjust (AE) returns a C1 OK/NG response.

The protocol is binary with no delimiter, so this simulator buffers the raw TCP
byte stream and extracts complete <command><length><data...> frames itself.
"""

from __future__ import annotations

from openavc.simulator.tcp_simulator import TCPSimulator

NUM_INPUTS = 8
NUM_OUTPUTS = 8

CMD_FADER_POSITION = 0x91
CMD_PAGING_FADER_POSITION = 0x96
CMD_FADER_STEP = 0x93
CMD_NAME_REQUEST = 0xF0
CMD_ANC_REFERENCE = 0xF3
CMD_ANC_ADJUST = 0xAE

RESP_NAME = 0xC0
RESP_ANC_ADJUST = 0xC1
RESP_ANC_REFERENCE = 0xC2

ATTR_INPUT = 0x00
ATTR_OUTPUT = 0x01

FADER_0DB = 0x6A       # position for 0 dB
FADER_MAX_POS = 0x7E   # +10 dB
MUTE_DB = -80.0        # how the driver shows a fader at off (-inf)
ANC_REF_0DB = 0x32     # reference level byte for 0 dB


def _build_frame(command: int, *data: int) -> bytes:
    return bytes([command & 0xFF, len(data), *[d & 0x7F for d in data]])


def _parse_frame(buffer: bytes) -> tuple[bytes | None, bytes]:
    """Extract one <command><len N><N data> frame; resync on the high-bit rule."""
    start = 0
    while start < len(buffer) and not (buffer[start] & 0x80):
        start += 1
    if start:
        buffer = buffer[start:]
    if len(buffer) < 2:
        return None, buffer
    total = 2 + buffer[1]
    if len(buffer) < total:
        return None, buffer
    return buffer[:total], buffer[total:]


def _build_fader_db_table() -> dict[int, float]:
    table: dict[int, float] = {0x00: float("-inf"), 0x01: -70.0}
    for pos in range(0x02, 0x07):
        table[pos] = -60.0 - (0x06 - pos) * 2.0
    for pos in range(0x07, 0x1B):
        table[pos] = -59.0 + (pos - 0x07) * 1.0
    for pos in range(0x1B, 0x7F):
        table[pos] = -40.0 + (pos - 0x1A) * 0.5
    return table


_FADER_DB = _build_fader_db_table()
_FADER_FINITE = {p: db for p, db in _FADER_DB.items() if p != 0x00}


def _fader_steps(step_byte: int) -> int:
    """0x41-0x5F -> 1..31 positions up, 0x61-0x7F -> 1..31 positions down."""
    if 0x41 <= step_byte <= 0x5F:
        return step_byte - 0x40
    if 0x61 <= step_byte <= 0x7F:
        return -(step_byte - 0x60)
    return 0


def _fader_apply_step(current_pos: int, step_byte: int) -> int:
    """Return the resulting position after applying a step to current_pos."""
    return max(0x00, min(FADER_MAX_POS, current_pos + _fader_steps(step_byte)))


def _fader_db_to_pos(db: float) -> int:
    """dB -> nearest position; below the lowest finite step is off."""
    if db < _FADER_FINITE[0x01]:
        return 0x00
    return min(_FADER_FINITE, key=lambda p: abs(_FADER_FINITE[p] - db))


def _fader_pos_to_db(pos: int) -> float:
    return _FADER_FINITE.get(pos, MUTE_DB)


def _fader_key(attr: int, ch: int) -> str | None:
    """The state key of a fader, or None for one the unit lacks."""
    if attr not in (ATTR_INPUT, ATTR_OUTPUT) or not 0 <= ch < NUM_INPUTS:
        return None
    return f"{'input' if attr == ATTR_INPUT else 'output'}_{ch + 1}_fader_db"


def _fader_slider(prefix: str, n: int) -> dict:
    return {"type": "slider", "key": f"{prefix}_{n}_fader_db", "label": f"{prefix.title()} {n} Fader",
            "min": MUTE_DB, "max": 10.0, "step": 0.5, "unit": "dB"}


class TOA9000M2Simulator(TCPSimulator):
    """Simulates a TOA 9000M2 matrix mixer over TCP (serial drivers are
    simulated over a TCP loopback stand-in)."""

    SIMULATOR_INFO = {
        "driver_id": "toa_9000m2",
        "name": "TOA 9000M2 Matrix Mixer Simulator",
        "category": "audio",
        "transport": "tcp",
        "default_port": 0,
        # No delimiter: binary framing is handled in handle_command().
        "initial_state": {
            f"input_{i}_name": f"INPUT{i}" for i in range(1, NUM_INPUTS + 1)
        } | {
            f"output_{o}_name": f"OUTPUT{o}" for o in range(1, NUM_OUTPUTS + 1)
        } | {
            f"input_{i}_fader_db": 0.0 for i in range(1, NUM_INPUTS + 1)
        } | {
            f"output_{o}_fader_db": 0.0 for o in range(1, NUM_OUTPUTS + 1)
        } | {"power": True},
        "controls": [
            {"type": "indicator", "key": "power", "label": "Power"},
        ] + [
            {"type": "indicator", "key": f"input_{i}_name", "label": f"Input {i} Name"}
            for i in range(1, NUM_INPUTS + 1)
        ] + [_fader_slider("input", i) for i in range(1, NUM_INPUTS + 1)]
          + [_fader_slider("output", o) for o in range(1, NUM_OUTPUTS + 1)],
        "delays": {"command_response": 0.005},
    }

    def __init__(self, device_id: str, config: dict | None = None) -> None:
        super().__init__(device_id, config)
        self._rx = bytearray()
        self._paging_fader = {ch: FADER_0DB for ch in range(NUM_OUTPUTS)}
        self._anc_ref = {ch: ANC_REF_0DB for ch in range(NUM_INPUTS)}

    def handle_command(self, data: bytes) -> bytes | None:
        """Buffer the raw byte stream, answer every complete frame."""
        self._rx.extend(data)
        out = bytearray()
        while True:
            frame, remaining = _parse_frame(bytes(self._rx))
            self._rx = bytearray(remaining)
            if frame is None:
                break
            resp = self._handle_frame(frame)
            if resp:
                out.extend(resp)
        return bytes(out) if out else None

    def _handle_frame(self, frame: bytes) -> bytes | None:
        command = frame[0]
        length = frame[1]
        body = frame[2:2 + length]

        if command == CMD_FADER_POSITION and len(body) == 3:
            attr, ch, val = body
            self._set_fader_pos(attr, ch, val)
            return frame  # echo

        if command == CMD_PAGING_FADER_POSITION and len(body) == 3:
            _attr, ch, val = body
            if ch in self._paging_fader:
                self._paging_fader[ch] = val
            return frame

        if command == CMD_FADER_STEP and len(body) == 3:
            return self._step_fader(*body)

        if command == CMD_NAME_REQUEST and len(body) >= 3:
            # F0 40 <attr> <ch> -> C0 09 <attr> <ch> <7 ASCII bytes, NUL-padded>
            attr, ch = body[1], body[2]
            prefix = "input" if attr == ATTR_INPUT else "output"
            name = str(self.state.get(f"{prefix}_{ch + 1}_name") or "")
            encoded = name.encode("ascii", errors="replace")[:7]
            encoded = encoded + b"\x00" * (7 - len(encoded))
            return _build_frame(RESP_NAME, attr, ch, *encoded)

        if command == CMD_ANC_REFERENCE and len(body) == 1:
            ch = body[0]
            level = self._anc_ref.get(ch, ANC_REF_0DB)
            return _build_frame(RESP_ANC_REFERENCE, level)

        if command == CMD_ANC_ADJUST and len(body) == 2:
            # Acknowledge with OK (0x00).
            return _build_frame(RESP_ANC_ADJUST, 0x00)

        # Everything else: the device confirms by echoing the frame back.
        return frame

    def fader_pos(self, attr: int, ch: int) -> int | None:
        """A fader's position, from its state value (dB)."""
        key = _fader_key(attr, ch)
        if key is None:
            return None
        db = self.state.get(key)
        return _fader_db_to_pos(float(db)) if isinstance(db, (int, float)) else FADER_0DB

    def _set_fader_pos(self, attr: int, ch: int, pos: int) -> None:
        key = _fader_key(attr, ch)
        if key is not None:
            self.set_state(key, _fader_pos_to_db(pos))

    def _step_fader(self, attr: int, ch: int, step: int) -> bytes:
        """Move a fader by the step and report the position it lands on;
        a channel the unit lacks comes back with its number inverted."""
        current = self.fader_pos(attr, ch)
        if current is None:
            return _build_frame(CMD_FADER_STEP, attr, (~ch) & 0x7F, step)
        new_pos = _fader_apply_step(current, step)
        self._set_fader_pos(attr, ch, new_pos)
        return _build_frame(CMD_FADER_STEP, attr, ch, new_pos)

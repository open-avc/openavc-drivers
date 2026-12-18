"""The ChaCha20-Poly1305 AEAD apple_tv seals every Companion Link and AirPlay
record with, checked against RFC 8439 (ChaCha20 and Poly1305 for IETF
Protocols): the worked examples of sections 2.5.2 and 2.8.2 and the Poly1305
test vectors of Appendix A.3. The driver builds the AEAD from the ChaCha20
cipher every OpenAVC build bundles, so the arithmetic of the authenticator is
its own.

The binary property lists it exchanges with the TV are its own too (the
Windows installer's Python has no property list module), checked here against
the standard library's: every request is written byte for byte as that module
writes it, and everything that module writes reads back the same.
"""

from __future__ import annotations

import datetime
import plistlib
import random
import struct

import pytest

from _platform_probe import load_driver

DRV = load_driver("streaming/apple_tv.py")
InvalidTag = DRV.InvalidTag


def test_poly1305_matches_the_section_2_5_2_example():
    """RFC 8439 2.5.2, Poly1305 Example and Test Vector."""
    key = bytes.fromhex(
        "85d6be7857556d337f4452fe42d506a80103808afb0db2fd4abff6af4149f51b"
    )
    assert DRV.poly1305(key, b"Cryptographic Forum Research Group") == bytes.fromhex(
        "a8061dc1305136c6c22b8baf0c0127a9"
    )


@pytest.mark.parametrize(
    ("r", "s", "data", "tag"),
    [
        pytest.param(
            "02000000000000000000000000000000", "00000000000000000000000000000000",
            "ffffffffffffffffffffffffffffffff",
            "03000000000000000000000000000000", id="A.3 #5 partially reduced",
        ),
        pytest.param(
            "02000000000000000000000000000000", "ffffffffffffffffffffffffffffffff",
            "02000000000000000000000000000000",
            "03000000000000000000000000000000", id="A.3 #6 s overflows 2^128",
        ),
        pytest.param(
            "01000000000000000000000000000000", "00000000000000000000000000000000",
            "ffffffffffffffffffffffffffffffff"
            "f0ffffffffffffffffffffffffffffff"
            "11000000000000000000000000000000",
            "05000000000000000000000000000000", id="A.3 #7 carry into an all-ones limb",
        ),
        pytest.param(
            "01000000000000000000000000000000", "00000000000000000000000000000000",
            "ffffffffffffffffffffffffffffffff"
            "fbfefefefefefefefefefefefefefefe"
            "01010101010101010101010101010101",
            "00000000000000000000000000000000", id="A.3 #8 result exactly 2^130-5",
        ),
        pytest.param(
            "02000000000000000000000000000000", "00000000000000000000000000000000",
            "fdffffffffffffffffffffffffffffff",
            "faffffffffffffffffffffffffffffff", id="A.3 #9 result exactly 2^130-6",
        ),
        pytest.param(
            "01000000000000000400000000000000", "00000000000000000000000000000000",
            "e33594d7505e43b90000000000000000"
            "3394d7505e4379cd0100000000000000"
            "00000000000000000000000000000000"
            "01000000000000000000000000000000",
            "14000000000000005500000000000000", id="A.3 #10 131-bit intermediate",
        ),
        pytest.param(
            "01000000000000000400000000000000", "00000000000000000000000000000000",
            "e33594d7505e43b90000000000000000"
            "3394d7505e4379cd0100000000000000"
            "00000000000000000000000000000000",
            "13000000000000000000000000000000", id="A.3 #11 131-bit final",
        ),
    ],
)
def test_poly1305_matches_the_appendix_edge_vectors(r, s, data, tag):
    """RFC 8439 Appendix A.3, Poly1305 Message Authentication Code, test vectors #5 to #11."""
    key = bytes.fromhex(r + s)
    assert DRV.poly1305(key, bytes.fromhex(data)) == bytes.fromhex(tag)


AEAD_KEY = bytes(range(0x80, 0xA0))
AEAD_NONCE = bytes.fromhex("07000000" "4041424344454647")
AEAD_AAD = bytes.fromhex("50515253c0c1c2c3c4c5c6c7")
AEAD_PLAINTEXT = (
    b"Ladies and Gentlemen of the class of '99: If I could offer you only one "
    b"tip for the future, sunscreen would be it."
)
AEAD_SEALED = bytes.fromhex(
    "d31a8d34648e60db7b86afbc53ef7ec2a4aded51296e08fea9e2b5a736ee62d6"
    "3dbea45e8ca9671282fafb69da92728b1a71de0a9e060b2905d6a5b67ecd3b36"
    "92ddbd7f2d778b8c9803aee328091b58fab324e4fad675945585808b4831d7bc"
    "3ff4def08e4b7a9de576d26586cec64b6116"
    "1ae10b594f09e26a7e902ecbd0600691"
)


def test_aead_seals_the_section_2_8_2_example():
    """RFC 8439 2.8.2, Example and Test Vector for AEAD_CHACHA20_POLY1305: ciphertext then tag."""
    assert DRV.ChaChaPoly(AEAD_KEY).encrypt(AEAD_NONCE, AEAD_PLAINTEXT, AEAD_AAD) == AEAD_SEALED


def test_aead_opens_the_section_2_8_2_example_and_refuses_a_changed_record():
    """RFC 8439 2.8.2 read back: the same record opens; one changed byte, or other associated data, does not."""
    aead = DRV.ChaChaPoly(AEAD_KEY)
    assert aead.decrypt(AEAD_NONCE, AEAD_SEALED, AEAD_AAD) == AEAD_PLAINTEXT
    changed = bytearray(AEAD_SEALED)
    changed[5] ^= 1
    with pytest.raises(InvalidTag):
        aead.decrypt(AEAD_NONCE, bytes(changed), AEAD_AAD)
    with pytest.raises(InvalidTag):
        aead.decrypt(AEAD_NONCE, AEAD_SEALED, AEAD_AAD[:-1])


def _standard(value):
    """The same value with the standard library's reference type in place of the driver's."""
    if isinstance(value, DRV.PlistUID):
        return plistlib.UID(value.data)
    if isinstance(value, dict):
        return {key: _standard(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_standard(item) for item in value]
    return value


def _keyed_archive(text):
    """What the driver sends to type ``text``, before it is written: read back from its own bytes."""
    return DRV.plist_loads(DRV.text_archive(bytes(range(16)), text))


PLIST_VALUES = [
    pytest.param(
        {
            "deviceID": "AA:BB:CC:DD:EE:FF", "sessionUUID": "3F2504E0-4F89-11D3-9A0C-0305E82C3301",
            "timingProtocol": "NTP", "timingPort": 50123, "isMultiSelectAirPlay": True,
            "sourceVersion": "690.7.1", "osName": "OpenAVC", "osVersion": "1.0",
        },
        id="a session request",
    ),
    pytest.param(
        {"streams": [{"type": 130, "controlType": 2, "seed": 2147483647, "wantsDedicatedSocket": True,
                      "channelID": "A6B27562-B43A-4F2D-B75F-82391E250194"}]},
        id="a stream request",
    ),
    pytest.param({"params": {"data": bytes(range(256)) * 300}}, id="76,800 bytes of data"),
    pytest.param({"params": {"data": b""}}, id="no data"),
    pytest.param([b"x" * size for size in (1, 14, 15, 16, 255, 256, 65535, 65536)], id="data at each length form"),
    pytest.param(["", "a" * 14, "a" * 15, "a" * 300, "caf\u00e9", "\u65e5\u672c\u8a9e", "\U0001f3ac clip"], id="text"),
    pytest.param([0, 1, 255, 256, 65535, 65536, 2**32 - 1, 2**32, 2**63 - 1, 2**63, 2**64 - 1, -1, -(2**63)], id="whole numbers"),
    pytest.param([0.0, 1.5, -273.15, 1e300, True, False, None], id="reals, truth values and nothing"),
    pytest.param({"same": "twice", "again": "twice", "one": 1, "true": True, "real": 1.0}, id="equal values of different kinds"),
    pytest.param(list(range(300)), id="more than 255 objects"),
    pytest.param([{"n": index, "s": str(index)} for index in range(40000)], id="more than 65,535 objects"),
    pytest.param({"a": [], "b": {}, "c": [[], [{}]]}, id="empty and nested"),
]


@pytest.mark.parametrize("value", PLIST_VALUES)
def test_a_property_list_is_written_byte_for_byte_as_the_standard_library_writes_it(value):
    written = DRV.plist_bytes(value)
    assert written == plistlib.dumps(value, fmt=plistlib.FMT_BINARY)
    assert DRV.plist_loads(written) == value


@pytest.mark.parametrize("text", ["hello", "", "caf\u00e9", None])
def test_a_keyed_archive_is_written_byte_for_byte_as_the_standard_library_writes_it(text):
    """The typing request: objects that refer to each other by number."""
    archive = _keyed_archive(text)
    assert any(isinstance(item, dict) and isinstance(item.get("$class"), DRV.PlistUID) for item in archive["$objects"])
    written = DRV.plist_bytes(archive)
    assert written == plistlib.dumps(_standard(archive), fmt=plistlib.FMT_BINARY)
    assert _standard(DRV.plist_loads(written)) == plistlib.loads(written)


RANDOM_LEAVES = (
    lambda rng: rng.randrange(-(2**63), 2**64),
    lambda rng: rng.randrange(0, 70000),
    lambda rng: rng.randrange(0, 20),
    lambda rng: "".join(rng.choice("abcXYZ 09_-") for _ in range(rng.randrange(0, 40))),
    lambda rng: "".join(chr(rng.choice([0xE9, 0x4E2D, 0x1F600, 0x41])) for _ in range(rng.randrange(1, 20))),
    lambda rng: rng.randbytes(rng.choice([0, 1, 14, 15, 16, 300])),
    lambda rng: rng.uniform(-1e6, 1e6),
    lambda rng: float(rng.randrange(0, 20)),
    lambda rng: rng.choice([True, False]),
)


def _random_value(rng, depth=0):
    """A value, a list or a table, nested at most four deep."""
    shape = rng.randrange(0, 10 if depth < 4 else 6)
    if shape < 6:
        return rng.choice(RANDOM_LEAVES)(rng)
    size = rng.randrange(0, 6)
    if shape < 8:
        return [_random_value(rng, depth + 1) for _ in range(size)]
    return {f"k{rng.randrange(0, 50)}": _random_value(rng, depth + 1) for _ in range(size)}


def test_random_property_lists_match_the_standard_library_both_ways():
    rng = random.Random(20261218)
    for _ in range(400):
        value = {"top": _random_value(rng)}
        theirs = plistlib.dumps(value, fmt=plistlib.FMT_BINARY)
        assert DRV.plist_bytes(value) == theirs
        assert DRV.plist_loads(theirs) == plistlib.loads(theirs)


def test_what_only_a_device_writes_reads_as_the_standard_library_reads_it():
    """A date, a short real and unsorted keys: forms the driver never writes."""
    when = datetime.datetime(2026, 12, 18, 12, 30, 15)
    unsorted = plistlib.dumps({"z": when, "a": [when, 2.5]}, fmt=plistlib.FMT_BINARY, sort_keys=False)
    assert DRV.plist_loads(unsorted) == {"z": when, "a": [when, 2.5]}
    short_real = b"bplist00" + b"\x22" + struct.pack(">f", 0.25) + b"\x08" + struct.pack(">6xBBQQQ", 1, 1, 1, 0, 13)
    assert DRV.plist_loads(short_real) == plistlib.loads(short_real) == 0.25


def test_a_list_that_holds_itself_reads_once():
    body = b"bplist00" + b"\xa1\x00" + b"\x08" + struct.pack(">6xBBQQQ", 1, 1, 1, 0, 10)
    value = DRV.plist_loads(body)
    assert value[0] is value


GOOD = plistlib.dumps({"params": {"data": b"abc", "n": [1, 2.5, "x"]}}, fmt=plistlib.FMT_BINARY)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"", id="nothing"),
        pytest.param(b"bplist00", id="the heading alone"),
        pytest.param(plistlib.dumps({"a": 1}), id="the text form"),
        pytest.param(GOOD[:-1], id="one byte short"),
        pytest.param(GOOD[: len(GOOD) // 2], id="cut in half"),
        pytest.param(b"xplist00" + GOOD[8:], id="another heading"),
        pytest.param(GOOD[:-8] + struct.pack(">Q", 10**9), id="a table past the end"),
        pytest.param(GOOD[:-24] + struct.pack(">Q", 10**12) + GOOD[-16:], id="more objects than bytes"),
        pytest.param(b"bplist00" + b"\xd1\x00\x00" + b"\x08" + struct.pack(">6xBBQQQ", 1, 1, 1, 0, 11), id="a table as its own key"),
        pytest.param(b"bplist00" + b"\x70" + b"\x08" + struct.pack(">6xBBQQQ", 1, 1, 1, 0, 9), id="an unknown kind"),
    ],
)
def test_a_damaged_property_list_is_refused(body):
    with pytest.raises(DRV.PlistError):
        DRV.plist_loads(body)


def test_any_changed_byte_is_read_or_refused_and_nothing_else():
    """What a device sends is never trusted: one byte changed anywhere reads as some value or is refused."""
    for index in range(len(GOOD)):
        for flip in (0x01, 0x80, 0xFF):
            body = bytearray(GOOD)
            body[index] ^= flip
            try:
                DRV.plist_loads(bytes(body))
            except DRV.PlistError:
                pass

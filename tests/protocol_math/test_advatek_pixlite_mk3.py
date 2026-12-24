"""The sign-in value and the file upload frame of advatek_pixlite_mk3, checked
against the worked examples in Advatek's PixLite Management API, sections on
password authentication and file upload.
"""

from __future__ import annotations

from _platform_probe import load_driver

DRV = load_driver("lighting/advatek_pixlite_mk3.py")


def test_password_hash_matches_the_documents_example():
    """PixLite Management API, the SHA-256 of no password, written with the
    URL-safe alphabet the connection address takes. The document's other
    example, for "advatek", prints one letter in the wrong case (Yg5Z for
    YG5Z), so it is not one to hold the driver to."""
    assert DRV.password_hash("") == "47DEQpj8HBSa-_TImW-5JCeuQeRkm5NMpJWZG3hSuFU="


def test_upload_frame_lays_out_as_documented():
    """PixLite Management API, the fileUpldBlock request: the name in 16 bytes
    padded with zeros, the id and the offset as big-endian 32-bit numbers,
    then the block."""
    frame = DRV.upload_block(1, 0, b"\xaa\xbb")
    assert frame == bytes.fromhex("6669 6c65 5570 6c64 426c 6f63 6b00 0000 0000 0001 0000 0000 aabb")
    assert DRV.upload_block(2, 4096, b"")[16:] == bytes.fromhex("0000 0002 0000 1000")

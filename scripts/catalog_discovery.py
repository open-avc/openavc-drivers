"""What only the catalog asks of one driver's ``discovery:`` block, and the stamp it is written with.

Whether a block is valid is the platform's to say, and the catalog says it in
the platform's words: its discovery reader (``read_discovery_block``) is
vendored with the driver contract (``scripts/_vendor/discovery_block.py``) and
judges every block through the contract check (``catalog_contract``): a YAML
definition's walk reads it, and so does a Python driver's verdict. A new
discovery key lands there, and reaches the catalog with the next vendoring.

On top of that sit the catalog's own rules, here:

* ``validate_discovery_block`` requires a declared ``python:`` companion to
  ship beside the driver (where one may be is the platform's rule, the
  vendored ``driver_file_kind.companion_name``), and the ``requires:`` stamp in the driver file
  wherever the block needs a newer release than the driver's
  ``min_platform_version`` (the vendored
  ``discovery_release.discovery_stamp_errors``: the file is the copy an
  install keeps), prints the reader's warnings, and returns the block's
  normalised form, which ``discovery_claims`` reads to check the drivers
  against each other.
* ``with_discovery_requires`` is the ``requires:`` stamp a catalog entry is
  written with, so an older platform that scans with the catalog skips a
  block it would misread or refuse, whatever floor the driver declares. The
  release it names is the platform's (the vendored
  ``discovery_release.discovery_requires``, read off the contract's
  ``discovery_since``).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from _vendor.discovery_block import read_discovery_block
from _vendor.discovery_hint import DiscoveryHint
from _vendor.discovery_release import discovery_requires, discovery_stamp_errors
from _vendor.driver_file_kind import companion_elsewhere, companion_name
from _vendor.version_rule import read_version


# --- One driver's block --------------------------------------------------------


def validate_discovery_block(
    file: str, raw: dict[str, Any], *, yaml_dir: Path | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Return (the catalog's own errors, normalized_discovery) for one driver.

    The block's own problems are the contract check's to report; this adds
    what only publishing needs: a declared ``python:`` companion has to exist
    beside the driver (checked when ``yaml_dir``, the driver's directory, is
    given), or the engine would register two companion signal rules that never
    get any evidence to match; and a block that needs a newer release than the
    driver's floor carries its ``requires:`` in the file, which a YAML driver
    declares a floor that reads (``file`` names the format: a ``.avcdriver``
    is YAML, anything else a Python driver). The reader's warnings are printed
    here.

    The normalised form is what the cross-driver checks read: each
    fingerprint's well-formed entries, whether a tcp_probe, udp_probe and
    python companion are declared (a malformed one still claims its signal,
    and is refused by the contract check), and the hostname patterns. A
    template, or a block that is not a mapping, has none.
    """
    read = read_discovery_block(raw)
    for warning in read.warnings:
        sys.stderr.write(f"warning: {file}: {warning}\n")
    if read.hint is None:
        return [], {}
    errors = _companion_errors(file, raw, yaml_dir) + _stamp_errors(file, raw)
    return errors, _normalized(read.hint, raw.get("discovery") or {})


def _stamp_errors(file: str, raw: dict[str, Any]) -> list[str]:
    tier = "yaml" if file.endswith(".avcdriver") else "python"
    return [f"{file}: {sentence}" for sentence in discovery_stamp_errors(raw, tier)]


def _companion_errors(file: str, raw: dict[str, Any], yaml_dir: Path | None) -> list[str]:
    discovery = raw.get("discovery")
    file_path = declared_companion(discovery.get("python")) if isinstance(discovery, dict) else None
    if not file_path or yaml_dir is None:
        return []
    if companion_name(file_path) is None:
        return [f"{file}: {companion_elsewhere(file_path)}"]
    companion_path = (yaml_dir / file_path).resolve()
    if companion_path.is_file():
        return []
    return [
        f"{file}: discovery.python.file={file_path!r} but no "
        f"such file exists at {companion_path}; drivers must "
        "ship the sibling _discovery.py companion alongside "
        "the .avcdriver"
    ]


def declared_companion(raw: Any) -> str | None:
    """The companion file a ``python:`` declaration names, or None if it names none.

    A non-empty string is the path; a mapping names it under ``file``. The
    catalog build fetches the same file when it lists what an install of a
    YAML driver downloads (``build_index._installed_file_set``).
    """
    candidate = raw.get("file") if isinstance(raw, dict) else raw
    return candidate if isinstance(candidate, str) and candidate else None


def _normalized(hint: DiscoveryHint, discovery: dict[str, Any]) -> dict[str, Any]:
    """The claims ``discovery_claims`` checks across drivers: each entry as
    the platform's reader made of it, each probe and companion as declared."""
    return {
        "mdns": [
            {"service": fp.service, "txt": dict(fp.txt), "instance_pattern": fp.instance_pattern}
            for fp in hint.mdns
        ],
        "ssdp": [{"device_type": fp.device_type, "fields": dict(fp.fields)} for fp in hint.ssdp],
        "amx_ddp": [{"make": fp.make, "model_pattern": fp.model_pattern} for fp in hint.amx_ddp],
        "has_tcp_probe": "tcp_probe" in discovery,
        "has_udp_probe": "udp_probe" in discovery,
        "has_python": "python" in discovery,
        "hostname": list(hint.hostname),
    }


# --- The `requires` stamp ----------------------------------------------------------
#
# Which release first reads each part of a discovery block is the platform's to
# say: its contract records it (``discovery_since`` in spec.py), and the
# vendored ``discovery_release`` turns that into the ``requires:`` a block is
# written with (``discovery_requires``). A release from 0.23.0 skips a block whose
# ``requires:`` names a newer one; an older release refuses the key itself and
# skips the driver's hints, rather than misreading a key whose meaning grew
# (an SSDP entry's description filters, which a release before 0.23.0 reads
# past) or refusing a key it does not know. The index's copy is stamped here
# for every block, since a release below a driver's floor still scans with
# it; the driver file carries its own where the block needs more than the
# floor (``validate_discovery_block``). A new discovery key reaches the stamp
# with the next vendoring.


def with_discovery_requires(discovery: dict[str, Any]) -> dict[str, Any]:
    """Return the catalog-emission form of a discovery block.

    Stamps/raises ``requires`` to the release the block needs (keeping a
    hand-authored ``requires`` when it is already newer). Blocks every
    release that reads ``requires`` reads in full emit unchanged, so every
    platform keeps reading them.
    """
    declared = discovery.get("requires")
    needed = declared
    gate = discovery_requires(discovery)
    if gate is not None and _newer(gate, needed):
        needed = gate
    if needed is None or needed == declared:
        return discovery
    return {"requires": needed, **{
        k: v for k, v in discovery.items() if k != "requires"
    }}


def _newer(version: str, than: Any) -> bool:
    """Whether a gate's ``version`` is newer than the ``requires`` so far
    (none yet counts as older; so does one that is not a version), read by
    the platform's version rule, as its ``requires:`` gate reads it: a
    release candidate is older than its release."""
    if than is None:
        return True
    so_far = read_version(than)
    return so_far is None or read_version(version) > so_far

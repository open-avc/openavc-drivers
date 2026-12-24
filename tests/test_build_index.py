"""Tests for scripts/build_index.py.

Each test stages a synthetic driver tree under a tmp_path and runs the
build script's `main()` against it. Validation failures are asserted by
catching the non-zero return code and inspecting captured stderr.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent

# Make the scripts/ dir importable so tests can call `main()` directly
SCRIPT_DIR = HERE.parent / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

import build_index  # noqa: E402
from _vendor.avcdriver_semantic import validate_driver_definition  # noqa: E402

JSON_SCHEMA_PATH = HERE.parent / "avcdriver.schema.json"


# --- Fixtures and helpers ---------------------------------------------------


MANUFACTURERS_DEFAULT = [
    "Acme",
    "AcmeAudio",
    "Generic",
    "Other",
]


def _write_manufacturers(root: Path, mfrs: list[str] | None = None) -> None:
    (root / "manufacturers.json").write_text(
        json.dumps(mfrs if mfrs is not None else MANUFACTURERS_DEFAULT),
        encoding="utf-8",
    )


def _write_yaml_driver(
    root: Path,
    *,
    category: str = "audio",
    filename: str = "test_driver.avcdriver",
    overrides: dict | None = None,
    extra_yaml: str = "",
) -> Path:
    """Stage a minimally-valid YAML driver. Pass `overrides` to mutate fields."""
    data = {
        "id": "test_driver",
        "name": "Test Driver",
        "manufacturer": "Acme",
        "category": "audio",
        "version": "1.0.0",
        "author": "Tester",
        "transport": "tcp",
        "description": "Fixture driver for tests.",
        "source_url": "https://example.com/test-protocol",
        # Discovery is optional. The parser warns when no fingerprints
        # or hints are declared; tests that exercise discovery
        # validation supply their own override.
    }
    if overrides:
        data.update(overrides)
    cat_dir = root / category
    cat_dir.mkdir(parents=True, exist_ok=True)
    fp = cat_dir / filename
    lines = [f"{k}: {json.dumps(v)}" for k, v in data.items()]
    fp.write_text("\n".join(lines) + "\n" + extra_yaml, encoding="utf-8")
    return fp


def _write_python_driver(
    root: Path,
    *,
    category: str = "projectors",
    filename: str = "test_driver.py",
    info_overrides: dict | None = None,
    raw_class_body: str | None = None,
) -> Path:
    """Stage a minimally-valid Python driver."""
    info = {
        "id": "test_py_driver",
        "name": "Test Python Driver",
        "manufacturer": "Acme",
        "category": "projector",
        "version": "1.0.0",
        "author": "Tester",
        "transport": "tcp",
        "description": "Python fixture.",
        "source_url": "https://example.com/test-protocol",
    }
    if info_overrides:
        info.update(info_overrides)
    cat_dir = root / category
    cat_dir.mkdir(parents=True, exist_ok=True)
    fp = cat_dir / filename
    if raw_class_body is not None:
        body = raw_class_body
    else:
        # Use Python repr (not JSON) so True/False/None become valid
        # Python literal nodes that the AST extractor accepts.
        info_repr = repr(info)
        body = f"    DRIVER_INFO = {info_repr}\n"
    fp.write_text(
        "class TestDriver:\n"
        + body,
        encoding="utf-8",
    )
    return fp


@pytest.fixture(
    params=[True, False],
    ids=["with_json_schema", "without_json_schema"],
)
def json_schema(request) -> bool:
    """Fixture that parametrizes tests to run once with JSON Schema validation
    and once without.
    """
    return request.param


def _run(root: Path, *args: str, json_schema_only: bool = False) -> tuple[int, str, str]:
    """Run build_index.main against `root` and capture exit code + stderr.

    By default, the JSON Schema is used to validate drivers.
    Pass `bypass_json_schema=True` to skip that validation and only test the
    script's custom validation.
    """
    import io

    stderr_buf = io.StringIO()
    stdout_buf = io.StringIO()
    real_stderr, real_stdout = sys.stderr, sys.stdout
    sys.stderr, sys.stdout = stderr_buf, stdout_buf
    schema_args = ["--json-schema-file", str(JSON_SCHEMA_PATH)]
    if json_schema_only:
        schema_args.append("--check-json-schema")
    try:
        rc = build_index.main(["--root", str(root), *schema_args, *args])
    finally:
        sys.stderr, sys.stdout = real_stderr, real_stdout
    return rc, stdout_buf.getvalue(), stderr_buf.getvalue()


def _run_with_schema_file(
    root: Path, schema_file: Path, *, check: bool = False
) -> tuple[int, str, str]:
    """Like `_run`, but pointed at a schema file of the caller's choosing.

    Lets a test say "this path really has no schema on it" without touching
    the repo's own.
    """
    import io

    stderr_buf = io.StringIO()
    stdout_buf = io.StringIO()
    real_stderr, real_stdout = sys.stderr, sys.stdout
    sys.stderr, sys.stdout = stderr_buf, stdout_buf
    argv = ["--root", str(root), "--json-schema-file", str(schema_file)]
    if check:
        argv.append("--check-json-schema")
    try:
        rc = build_index.main(argv)
    finally:
        sys.stderr, sys.stdout = real_stderr, real_stdout
    return rc, stdout_buf.getvalue(), stderr_buf.getvalue()


# --- Round trip ------------------------------------------------------------


def test_round_trip_valid_drivers(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    _write_python_driver(tmp_path)

    rc, _, err = _run(tmp_path)
    assert rc == 0, err

    index = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
    assert "_meta" in index
    assert index["_meta"]["schema_version"] == "1"
    assert index["_meta"]["total_drivers"] == 2
    assert index["_meta"]["shards"] is None

    ids = [d["id"] for d in index["drivers"]]
    assert set(ids) == {"test_driver", "test_py_driver"}

    # Every driver should have file + format set by the collector
    for d in index["drivers"]:
        assert d["file"]
        assert d["format"] in ("avcdriver", "python")


def test_devices_json_emitted_alongside_index(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        extra_yaml=(
            "compatible_models:\n"
            "  - manufacturer: Acme\n"
            "    models: [Model-X, Model-Y]\n"
            "    confidence: full\n"
        ),
    )
    rc, _, err = _run(tmp_path)
    assert rc == 0, err

    devices = json.loads((tmp_path / "devices.json").read_text(encoding="utf-8"))
    assert devices["_meta"]["total_devices"] == 2
    by_model = {d["model"]: d for d in devices["devices"]}
    assert "Model-X" in by_model
    assert by_model["Model-X"]["drivers"][0]["id"] == "test_driver"
    assert by_model["Model-X"]["drivers"][0]["confidence"] == "full"


def test_shards_emitted_per_category(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    rc, _, _ = _run(tmp_path)
    assert rc == 0

    audio_shard = tmp_path / "index" / "audio.json"
    assert audio_shard.exists()
    parsed = json.loads(audio_shard.read_text(encoding="utf-8"))
    assert parsed["_meta"]["category"] == "audio"
    assert len(parsed["drivers"]) == 1

    # Empty category still gets a shard with zero drivers
    lighting_shard = tmp_path / "index" / "lighting.json"
    assert lighting_shard.exists()
    assert json.loads(lighting_shard.read_text(encoding="utf-8"))["drivers"] == []


def test_check_mode_does_not_write(tmp_path: Path) -> None:
    """--check reports, it never produces the catalog itself."""
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    rc, _, err = _run(tmp_path, "--check")
    # No catalog has been built, so there is nothing matching the drivers —
    # which is exactly the state --check exists to refuse.
    assert rc == 1
    assert "out of date" in err
    assert not (tmp_path / "index.json").exists()
    assert not (tmp_path / "devices.json").exists()


# --- Catalog freshness -----------------------------------------------------
#
# The catalog carries a SHA-256 per driver file and the platform refuses a
# download whose bytes don't match, so a driver edited without regenerating
# the catalog cannot be installed at all. These pin the check that stops one
# landing — it is the only thing standing between "forgot to regenerate" and
# a driver that silently will not install.


def test_check_passes_when_the_catalog_matches_the_drivers(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    assert _run(tmp_path)[0] == 0  # build it
    rc, out, _ = _run(tmp_path, "--check")
    assert rc == 0
    assert "up to date" in out


def test_check_fails_when_a_driver_changed_without_a_rebuild(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    driver = _write_yaml_driver(tmp_path)
    assert _run(tmp_path)[0] == 0  # build it

    # The mistake, exactly as it happens: edit the driver, forget the rebuild.
    driver.write_text(
        driver.read_text(encoding="utf-8") + "\n# a later edit\n", encoding="utf-8"
    )

    rc, _, err = _run(tmp_path, "--check")
    assert rc == 1
    assert "out of date" in err
    assert "index.json" in err
    # The message has to carry the fix, not just the verdict.
    assert "scripts/build_index.py" in err


# --- Field-level validation ------------------------------------------------


@pytest.mark.parametrize(
    "field,bad_value,expected_substring",
    [
        ("id", "My_Driver", "can use only lowercase letters, digits and underscores"),
        ("category", "phasers", "category: must be 'projector'"),
        ("transport", "bluetooth", "transport: must be 'tcp'"),
        ("version", "1.0", "version: must be a version written as three numbers"),
        ("source_url", "see-the-manual", "http://"),
    ],
)
def test_field_validation_rejects_bad_values(
    tmp_path: Path, field: str, bad_value: str, expected_substring: str, json_schema: bool
) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path, overrides={field: bad_value})
    rc, _, err = _run(tmp_path, json_schema_only=json_schema)
    assert rc != 0
    if json_schema:
        assert "JSON Schema validation error" in err, err
    else:
        assert expected_substring in err, err


def test_a_python_driver_id_outside_the_pattern_fails_the_build(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_python_driver(tmp_path, info_overrides={"id": "test-py-driver"})
    rc, _, err = _run(tmp_path, json_schema_only=False)
    assert rc != 0
    assert "id: 'test-py-driver' can use only lowercase letters, digits and underscores" in err, err


def test_required_field_missing_fails(tmp_path: Path, json_schema: bool) -> None:
    _write_manufacturers(tmp_path)
    # Build a driver missing `description`
    cat_dir = tmp_path / "audio"
    cat_dir.mkdir(parents=True, exist_ok=True)
    (cat_dir / "test_driver.avcdriver").write_text(
        'id: test_driver\n'
        'name: Test\n'
        'manufacturer: Acme\n'
        'category: audio\n'
        'version: 1.0.0\n'
        'author: Tester\n'
        'transport: tcp\n'
        'source_url: https://example.com\n',
        encoding="utf-8",
    )
    rc, _, err = _run(tmp_path, json_schema_only=json_schema)
    assert rc != 0
    if json_schema:
        assert "JSON Schema validation error" in err, err
    else:
        assert "description" in err


def test_tags_must_be_lowercase_hyphenated(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        extra_yaml="tags: [NDI, ceiling-mic]\n",
    )
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "tag" in err.lower()


def test_tags_lowercase_hyphenated_pass(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        extra_yaml="tags: [ndi, ceiling-mic]\n",
    )
    rc, _, err = _run(tmp_path)
    assert rc == 0, err


def test_help_block_requires_overview_and_setup(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        extra_yaml="help:\n  overview: Just an overview\n",  # missing setup
    )
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "setup" in err


def test_ports_must_be_in_range(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        extra_yaml="ports: [70000]\n",
    )
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "65535" in err


def test_discovery_port_open_must_be_list(tmp_path: Path, json_schema: bool) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        overrides={"discovery": {"port_open": "1710"}},
    )
    rc, _, err = _run(tmp_path, json_schema_only=json_schema)
    assert rc != 0
    if json_schema:
        assert "JSON Schema validation error" in err, err
    else:
        assert "port_open must be a list" in err


def test_discovery_port_open_must_be_int(tmp_path: Path, json_schema: bool) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        overrides={"discovery": {"port_open": ["1710"]}},
    )
    rc, _, err = _run(tmp_path, json_schema_only=json_schema)
    assert rc != 0
    if json_schema:
        assert "JSON Schema validation error" in err, err
    else:
        assert "must be integers" in err


def test_discovery_port_open_out_of_range(tmp_path: Path, json_schema: bool) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        overrides={"discovery": {"port_open": [70000]}},
    )
    rc, _, err = _run(tmp_path, json_schema_only=json_schema)
    assert rc != 0
    if json_schema:
        assert "JSON Schema validation error" in err, err
    else:
        assert "out of range" in err


@pytest.mark.parametrize("port", [22, 80, 443, 8000, 8080, 8443, 8888])
def test_discovery_port_open_too_generic(tmp_path: Path, port: int, json_schema: bool) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        overrides={"discovery": {"port_open": [port]}},
    )
    rc, _, err = _run(tmp_path, json_schema_only=json_schema)
    assert rc != 0
    if json_schema:
        assert "JSON Schema validation error" in err, err
    else:
        assert "too generic" in err


def test_discovery_port_open_valid_pass(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        overrides={"discovery": {"port_open": [1710, 4352]}},
    )
    rc, _, err = _run(tmp_path)
    assert rc == 0, err


# --- The `requires` catalog-compat gate --------------------------------------
#
# Pre-0.23.0 platform parsers silently ignore SSDP description filters,
# collapsing distinct filtered claims into colliding unfiltered ones —
# which used to knock the ENTIRE catalog out of their scans. The build
# stamps `requires: "0.23.0"` onto any entry using the filters, a
# top-level discovery key old parsers reject, so they skip just that
# driver's hints.


def _index_discovery(tmp_path: Path, driver_id: str = "test_driver") -> dict:
    index = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
    (entry,) = [d for d in index["drivers"] if d["id"] == driver_id]
    return entry.get("discovery") or {}


def test_ssdp_filters_stamp_requires_on_catalog_entry(tmp_path: Path) -> None:
    # The index is stamped whatever the floor: a release below it still scans
    # with the catalog.
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        overrides={"min_platform_version": "0.23.0", "discovery": {"ssdp": [
            {"device_type": "urn:acme:device:MixerFamily:1", "model": "Mixer-6"},
        ]}},
    )
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    disc = _index_discovery(tmp_path)
    assert disc["requires"] == "0.23.0"
    # The ssdp entries themselves pass through unchanged.
    assert disc["ssdp"] == [
        {"device_type": "urn:acme:device:MixerFamily:1", "model": "Mixer-6"},
    ]


def test_plain_ssdp_emits_no_requires(tmp_path: Path) -> None:
    # Unfiltered entries stay readable by every platform — no gate.
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        overrides={"discovery": {"ssdp": "urn:acme:device:Widget:1"}},
    )
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    assert "requires" not in _index_discovery(tmp_path)


def test_hand_authored_newer_requires_kept(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        overrides={"min_platform_version": "0.23.0", "discovery": {
            "requires": "0.30.0",
            "ssdp": [{"device_type": "urn:acme:device:MixerFamily:1",
                      "model": "Mixer-6"}],
        }},
    )
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    assert _index_discovery(tmp_path)["requires"] == "0.30.0"


def test_hand_authored_older_requires_raised_to_gate(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        overrides={"min_platform_version": "0.23.0", "discovery": {
            "requires": "0.1.0",
            "ssdp": [{"device_type": "urn:acme:device:MixerFamily:1",
                      "model": "Mixer-6"}],
        }},
    )
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    assert _index_discovery(tmp_path)["requires"] == "0.23.0"


def test_udp_reply_port_stamps_requires_on_catalog_entry(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    probe = {
        "port": 40001, "send_hex": "AC 01", "expect_hex": "AC 02",
        "reply_port": 40002,
    }
    _write_yaml_driver(tmp_path, overrides={"min_platform_version": "0.37.2", "discovery": {"udp_probe": probe}})
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    disc = _index_discovery(tmp_path)
    assert disc["requires"] == "0.37.2"
    assert disc["udp_probe"] == probe


def test_a_certificate_match_stamps_the_release_that_reads_it(tmp_path: Path) -> None:
    # 0.23.0 refuses cert_subject as an unknown probe key; stamped, it skips
    # the block as written for a newer platform instead.
    _write_manufacturers(tmp_path)
    probe = {"port": 443, "tls": True, "cert_subject": "CN=ACME-"}
    _write_yaml_driver(tmp_path, overrides={"min_platform_version": "0.24.0", "discovery": {"tcp_probe": probe}})
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    disc = _index_discovery(tmp_path)
    assert disc["requires"] == "0.24.0"
    assert disc["tcp_probe"] == probe


@pytest.mark.parametrize(("oui", "requires"), [
    # An IEEE MA-M or MA-S block: a release before 0.36.0 cuts it to three
    # octets and credits its maker with the whole shared block.
    (["18:66:96:1"], "0.36.0"),
    (["00:0e:dd"], None),
])
def test_an_oui_block_stamps_the_release_that_reads_it_as_one(
    tmp_path: Path, oui: list, requires: str | None,
) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path, overrides={"min_platform_version": "0.36.0", "discovery": {"oui": oui}})
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    assert _index_discovery(tmp_path).get("requires") == requires


def test_a_block_newer_than_the_floor_carries_its_stamp_in_the_file(tmp_path: Path) -> None:
    """The installed copy is the driver file, so the stamp an older release
    skips the block by is written there, not only in the index."""
    _write_manufacturers(tmp_path)
    probe = {"port": 40001, "send_hex": "AC 01", "expect_hex": "AC 02", "reply_port": 40002}
    _write_yaml_driver(tmp_path, overrides={"min_platform_version": "0.25.0", "discovery": {"udp_probe": probe}})
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert (
        'audio/test_driver.avcdriver: discovery uses discovery.udp_probe.reply_port, which needs '
        'platform 0.37.2, but min_platform_version is "0.25.0". Add requires: "0.37.2"'
    ) in err

    _write_yaml_driver(tmp_path, overrides={
        "min_platform_version": "0.25.0", "discovery": {"requires": "0.37.2", "udp_probe": probe},
    })
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    assert _index_discovery(tmp_path)["requires"] == "0.37.2"


def test_a_field_older_than_the_requires_key_stamps_nothing(tmp_path: Path) -> None:
    # tls is read from 0.15.0, before any release read `requires`: a stamp
    # would only make 0.15.0 to 0.22 refuse a block they read in full.
    _write_manufacturers(tmp_path)
    probe = {"port": 443, "tls": True, "send_ascii": "ID?", "expect": "ACME"}
    _write_yaml_driver(tmp_path, overrides={
        "min_platform_version": "0.15.0", "discovery": {"tcp_probe": probe},
    })
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    assert "requires" not in _index_discovery(tmp_path)


def test_a_yaml_driver_offered_where_a_field_older_than_the_requires_key_is_refused(
    tmp_path: Path,
) -> None:
    # From 0.11.0 a YAML loader refuses the whole driver over tls, until 0.15.0
    # reads it, and no stamp reaches those releases: the floor covers it.
    _write_manufacturers(tmp_path)
    probe = {"port": 443, "tls": True, "send_ascii": "ID?", "expect": "ACME"}
    _write_yaml_driver(tmp_path, overrides={
        "min_platform_version": "0.9.0", "discovery": {"tcp_probe": probe},
    })
    rc, _, err = _run(tmp_path)
    assert rc == 1
    assert (
        'discovery uses discovery.tcp_probe.tls, which needs platform 0.15.0, but '
        'min_platform_version is "0.9.0".'
    ) in err


@pytest.mark.parametrize(("kind", "reply_port", "message"), [
    ("tcp", 40002, "discovery.tcp_probe.reply_port is only valid on a udp_probe"),
    ("udp", 0, "discovery.udp_probe.reply_port must be >= 1 (got 0)"),
    ("udp", "40002", "discovery.udp_probe.reply_port must be an integer"),
])
def test_reply_port_refused_where_the_platform_refuses_it(
    tmp_path: Path, kind: str, reply_port: object, message: str,
) -> None:
    _write_manufacturers(tmp_path)
    probe = {
        "port": 40001, "send_hex": "AC 01", "expect_hex": "AC 02",
        "reply_port": reply_port,
    }
    _write_yaml_driver(tmp_path, overrides={"discovery": {f"{kind}_probe": probe}})
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert message in err


def test_unparseable_requires_rejected(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        overrides={"discovery": {"requires": "latest"}},
    )
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "discovery.requires" in err


# --- A discovery block is judged by the platform's own reader ----------------
#
# The catalog runs the platform's discovery reader (vendored with the driver
# contract), so a block passes here exactly when the platform takes it.

_FOLLOW_UP = {"port": 5000, "send_ascii": "Q", "expect": "A"}


def test_a_cert_subject_without_tls_is_refused_as_the_platform_refuses_it(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    probe = {"port": 443, "cert_subject": "(", "expect": "x"}
    _write_yaml_driver(tmp_path, overrides={"discovery": {"tcp_probe": probe}})
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "discovery.tcp_probe.cert_subject requires tls: true" in err


def test_what_a_follow_up_step_sends_and_matches_is_checked(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    then = {"send_hex": "zz", "expect_regex": "(", "expect": "b"}
    _write_yaml_driver(tmp_path, overrides={"discovery": {"tcp_probe": {**_FOLLOW_UP, "then": then}}})
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "discovery.tcp_probe.then.send_hex is not valid hex" in err
    assert "discovery.tcp_probe.then declares multiple matchers" in err


def test_a_driver_with_no_discovery_block_is_not_warned_about(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    assert "never participate in matching" not in err


def test_a_declared_block_with_nothing_in_it_is_warned_about(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path, overrides={"discovery": {}})
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    assert "discovery block declares no fingerprints or hints" in err


def test_a_requires_that_is_not_text_is_one_error_not_a_crash(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    then = {"send_ascii": "R", "expect_silence": True}
    _write_yaml_driver(tmp_path, overrides={"discovery": {
        "requires": 5, "tcp_probe": {**_FOLLOW_UP, "then": then},
    }})
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "discovery.requires must be a version string" in err
    assert "has no attribute" not in err


def test_a_python_driver_s_block_is_judged_once_by_the_same_reader(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    probe = {"port": 443, "cert_subject": "(", "expect": "x"}
    _write_python_driver(tmp_path, info_overrides={"discovery": {"tcp_probe": probe}})
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert err.count("discovery.tcp_probe.cert_subject requires tls: true") == 1


# --- Cross-driver validation -----------------------------------------------


def test_duplicate_ids_rejected(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path, filename="a.avcdriver")
    _write_yaml_driver(tmp_path, filename="b.avcdriver")  # same id "test_driver"
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "duplicate" in err.lower()


def test_unknown_manufacturer_rejected(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path, mfrs=["Acme"])
    _write_yaml_driver(tmp_path, overrides={"manufacturer": "Unknown Co"})
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "manufacturers.json" in err


def test_unknown_compatible_models_manufacturer_rejected(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path, mfrs=["Acme"])
    _write_yaml_driver(
        tmp_path,
        extra_yaml=(
            "compatible_models:\n"
            "  - manufacturer: Mystery\n"
            "    models: [Model-A]\n"
            "    confidence: full\n"
        ),
    )
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "Mystery" in err


def test_replacement_id_required_when_deprecated(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path, extra_yaml="deprecated: true\n")
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "replacement_id" in err


def test_replacement_id_invalid_when_not_deprecated(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path, extra_yaml='replacement_id: other_driver\n')
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "deprecated" in err.lower()


def test_replacement_id_must_resolve(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        extra_yaml="deprecated: true\nreplacement_id: nonexistent\n",
    )
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "nonexistent" in err


def test_replacement_id_resolves_pass(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        filename="old.avcdriver",
        overrides={"id": "old_driver"},
        extra_yaml="deprecated: true\nreplacement_id: new_driver\n",
    )
    _write_yaml_driver(
        tmp_path,
        filename="new.avcdriver",
        overrides={"id": "new_driver", "name": "New Driver"},
    )
    rc, _, err = _run(tmp_path)
    assert rc == 0, err


def test_overlapping_full_confidence_without_notes_rejected(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        filename="a.avcdriver",
        overrides={"id": "driver_a"},
        extra_yaml=(
            "compatible_models:\n"
            "  - manufacturer: Acme\n"
            "    models: [Model-X]\n"
            "    confidence: full\n"
        ),
    )
    _write_yaml_driver(
        tmp_path,
        filename="b.avcdriver",
        overrides={"id": "driver_b", "name": "Driver B"},
        extra_yaml=(
            "compatible_models:\n"
            "  - manufacturer: Acme\n"
            "    models: [Model-X]\n"
            "    confidence: full\n"
        ),
    )
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "Model-X" in err


def test_overlapping_full_confidence_with_notes_pass(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        filename="a.avcdriver",
        overrides={"id": "driver_a"},
        extra_yaml=(
            "compatible_models:\n"
            "  - manufacturer: Acme\n"
            "    models: [Model-X]\n"
            "    confidence: full\n"
            "    notes: Older firmware\n"
        ),
    )
    _write_yaml_driver(
        tmp_path,
        filename="b.avcdriver",
        overrides={"id": "driver_b", "name": "Driver B"},
        extra_yaml=(
            "compatible_models:\n"
            "  - manufacturer: Acme\n"
            "    models: [Model-X]\n"
            "    confidence: full\n"
            "    notes: Newer firmware\n"
        ),
    )
    rc, _, err = _run(tmp_path)
    assert rc == 0, err


# --- Python AST extraction -------------------------------------------------


def test_module_level_driver_info_rejected(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    cat = tmp_path / "projectors"
    cat.mkdir(parents=True, exist_ok=True)
    (cat / "bad_driver.py").write_text(
        'DRIVER_INFO = {"id": "bad_driver"}\n',
        encoding="utf-8",
    )
    # Add one valid driver so the build doesn't fail "no drivers"
    _write_yaml_driver(tmp_path)
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "DRIVER_INFO" in err or "no DRIVER_INFO" in err


def test_a_python_driver_saved_with_a_byte_order_mark_builds(tmp_path: Path) -> None:
    """Read as Python's import reads it: the mark some editors write first is
    dropped, as it is when the platform loads the driver."""
    _write_manufacturers(tmp_path)
    fp = _write_python_driver(tmp_path)
    fp.write_bytes(b"\xef\xbb\xbf" + fp.read_bytes())
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    index = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
    assert [d["id"] for d in index["drivers"]] == ["test_py_driver"]


def test_a_python_driver_python_cannot_decode_is_a_reported_error(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    fp = _write_python_driver(tmp_path)
    fp.write_bytes(b"# -*- coding: acme-8 -*-\n" + fp.read_bytes())
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "test_driver.py cannot be read as Python source" in err


def test_dict_constructor_call_in_driver_info_rejected(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_python_driver(
        tmp_path,
        raw_class_body='    DRIVER_INFO = dict(id="x", name="y")\n',
    )
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "literal" in err.lower() or "DRIVER_INFO" in err


def test_python_driver_with_nested_compatible_models(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_python_driver(
        tmp_path,
        info_overrides={
            "compatible_models": [
                {
                    "manufacturer": "Acme",
                    "models": ["Model-1", "Model-2"],
                    "confidence": "partial",
                    "notes": "Lacks NDI",
                }
            ],
        },
    )
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    devices = json.loads((tmp_path / "devices.json").read_text(encoding="utf-8"))
    by_model = {d["model"]: d for d in devices["devices"]}
    assert by_model["Model-1"]["drivers"][0]["confidence"] == "partial"
    assert by_model["Model-1"]["drivers"][0]["notes"] == "Lacks NDI"


def test_python_driver_may_use_ssh_transport(tmp_path: Path) -> None:
    # ssh is valid for Python drivers (they can drive an SSH CLI session), so
    # the schema check allows it for .py files even though the .avcdriver schema
    # omits it. See _python_driver_schema in build_index.py.
    _write_manufacturers(tmp_path)
    _write_python_driver(tmp_path, info_overrides={"transport": "ssh"})
    rc, _, err = _run(tmp_path, json_schema_only=True)
    assert rc == 0, err


def test_yaml_driver_may_not_use_ssh_transport(tmp_path: Path) -> None:
    # The YAML schema deliberately omits ssh: a declarative driver can't drive
    # an SSH CLI session, so the check keeps catching it at authoring time.
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path, overrides={"transport": "ssh"})
    rc, _, err = _run(tmp_path, json_schema_only=True)
    assert rc != 0
    assert "JSON Schema validation error" in err, err


# --- devices-extra ---------------------------------------------------------


def test_devices_extra_merged(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    (tmp_path / "devices-extra.json").write_text(
        json.dumps(
            {
                "devices": [
                    {
                        "manufacturer": "Other",
                        "model": "Untestable-100",
                        "category": "switcher",
                        "drivers": [],
                        "status": "no_driver",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    devices = json.loads((tmp_path / "devices.json").read_text(encoding="utf-8"))
    by_model = {d["model"]: d for d in devices["devices"]}
    assert by_model["Untestable-100"]["status"] == "no_driver"


def test_devices_extra_collision_with_driver_rejected(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        extra_yaml=(
            "compatible_models:\n"
            "  - manufacturer: Acme\n"
            "    models: [Model-X]\n"
            "    confidence: full\n"
        ),
    )
    (tmp_path / "devices-extra.json").write_text(
        json.dumps(
            {
                "devices": [
                    {
                        "manufacturer": "Acme",
                        "model": "Model-X",
                        "category": "audio",
                        "drivers": [],
                        "status": "no_driver",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "Model-X" in err


def test_a_device_listed_twice_in_the_extras_is_named_as_that(tmp_path: Path) -> None:
    """No driver lists it, so the message does not send the reader to one."""
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    extra = {"manufacturer": "Other", "model": "Q", "category": "audio", "drivers": [], "status": "no_driver"}
    (tmp_path / "devices-extra.json").write_text(json.dumps({"devices": [extra, extra]}), encoding="utf-8")
    rc, _, err = _run(tmp_path)
    assert rc == 1
    assert "devices-extra.json: (Other, Q) is listed twice. Remove one of the entries." in err
    assert "compatible_models" not in err


@pytest.mark.parametrize("models", [
    [{"manufacturer": "Acme", "models": ["Model-X", "Model-X"], "confidence": "full"}],
    [{"manufacturer": "Acme", "models": ["Model-X"], "confidence": "full"}] * 2,
], ids=["in_one_entry", "in_two_entries"])
def test_a_model_one_driver_lists_twice_is_not_blamed_on_another(tmp_path: Path, models: list) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path, overrides={"compatible_models": models})
    rc, _, err = _run(tmp_path)
    assert rc == 1
    assert "audio/test_driver.avcdriver: lists Acme Model-X twice with `confidence: full`. List it once." in err
    assert "already does" not in err


# --- platform validation rules (the vendored copy build_index runs) ---------
# Rejection behavior is pinned case-by-case in test_vendored_contract.py;
# these spot-check the wiring plus the valid shapes the rejection corpus
# can't cover.


def _platform_errors(overrides: dict) -> list[str]:
    base = {"id": "acme_widget", "name": "Acme Widget", "transport": "tcp"}
    base.update(overrides)
    return validate_driver_definition(base)


def test_frame_parser_valid_header_sizes() -> None:
    for size in (1, 2, 4):
        data = {"frame_parser": {"type": "length_prefix", "header_size": size}}
        assert _platform_errors(data) == []


def test_frame_parser_bad_header_size() -> None:
    for bad in (3, 8, 0):
        data = {"frame_parser": {"type": "length_prefix", "header_size": bad}}
        assert any("header_size" in e for e in _platform_errors(data)), bad


def test_frame_parser_negative_offset_ok() -> None:
    data = {"frame_parser": {"type": "length_prefix", "header_size": 2,
                             "header_offset": -2}}
    assert _platform_errors(data) == []


def test_frame_parser_bad_offset_type() -> None:
    data = {"frame_parser": {"type": "length_prefix", "header_offset": "two"}}
    assert any("header_offset" in e for e in _platform_errors(data))


def test_frame_parser_fixed_length() -> None:
    ok = {"frame_parser": {"type": "fixed_length", "length": 8}}
    assert _platform_errors(ok) == []
    bad = {"frame_parser": {"type": "fixed_length", "length": 0}}
    assert any("length" in e for e in _platform_errors(bad))


def test_frame_parser_unknown_type() -> None:
    data = {"frame_parser": {"type": "crc16"}}
    errs = _platform_errors(data)
    assert any("crc16" in e or "type" in e for e in errs)


def test_frame_parser_absent_is_ok() -> None:
    assert _platform_errors({}) == []


def test_child_entity_types_valid() -> None:
    data = {"child_entity_types": {"encoder": {}, "decoder": {}, "zone_1": {}}}
    assert _platform_errors(data) == []


def test_child_entity_types_must_be_mapping() -> None:
    data = {"child_entity_types": ["encoder", "decoder"]}
    assert any("mapping" in e for e in _platform_errors(data))


def test_child_entity_types_rejects_dots() -> None:
    # A dot would corrupt device.<id>.<child_type>.<local_id>.<prop> keys.
    data = {"child_entity_types": {"enc.oder": {}}}
    assert any("dots" in e for e in _platform_errors(data))


def test_child_entity_types_rejects_glob() -> None:
    # Glob metachars break the fnmatch dispatch routing per-child state changes.
    for name in ("enc*", "dec?", "zone["):
        data = {"child_entity_types": {name: {}}}
        assert any("glob" in e for e in _platform_errors(data)), name


def test_child_entity_types_rejects_empty_name() -> None:
    data = {"child_entity_types": {"": {}}}
    assert any("non-empty" in e for e in _platform_errors(data))


def test_invalid_yaml_driver_fails_check_with_platform_message(tmp_path: Path) -> None:
    # End-to-end: a YAML driver the platform loader would reject must fail
    # the catalog check with the same rule's message, prefixed by the file.
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        overrides={"polling": {"interval": 5, "queries": ["PWR?\r"]}},
    )
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "audio/test_driver.avcdriver" in err
    assert "polling.interval" in err


def test_python_driver_index_fields_only_skips_platform_rules(tmp_path: Path) -> None:
    # Python drivers contribute only index fields to the catalog; the
    # platform validates their full DRIVER_INFO at load. A Python-only
    # capability in DRIVER_INFO must not trip the YAML rules here.
    _write_manufacturers(tmp_path)
    _write_python_driver(
        tmp_path,
        info_overrides={"transport": "ssh"},
    )
    rc, _, err = _run(tmp_path)
    assert rc == 0, err


# --- Artifact hashes (`files`) ----------------------------------------------
#
# The platform hashes every file it downloads during an install and compares it
# against this map before writing anything to driver_repo/. So the map has to
# describe exactly the set the installer fetches: a hash that is wrong, missing,
# or for a file the installer never asks for all break that check.


def _sha256_of(path: Path) -> str:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _entry_by_id(root: Path, driver_id: str) -> dict:
    index = json.loads((root / "index.json").read_text(encoding="utf-8"))
    return next(d for d in index["drivers"] if d["id"] == driver_id)


def test_files_map_hashes_the_driver_file(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    yaml_path = _write_yaml_driver(tmp_path)
    rc, _, err = _run(tmp_path)
    assert rc == 0, err

    entry = _entry_by_id(tmp_path, "test_driver")
    assert entry["files"] == {"audio/test_driver.avcdriver": _sha256_of(yaml_path)}
    # The map is keyed by the same repo-relative path the entry advertises,
    # so the installer can look up what it just downloaded.
    assert entry["file"] in entry["files"]


def test_files_map_tracks_edits_to_the_driver(tmp_path: Path) -> None:
    # A real hash of real bytes, not a placeholder: editing the driver must
    # move the hash, which is what makes a stale catalog detectable.
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    rc, _, _ = _run(tmp_path)
    assert rc == 0
    before = _entry_by_id(tmp_path, "test_driver")["files"]

    _write_yaml_driver(tmp_path, overrides={"description": "Edited description."})
    rc, _, _ = _run(tmp_path)
    assert rc == 0
    after = _entry_by_id(tmp_path, "test_driver")["files"]

    assert before != after


def test_files_map_includes_declared_yaml_companion(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    companion = tmp_path / "audio" / "test_driver_discovery.py"
    companion.parent.mkdir(parents=True, exist_ok=True)
    companion.write_text("def probe(ctx):\n    return None\n", encoding="utf-8")
    _write_yaml_driver(
        tmp_path,
        overrides={"discovery": {"python": "./test_driver_discovery.py"}},
    )
    rc, _, err = _run(tmp_path)
    assert rc == 0, err

    files = _entry_by_id(tmp_path, "test_driver")["files"]
    assert files["audio/test_driver_discovery.py"] == _sha256_of(companion)


def test_files_map_includes_declared_companion_in_mapping_form(tmp_path: Path) -> None:
    # `discovery.python` accepts a bare path or a {file, cross_vendor} mapping.
    # Both declare the same companion, so both must be hashed.
    _write_manufacturers(tmp_path)
    companion = tmp_path / "audio" / "test_driver_discovery.py"
    companion.parent.mkdir(parents=True, exist_ok=True)
    companion.write_text("def probe(ctx):\n    return None\n", encoding="utf-8")
    _write_yaml_driver(
        tmp_path,
        overrides={
            "discovery": {
                "python": {"file": "./test_driver_discovery.py", "cross_vendor": True}
            }
        },
    )
    rc, _, err = _run(tmp_path)
    assert rc == 0, err

    files = _entry_by_id(tmp_path, "test_driver")["files"]
    assert files["audio/test_driver_discovery.py"] == _sha256_of(companion)


def test_files_map_includes_python_convention_companions(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    main = _write_python_driver(tmp_path)
    sim = tmp_path / "projectors" / "test_driver_sim.py"
    disco = tmp_path / "projectors" / "test_driver_discovery.py"
    sim.write_text(
        "class TestSimulator:\n"
        '    SIMULATOR_INFO = {"driver_id": "test_py_driver", "name": "Test", "initial_state": {}}\n',
        encoding="utf-8",
    )
    disco.write_text("def probe(ctx):\n    return None\n", encoding="utf-8")

    rc, _, err = _run(tmp_path)
    assert rc == 0, err

    files = _entry_by_id(tmp_path, "test_py_driver")["files"]
    assert files == {
        "projectors/test_driver.py": _sha256_of(main),
        "projectors/test_driver_discovery.py": _sha256_of(disco),
        "projectors/test_driver_sim.py": _sha256_of(sim),
    }


def test_files_map_omits_python_companions_that_do_not_exist(tmp_path: Path) -> None:
    # The platform fetches these by naming convention and treats a 404 as
    # "ships without one". Listing an absent file would make every install of
    # this driver look truncated.
    _write_manufacturers(tmp_path)
    main = _write_python_driver(tmp_path)
    rc, _, err = _run(tmp_path)
    assert rc == 0, err

    files = _entry_by_id(tmp_path, "test_py_driver")["files"]
    assert files == {"projectors/test_driver.py": _sha256_of(main)}


def test_files_map_omits_yaml_sim_companion(tmp_path: Path) -> None:
    # A YAML driver simulates from its inline `simulator:` block, so the
    # install path never fetches a sibling _sim.py even when the repo ships
    # one. Listing it would be a hash the installer can never satisfy.
    _write_manufacturers(tmp_path)
    yaml_path = _write_yaml_driver(tmp_path)
    (tmp_path / "audio" / "test_driver_sim.py").write_text("SIM = True\n", encoding="utf-8")

    rc, _, err = _run(tmp_path)
    assert rc == 0, err

    files = _entry_by_id(tmp_path, "test_driver")["files"]
    assert files == {"audio/test_driver.avcdriver": _sha256_of(yaml_path)}


def test_files_map_cannot_be_declared_by_the_driver(tmp_path: Path) -> None:
    # `files` is computed from bytes on disk. A driver that declares its own
    # must not be able to pin a hash of its choosing into the catalog — and it
    # is now refused outright rather than quietly ignored, because `files` is
    # not a key the driver format has. (The computed map is asserted by the
    # two tests above; this one is about an author who tries to supply it.)
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        extra_yaml='files: {"audio/test_driver.avcdriver": "deadbeef"}\n',
    )
    rc, _, err = _run(tmp_path)
    assert rc != 0
    assert "unknown key 'files'" in err, err


def test_shard_entries_carry_the_same_hashes(tmp_path: Path) -> None:
    # Installs can be driven from a category shard as well as the monolith.
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    rc, _, err = _run(tmp_path)
    assert rc == 0, err

    shard = json.loads((tmp_path / "index" / "audio.json").read_text(encoding="utf-8"))
    assert shard["drivers"][0]["files"] == _entry_by_id(tmp_path, "test_driver")["files"]


# --- Unknown keys in a Python driver's runtime blocks ------------------------
#
# Only the ~20 index fields used to be extracted from a Python DRIVER_INFO, so
# a misspelled or invented key anywhere else shipped inert: the setting simply
# never did anything. These cover the whole dict being checked instead.


def _python_driver_with(root: Path, extra_info: str) -> Path:
    """Stage a Python driver whose DRIVER_INFO carries a raw extra block."""
    base = {
        "id": "test_py_driver",
        "name": "Test Python Driver",
        "manufacturer": "Acme",
        "category": "projector",
        "version": "1.0.0",
        "author": "Tester",
        "transport": "tcp",
        "description": "Python fixture.",
        "source_url": "https://example.com/test-protocol",
    }
    inner = ", ".join(f"{k!r}: {v!r}" for k, v in base.items())
    return _write_python_driver(
        root,
        raw_class_body=f"    DRIVER_INFO = {{{inner}, {extra_info}}}\n",
    )


def test_unknown_key_in_a_python_runtime_block_is_rejected(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _python_driver_with(
        tmp_path,
        "'commands': {'set_level': {'label': 'Set Level', 'send': 'L {v}',"
        " 'params': {'v': {'type': 'integer', 'untis': '%'}}}}",
    )

    rc, _, err = _run(tmp_path)
    assert rc == 1
    assert "untis" in err, err


def test_a_computed_value_does_not_silence_the_keys_around_it(tmp_path: Path) -> None:
    """A value the extractor cannot evaluate must not skip its siblings.

    Giving up on the whole block would turn "one value is computed" into
    "none of these keys were checked" — the hole this check exists to close.
    """
    _write_manufacturers(tmp_path)
    _python_driver_with(
        tmp_path,
        "'commands': {'set_level': {'label': 'Set Level', 'send': 'L {v}',"
        " 'params': {'v': {'type': 'integer', 'values': sorted({'a': 1}),"
        " 'untis': '%'}}}}",
    )

    rc, _, err = _run(tmp_path)
    assert rc == 1
    assert "untis" in err, err


def test_a_computed_block_is_reported_not_silently_skipped(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _python_driver_with(tmp_path, "'commands': dict(_BUILT)")

    rc, out, err = _run(tmp_path)
    assert rc == 0, err
    assert "could not be read" in out, out


# --- Why schema validation could not run -----------------------------------


class _RaisingValidator:
    """A stand-in for a compiled schema whose check raises."""

    def __init__(self, error: BaseException) -> None:
        self._error = error

    def validate(self, _instance: Any) -> None:
        raise self._error


def test_a_value_the_schema_library_cannot_represent_is_the_driver_s_error() -> None:
    validator = _RaisingValidator(ValueError("Dict key must be str"))
    assert build_index._validate_json_schema("audio/a.avcdriver", {}, validator) == [
        "audio/a.avcdriver: JSON Schema validation error: Dict key must be str"
    ]


@pytest.mark.parametrize("error", [KeyboardInterrupt(), RuntimeError("broken"), MemoryError()], ids=repr)
def test_the_schema_check_failing_is_not_reported_as_the_driver_s_error(error: BaseException) -> None:
    """Ctrl-C stops the run, and a fault in the validator shows as itself."""
    with pytest.raises(type(error)):
        build_index._validate_json_schema("audio/a.avcdriver", {}, _RaisingValidator(error))


def test_an_absent_jsonschema_package_is_not_reported_as_a_missing_file(
    tmp_path: Path, monkeypatch
) -> None:
    """The two reasons validation can't run must not share one message.

    Both used to print "JSON Schema file not found at <path>". When the real
    cause was an environment without `jsonschema-rs`, that named a path where
    the file was sitting right there, and the check failed 18 tests while
    pointing at the wrong thing entirely.
    """
    _write_manufacturers(tmp_path)
    _write_python_driver(tmp_path)
    monkeypatch.setattr(build_index, "jsonschema_validator_for", None)

    rc, _, err = _run(tmp_path, json_schema_only=True)

    assert rc == 1
    assert "jsonschema-rs is not installed" in err, err
    # The schema file is present; saying otherwise is the bug.
    assert JSON_SCHEMA_PATH.is_file()
    assert "not found" not in err, err


def test_a_genuinely_missing_schema_file_still_names_the_file(
    tmp_path: Path,
) -> None:
    _write_manufacturers(tmp_path)
    _write_python_driver(tmp_path)
    absent = tmp_path / "no_such.schema.json"

    rc, _, err = _run_with_schema_file(tmp_path, absent, check=True)

    assert rc == 1
    assert f"JSON Schema file not found at {absent}" in err, err


def test_without_check_the_reason_is_a_warning_and_the_build_proceeds(
    tmp_path: Path, monkeypatch
) -> None:
    """Schema validation is optional unless asked for; the reason still shows."""
    _write_manufacturers(tmp_path)
    _write_python_driver(tmp_path)
    monkeypatch.setattr(build_index, "jsonschema_validator_for", None)

    rc, _, err = _run(tmp_path)

    assert rc == 0, err
    assert "jsonschema-rs is not installed" in err, err
    assert "skipping schema validation" in err, err


def test_the_platforms_warnings_print_and_never_fail_the_build(tmp_path: Path) -> None:
    """A serial driver that reads replies with no liveness block gets the
    platform validator's warning, in the same words, and still builds."""
    from _vendor.avcdriver_semantic import validate_driver_warnings

    _write_manufacturers(tmp_path)
    overrides = {
        "transport": "serial",
        "state_variables": {"power": {"type": "string", "label": "Power"}},
        "responses": [{"match": "PWR=(\\w+)", "set": {"power": "$1"}}],
    }
    _write_yaml_driver(tmp_path, overrides=overrides)

    rc, _, err = _run(tmp_path)

    assert rc == 0, err
    definition = {"transport": "serial", **overrides}
    [expected] = validate_driver_warnings(definition)
    assert f"warning: audio/test_driver.avcdriver: {expected}" in err, err


# --- min_platform_version, computed from the fields a driver uses -----------
#
# The floor itself is the platform's rule (and its own tests); what these pin
# is the catalog's stricter reading of it: publishing without the field at all
# offers the driver to releases that will run it wrong.


def test_a_driver_declaring_too_low_a_platform_version_is_rejected(
    tmp_path: Path,
) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        overrides={"web_ui": True, "min_platform_version": "0.23.0"},
    )

    rc, _, err = _run(tmp_path, "--check")

    assert rc == 1
    assert "min_platform_version" in err, err
    # The field that forces the floor is named — otherwise the author has to
    # bisect their own driver to find out what is buying the version.
    assert "web_ui" in err and "0.24.0" in err, err


def test_the_rejection_is_reported_once(tmp_path: Path) -> None:
    """Two gates ask the same rule; the author should hear it once."""
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        overrides={"web_ui": True, "min_platform_version": "0.23.0"},
    )

    _, _, err = _run(tmp_path, "--check")

    assert err.count("min_platform_version is") == 1, err


@pytest.mark.parametrize(
    ("field", "value"),
    [("category", "nope"), ("version", "1.0"), ("source_url", "ftp://x"), ("tags", ["Video Wall"]), ("ports", [70000])],
)
def test_a_field_both_checks_refuse_is_named_once(tmp_path: Path, field: str, value: Any) -> None:
    """The catalog's entry check and the platform's rules hold some fields
    to the same rule; the author hears the platform's sentence alone."""
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path, overrides={field: value})

    rc, _, err = _run(tmp_path, "--check")

    assert rc == 1
    lines = [line for line in err.splitlines() if f": {field}" in line]
    assert len(lines) == 1, err
    assert "Value error" not in lines[0], err


@pytest.mark.parametrize("field", ["id", "name", "transport"])
def test_a_missing_field_both_checks_ask_for_is_named_once(tmp_path: Path, field: str) -> None:
    _write_manufacturers(tmp_path)
    driver = _write_yaml_driver(tmp_path)
    lines = driver.read_text(encoding="utf-8").splitlines(keepends=True)
    driver.write_text("".join(ln for ln in lines if not ln.startswith(f"{field}:")), encoding="utf-8")

    rc, _, err = _run(tmp_path, "--check")

    assert rc == 1
    assert [ln for ln in err.splitlines() if ln.startswith("  - ")] == [
        f"  - audio/test_driver.avcdriver: Missing required field: {field}"
    ]


@pytest.mark.parametrize(
    ("field", "value", "sentence"),
    [
        ("discovery", "x", "'discovery' must be a mapping, got str"),
        ("min_platform_version", "one", "min_platform_version must be a version number like \"0.25.0\" (got 'one')"),
        ("min_platform_version", 5, 'min_platform_version must be a version number like "0.25.0" (got 5)'),
    ],
)
def test_a_python_driver_s_wrong_field_is_named_once(
    tmp_path: Path, field: str, value: Any, sentence: str,
) -> None:
    """The place a message is about is recorded with it, so a sentence that
    does not open with the field's name counts as naming it."""
    _write_manufacturers(tmp_path)
    _write_python_driver(tmp_path, info_overrides={field: value})

    rc, _, err = _run(tmp_path, "--check")

    assert rc == 1
    assert [ln for ln in err.splitlines() if ln.startswith("  - ")] == [
        f"  - projectors/test_driver.py: {sentence}"
    ]


def test_the_catalog_s_own_rule_is_still_said_beside_the_platform_s(tmp_path: Path) -> None:
    """Two facts about one driver are two lines: only a repeat is dropped."""
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path, overrides={"deprecated": "yes"})

    rc, _, err = _run(tmp_path, "--check")

    assert rc == 1
    assert "deprecated drivers must set replacement_id" in err
    assert "deprecated: must be a boolean" in err


def test_a_gated_field_with_no_declaration_is_rejected(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path, overrides={"web_ui": True})

    rc, _, err = _run(tmp_path, "--check")

    assert rc == 1
    assert "min_platform_version is not declared" in err, err
    assert "0.24.0" in err, err


def test_a_sufficient_declaration_passes(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(
        tmp_path,
        overrides={"web_ui": True, "min_platform_version": "0.24.0"},
    )

    rc, _, err = _run(tmp_path)

    assert rc == 0, err


def test_a_driver_using_nothing_gated_needs_no_declaration(
    tmp_path: Path,
) -> None:
    """The rule must not turn into "every driver declares a version"."""
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)

    rc, _, err = _run(tmp_path)

    assert rc == 0, err
    assert "min_platform_version" not in err, err


def test_a_python_driver_is_held_to_the_same_floor(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_python_driver(
        tmp_path,
        info_overrides={
            "min_platform_version": "0.36.0",
            "state_variables": {"level": {"type": "number", "label": "Level", "scale": 0.1}},
        },
    )

    rc, _, err = _run(tmp_path, "--check")

    assert rc == 1
    assert "min_platform_version" in err and "0.37.0" in err, err


def test_a_python_driver_declaring_a_release_it_cannot_load_on_is_refused(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_python_driver(tmp_path, info_overrides={"min_platform_version": "0.24.0"})

    rc, _, err = _run(tmp_path, "--check")

    assert rc == 1
    assert 'a Python driver loads only on platform 0.25.0 or later. Raise it to "0.25.0"' in err, err


def test_a_serial_setting_older_releases_misread_is_refused_below_their_floor(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_python_driver(
        tmp_path,
        info_overrides={
            "transport": "serial",
            "min_platform_version": "0.40.0",
            "default_config": {"port": "", "parity": "Even"},
        },
    )

    rc, _, err = _run(tmp_path, "--check")

    assert rc == 1
    assert 'can\'t read default_config.parity written "Even". Write it "E"' in err, err


# --- simulated, worked out from the files -----------------------------------


def _write_simulator(root: Path, name: str, body: str, category: str = "projectors") -> Path:
    path = root / category / f"{name}_sim.py"
    path.write_text(
        "from openavc.simulator.tcp_simulator import TCPSimulator\n" + body,
        encoding="utf-8",
    )
    return path


def _sim_class(name: str, driver_id: str = "test_py_driver") -> str:
    return (
        f"class {name}(TCPSimulator):\n"
        f'    SIMULATOR_INFO = {{"driver_id": "{driver_id}", "name": "Test", "initial_state": {{}}}}\n'
    )


def test_a_python_driver_with_its_simulator_is_simulated_without_saying_so(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_python_driver(tmp_path)
    _write_simulator(tmp_path, "test_driver", _sim_class("TestSimulator"))
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    assert _entry_by_id(tmp_path, "test_py_driver")["simulated"] is True


def test_a_python_driver_saying_simulated_with_no_simulator_is_not(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_python_driver(tmp_path, info_overrides={"simulated": True})
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    assert "simulated" not in _entry_by_id(tmp_path, "test_py_driver")


def test_a_simulator_naming_another_driver_does_not_simulate_this_one(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_python_driver(tmp_path)
    _write_simulator(tmp_path, "test_driver", _sim_class("TestSimulator", "acme_other"))
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    assert "simulated" not in _entry_by_id(tmp_path, "test_py_driver")


def test_a_yaml_driver_is_simulated_without_saying_so(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    assert _entry_by_id(tmp_path, "test_driver")["simulated"] is True


def test_a_simulator_class_under_a_second_name_passes(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_python_driver(tmp_path)
    _write_simulator(
        tmp_path, "test_driver", _sim_class("TestSimulator") + "SIMULATOR_CLASS = TestSimulator\n",
    )
    rc, _, err = _run(tmp_path)
    assert rc == 0, err
    assert _entry_by_id(tmp_path, "test_py_driver")["simulated"] is True


def test_two_simulator_classes_naming_one_driver_id_are_refused(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_python_driver(tmp_path)
    _write_simulator(tmp_path, "test_driver", _sim_class("AlphaSimulator") + _sim_class("ZetaSimulator"))
    rc, _, err = _run(tmp_path)
    assert rc == 1
    assert (
        "projectors/test_driver_sim.py: AlphaSimulator and ZetaSimulator each name "
        "driver id 'test_py_driver' in SIMULATOR_INFO"
    ) in err


def test_two_simulator_files_naming_one_driver_id_are_refused(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_python_driver(tmp_path)
    _write_simulator(tmp_path, "test_driver", _sim_class("TestSimulator"))
    _write_python_driver(
        tmp_path, filename="other_driver.py", info_overrides={"id": "other_driver"},
    )
    _write_simulator(tmp_path, "other_driver", _sim_class("OtherSimulator"))
    rc, _, err = _run(tmp_path)
    assert rc == 1
    assert (
        "OtherSimulator in projectors/other_driver_sim.py and TestSimulator in "
        "projectors/test_driver_sim.py each name driver id 'test_py_driver'"
    ) in err


def test_a_simulator_whose_driver_id_is_built_in_code_is_refused(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_python_driver(tmp_path)
    _write_simulator(
        tmp_path, "test_driver",
        'ID = "test_py_driver"\n'
        "class TestSimulator(TCPSimulator):\n"
        '    SIMULATOR_INFO = {"driver_id": ID, "name": "Test", "initial_state": {}}\n',
    )
    rc, _, err = _run(tmp_path)
    assert rc == 1
    assert (
        "projectors/test_driver_sim.py: SIMULATOR_INFO's driver_id is built in code, "
        "so the catalog cannot tell which driver it simulates"
    ) in err


# --- where a driver file sits ------------------------------------------------


def _outside_message(rel: str, folder: str, category: str) -> str:
    return (
        f"{rel}: this driver is not in one of the ten category folders, so it is "
        f"left out of the catalog. Move it to {folder}/, the folder for its "
        f"category '{category}'."
    )


def test_a_driver_outside_the_ten_folders_is_refused_naming_its_folder(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    _write_yaml_driver(
        tmp_path, category="projectors/epson", filename="nested.avcdriver",
        overrides={"id": "nested", "category": "projector"},
    )
    _write_python_driver(
        tmp_path, category="misc", filename="stray.py", info_overrides={"id": "stray"},
    )
    rc, _, err = _run(tmp_path)
    assert rc == 1
    assert _outside_message("projectors/epson/nested.avcdriver", "projectors", "projector") in err
    assert _outside_message("misc/stray.py", "projectors", "projector") in err


def test_a_driver_in_the_catalog_s_output_folders_or_the_root_is_refused(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    _write_yaml_driver(
        tmp_path, category="devices", filename="shard_like.avcdriver",
        overrides={"id": "shard_like", "category": "camera"},
    )
    (tmp_path / "at_root.avcdriver").write_text(
        'id: "at_root"\ncategory: "display"\n', encoding="utf-8",
    )
    rc, _, err = _run(tmp_path)
    assert rc == 1
    assert _outside_message("devices/shard_like.avcdriver", "cameras", "camera") in err
    assert _outside_message("at_root.avcdriver", "displays", "display") in err


def test_a_stray_driver_whose_category_names_no_folder_is_refused_naming_all_ten(
    tmp_path: Path,
) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    extras = tmp_path / "extras"
    extras.mkdir()
    (extras / "unknown.avcdriver").write_text('id: "unknown"\ncategory: "misc"\n', encoding="utf-8")
    (extras / "broken.avcdriver").write_text("id: [unclosed\n", encoding="utf-8")
    rc, _, err = _run(tmp_path)
    assert rc == 1
    for rel in ("extras/unknown.avcdriver", "extras/broken.avcdriver"):
        assert (
            f"{rel}: this driver is not in one of the ten category folders, so it is "
            "left out of the catalog. Move it to the folder for its category: audio/, "
            "cameras/, displays/, lighting/, power/, projectors/, streaming/, "
            "switchers/, utility/ or video/."
        ) in err


def test_the_repo_s_own_tests_scripts_and_hidden_folders_hold_no_drivers(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    _write_python_driver(
        tmp_path, category="tests/fixtures", filename="fixture.py", info_overrides={"id": "fixture"},
    )
    _write_python_driver(
        tmp_path, category="scripts/_vendor", filename="vendored.py", info_overrides={"id": "vendored"},
    )
    _write_yaml_driver(
        tmp_path, category=".venv/lib", filename="hidden.avcdriver", overrides={"id": "hidden"},
    )
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "helper.py").write_text("print('not a driver')\n", encoding="utf-8")
    rc, _, err = _run(tmp_path)
    assert rc == 0, err


def test_a_helper_with_no_driver_info_does_not_stop_the_build(tmp_path: Path) -> None:
    """It is no driver, so it is left out by name and the drivers beside it build."""
    _write_manufacturers(tmp_path)
    _write_python_driver(tmp_path)
    helper = tmp_path / "projectors" / "frames.py"
    helper.write_text("# DRIVER_INFO lives in the driver\ndef frame(): ...\n", encoding="utf-8")
    (tmp_path / "projectors" / "_private.py").write_text("def frame(): ...\n", encoding="utf-8")
    rc, out, err = _run(tmp_path)
    assert rc == 0, err
    assert "1 .py file(s) declare no DRIVER_INFO" in out
    assert "projectors/frames.py" in out
    index = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
    assert [d["file"] for d in index["drivers"]] == ["projectors/test_driver.py"]


def test_a_file_with_a_syntax_error_is_not_taken_for_a_helper(tmp_path: Path) -> None:
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    (tmp_path / "audio" / "half_written.py").write_text("class Half(:\n", encoding="utf-8")
    rc, _, err = _run(tmp_path)
    assert rc == 1
    assert "half_written.py has a syntax error" in err


@pytest.mark.parametrize("filename", ["_acme_widget.py", "acme_widget_sim.py", "acme_widget_discovery.py"])
def test_a_driver_under_a_name_the_platform_does_not_load_is_refused(tmp_path: Path, filename: str) -> None:
    """The platform passes the file over, so publishing it offers a driver no
    server can install."""
    _write_manufacturers(tmp_path)
    _write_yaml_driver(tmp_path)
    _write_python_driver(tmp_path, filename=filename, info_overrides={"id": filename[:-3]})
    rc, _, err = _run(tmp_path)
    assert rc == 1
    assert f"projectors/{filename}: this file declares a DRIVER_INFO, but OpenAVC does not load" in err


def test_the_catalog_s_file_rule_loads_by_path_with_nothing_on_sys_path() -> None:
    """The platform's own tests read it that way, from another repository."""
    import subprocess

    code = (
        "import importlib.util, pathlib, sys\n"
        "spec = importlib.util.spec_from_file_location('by_path', sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "P = pathlib.Path\n"
        "print([module.is_driver_file(P(n)) for n in"
        " ('a.py', 'a.avcdriver', '_a.py', 'a_sim.py', 'a_discovery.py', 'a.txt')])\n"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-c", code, str(SCRIPT_DIR / "catalog_files.py")],
        capture_output=True, text=True, check=True,
    )
    assert done.stdout.strip() == "[True, True, False, False, False, False]"


@pytest.mark.parametrize("declared", ["../../outside_discovery.py", "../cameras/x_discovery.py", "/tmp/x_discovery.py"])
@pytest.mark.parametrize("form", ["path", "mapping"])
def test_a_discovery_file_in_another_folder_is_refused_naming_what_to_write(
    tmp_path: Path, declared: str, form: str,
) -> None:
    """The platform refuses the driver for it, wherever the path leads."""
    root = tmp_path / "catalog"
    root.mkdir()
    _write_manufacturers(root)
    (tmp_path / "outside_discovery.py").write_text("", encoding="utf-8")
    (root / "cameras").mkdir()
    (root / "cameras" / "x_discovery.py").write_text("", encoding="utf-8")
    python = declared if form == "path" else {"file": declared}
    _write_yaml_driver(root, overrides={"discovery": {"python": python, "port_open": [5000]}})
    rc, _, err = _run(root)
    assert rc == 1
    name = Path(declared).name
    said = [line for line in err.splitlines() if line.startswith("  - ")]
    assert len(said) == 1, err
    assert f"The discovery file {declared!r} (discovery.python.file) is in another folder." in said[0]
    assert f"write {name!r} and put the file there" in said[0]


def test_every_contract_category_has_exactly_one_folder() -> None:
    import catalog_files
    from _vendor.spec import CATEGORIES

    assert set(catalog_files.CATEGORY_FOLDERS) == set(CATEGORIES)
    assert len(set(catalog_files.CATEGORY_FOLDERS.values())) == len(CATEGORIES)
    assert catalog_files.DRIVER_DIRS == tuple(sorted(catalog_files.CATEGORY_FOLDERS.values()))
    assert build_index.DRIVER_DIRS == catalog_files.DRIVER_DIRS


def test_the_catalog_s_files_are_the_top_level_of_the_ten_folders(tmp_path: Path) -> None:
    import catalog_files

    yaml_driver = _write_yaml_driver(tmp_path)
    py_driver = _write_python_driver(tmp_path)
    sim = _write_simulator(tmp_path, "test_driver", _sim_class("TestSimulator"))
    probe = tmp_path / "projectors" / "test_driver_discovery.py"
    probe.write_text("", encoding="utf-8")
    (tmp_path / "projectors" / "sub").mkdir()
    _write_yaml_driver(tmp_path, category="projectors/sub", filename="nested.avcdriver")
    (tmp_path / "audio" / "notes.txt").write_text("", encoding="utf-8")

    assert catalog_files.driver_files(tmp_path) == [yaml_driver, py_driver]
    assert catalog_files.simulator_files(tmp_path) == [sim]
    assert catalog_files.category_files(tmp_path) == [
        tmp_path / "audio" / "notes.txt", yaml_driver, py_driver, probe, sim,
    ]
    assert [p.name for p, _ in build_index.collect_drivers(tmp_path)] == [
        "test_driver.avcdriver", "test_driver.py",
    ]

@pytest.mark.parametrize("note", [
    "Recovery after a long outage not yet tried.",
    "We still need to test the serial port.",
    "Internal note: run this tomorrow.",
    "Test\nchecklist: collect more data.",
    "Not yet run against a receiver.",
    "See /Users/example/bench/run.txt",
    "TODO: get hardware",
    "Follow up on issue #1234.",
    "Physical qualification pending.",
    "Hardware verification is pending.",
    "Awaiting field testing.",
])
def test_catalog_rejects_private_work_notes(note):
    with pytest.raises(ValueError, match="Model notes are public"):
        build_index.CompatibleModelsEntry(
            manufacturer="Example", models=["A"], confidence="partial", notes=note
        )


@pytest.mark.parametrize("note", [
    "Tested on firmware 2.04 for routing. RS-232 remains unverified.",
    "Choose an overnight schedule on the device.",
    "The status reports pending uploads.",
    "Use Wireless Workbench to set the IP address.",
    "The hardware does not support microphone gain.",
])
def test_model_notes_can_state_actual_limits(note):
    entry = build_index.CompatibleModelsEntry(
        manufacturer="Example", models=["A"], confidence="partial", notes=note
    )
    assert entry.notes == note

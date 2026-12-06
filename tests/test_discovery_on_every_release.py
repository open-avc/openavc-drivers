"""Each driver's discovery block on every OpenAVC release the catalog offers it to.

``scripts/discovery_by_release.py`` reads each release's own discovery reader
and probe-reply matcher out of an OpenAVC checkout's release tags, and judges
every driver on every release from its ``min_platform_version`` on. What a
verdict means for a driver is checked here without a checkout; that the reader
it runs is the release's own, and that the catalog passes, need one with its
tags (CI's platform job clones it whole; a ``--depth`` clone has none).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from discovery_by_release import (  # noqa: E402
    Driver,
    catalog_drivers,
    check,
    driver_errors,
    read_on_release,
    release_tags,
    require_reader,
    run_reader,
)

from _platform_probe import platform_required, platform_root  # noqa: E402


def _driver(tier: str = "yaml", floor: str | None = "0.9.0", capture: str | None = None) -> Driver:
    return Driver(
        file=f"cameras/acme_widget.{'avcdriver' if tier == 'yaml' else 'py'}",
        driver_id="acme_widget", tier=tier, floor=floor, definition={}, capture=capture,
    )


_READS = {"outcome": "reads"}
_SKIPS = {"outcome": "skips"}
_NONE = {"outcome": "none"}


def _refuses(said: str = "acme_widget: discovery.tcp_probe has unknown keys: ['tls']") -> dict:
    return {"outcome": "refuses", "said": said}


# --- What a release's verdict means ---------------------------------------------


def test_a_yaml_driver_refused_by_a_run_of_releases_is_named_once() -> None:
    verdicts = [
        ("0.9.0", _NONE), ("0.11.0", _refuses()), ("0.12.0", _refuses()),
        ("0.14.0", _refuses()), ("0.15.0", _READS), ("0.40.0", _READS),
    ]
    assert driver_errors(_driver(), verdicts) == [
        "cameras/acme_widget.avcdriver: on OpenAVC 0.11.0 to 0.14.0, the platform refuses "
        "the whole driver over its discovery block (\"acme_widget: discovery.tcp_probe has "
        "unknown keys: ['tls']\"), and the catalog offers the driver from 0.9.0 "
        '(min_platform_version). Raise min_platform_version to "0.15.0".'
    ]


def test_a_refusal_a_stamp_can_end_names_the_stamp() -> None:
    verdicts = [("0.25.0", _refuses("no then")), ("0.32.0", _READS)]
    assert driver_errors(_driver(floor="0.25.0"), verdicts)[0].endswith(
        'Add requires: "0.32.0" to the discovery block, or raise min_platform_version to "0.32.0".'
    )


def test_a_refusal_no_tagged_release_ends_asks_for_the_release_that_reads_it() -> None:
    assert driver_errors(_driver(floor="0.40.0"), [("0.40.0", _refuses("new"))])[0].endswith(
        "Raise min_platform_version to the release that reads the block."
    )


def test_a_python_driver_runs_without_its_hints_where_no_stamp_is_read() -> None:
    verdicts = [("0.20.0", _refuses("unknown keys: ['requires']")), ("0.23.0", _SKIPS)]
    assert driver_errors(_driver("python", "0.20.0"), verdicts) == []


def test_a_python_driver_whose_hints_drop_where_a_stamp_is_read_is_named() -> None:
    verdicts = [("0.25.0", _refuses("no then")), ("0.32.0", _READS)]
    assert driver_errors(_driver("python", "0.25.0"), verdicts) == [
        'cameras/acme_widget.py: on OpenAVC 0.25.0, the platform reads none of the discovery '
        'block ("no then") and runs the driver without its discovery hints, and the catalog '
        'offers the driver from 0.25.0 (min_platform_version). Add requires: "0.32.0" to the '
        'discovery block, or raise min_platform_version to "0.32.0".'
    ]


@pytest.mark.parametrize("verdict", [_READS, _SKIPS, _NONE, {"outcome": "reads", "replies": {"tcp_probe": []}}])
def test_a_block_read_skipped_or_never_read_is_fine(verdict: dict) -> None:
    assert driver_errors(_driver(), [("0.25.0", verdict)]) == []


def test_a_capture_a_release_does_not_match_is_named() -> None:
    capture = "tests/fixtures/discovery/acme_widget.txt"
    missed = {"outcome": "reads", "replies": {"tcp_probe": ["does not match"]}}
    verdicts = [("0.25.0", missed), ("0.26.0", missed), ("0.27.0", _READS)]
    assert driver_errors(_driver(floor="0.25.0", capture=capture), verdicts) == [
        "cameras/acme_widget.avcdriver: on OpenAVC 0.25.0 to 0.26.0, the tcp_probe does not "
        "match (captured reply: tests/fixtures/discovery/acme_widget.txt), and the catalog "
        "offers the driver from 0.25.0 (min_platform_version). Write the probe so those "
        'releases read the reply too, or add requires: "0.27.0" so those releases skip the block.'
    ]


def test_releases_apart_are_named_apart() -> None:
    verdicts = [("0.11.0", _refuses()), ("0.12.0", _READS), ("0.13.0", _refuses())]
    assert len(driver_errors(_driver(), verdicts)) == 2


def test_a_driver_with_no_floor_is_offered_every_release() -> None:
    driver = _driver(floor=None)
    assert driver.offered("0.1.0-beta.1")
    assert "to every release (no min_platform_version)" in driver_errors(
        driver, [("0.11.0", _refuses()), ("0.15.0", _READS)]
    )[0]


def test_a_release_candidate_is_offered_only_from_its_release_s_floor() -> None:
    assert not _driver(floor="0.33.0").offered("0.33.0-rc1")
    assert _driver(floor="0.32.0").offered("0.33.0-rc1")


@pytest.mark.parametrize(("release", "reader", "matcher"), [
    ("0.10.3", False, False), ("0.11.0", True, True), ("0.41.0", True, True),
])
def test_a_release_is_judged_by_the_reader_and_matcher_it_has(release: str, reader: bool, matcher: bool) -> None:
    require_reader(release, reader=reader, matcher=matcher)


@pytest.mark.parametrize(("reader", "matcher", "missing"), [
    (False, False, "discovery reader"), (True, False, "probe-reply matcher"),
])
def test_a_release_whose_reader_is_not_found_stops_the_check(reader: bool, matcher: bool, missing: str) -> None:
    """From the block's first reader on, a reader or matcher not found where
    release_reader looks would pass every driver on that release unjudged."""
    with pytest.raises(RuntimeError, match=f"OpenAVC 0.42.0 has no {missing} where"):
        require_reader("0.42.0", reader=reader, matcher=matcher)


# --- The releases' own readers (a checkout with its tags) -----------------------


@pytest.fixture(scope="module")
def checkout() -> Path:
    root = platform_root()
    if root is None or not release_tags(root):
        if platform_required():
            pytest.fail(
                "OPENAVC_REQUIRE_PLATFORM is set but no OpenAVC checkout with its release "
                "tags was found; a clone made with --depth has none."
            )
        pytest.skip("no OpenAVC checkout with its release tags")
    return root


def _verdict(checkout: Path, release: str, discovery: dict, reply: bytes | None = None) -> dict[str, Any]:
    definition = {"id": "acme_widget", "manufacturer": "Acme", "discovery": discovery}
    return run_reader(checkout, release, [("acme_widget", definition, reply)])["acme_widget"]


_TLS = {"tcp_probe": {"port": 443, "tls": True, "send_ascii": "ID?", "expect": "ACME"}}


def test_each_release_reads_with_its_own_reader(checkout: Path) -> None:
    """A probe's tls is read from 0.15.0: the release before refuses it."""
    assert _verdict(checkout, "0.14.0", _TLS)["outcome"] == "refuses"
    assert "tls" in _verdict(checkout, "0.14.0", _TLS)["said"]
    assert _verdict(checkout, "0.15.0", _TLS) == {"outcome": "reads"}


def test_a_stamp_is_refused_then_skipped_then_read_past(checkout: Path) -> None:
    stamped = {
        "requires": "0.32.0",
        "tcp_probe": {"port": 23, "send_ascii": "ID?", "expect": "ACME",
                      "then": {"send_ascii": "BIG?", "expect_silence": True}},
    }
    assert _verdict(checkout, "0.22.0", stamped)["outcome"] == "refuses"
    assert _verdict(checkout, "0.23.0", stamped) == {"outcome": "skips"}
    assert _verdict(checkout, "0.32.0", stamped) == {"outcome": "reads"}


def test_a_release_before_the_first_reader_reads_no_block(checkout: Path) -> None:
    assert _verdict(checkout, "0.10.3", _TLS) == {"outcome": "none"}


@pytest.mark.parametrize("release", ["0.11.0", "0.41.0"])
def test_each_release_matches_a_capture_with_its_own_matcher(checkout: Path, release: str) -> None:
    probe = {"tcp_probe": {
        "port": 23, "send_ascii": "ID?", "expect": "ACME",
        "extract": {"model": {"regex": "MODEL=(\\w+)", "group": 1}},
    }}
    hit = _verdict(checkout, release, probe, b"ACME MODEL=W100\r\n")
    assert hit == {"outcome": "reads", "replies": {"tcp_probe": []}}
    unpulled = _verdict(checkout, release, probe, b"ACME\r\n")
    assert unpulled["replies"] == {"tcp_probe": ["pulls no 'model'"]}
    missed = _verdict(checkout, release, probe, b"OTHER\r\n")
    assert missed["replies"] == {"tcp_probe": ["does not match"]}


def test_every_catalog_driver_reads_on_every_release_it_is_offered_to(checkout: Path) -> None:
    errors = check(checkout, catalog_drivers(), release_tags(checkout))
    assert not errors, "\n".join(errors)



def test_the_catalog_run_judges_blocks_and_captures(checkout: Path) -> None:
    """Guards the run above against passing on nothing: the newest release
    reads blocks, and replays the captures it reads."""
    drivers = catalog_drivers()
    newest = release_tags(checkout)[-1]
    offered = [d for d in drivers if d.offered(newest)]
    verdicts = read_on_release(checkout, newest, offered)
    assert sum(v["outcome"] == "reads" for v in verdicts.values()) > len(offered) // 2
    assert any(v.get("replies") for v in verdicts.values())

#!/usr/bin/env python3
"""Each driver's discovery block, judged by every OpenAVC release the catalog offers it to.

The catalog offers a driver to every release from its ``min_platform_version``
on, and the copy a release installs is the driver file. The build's discovery
checks (``catalog_discovery``) ask the platform's contract which release first
reads each part of a block; this asks the releases themselves. It reads each
release's own discovery reader and probe-reply matcher out of an OpenAVC
checkout's release tags (``release_reader``), runs every driver's block through
each release it is offered to, and replays each probe capture under
``tests/fixtures/discovery/`` through each release that reads the probe.

What a release does with the block decides it:

* it reads the block, or skips it by its ``requires:`` stamp: fine;
* its reader refuses the block: a YAML loader refuses the whole driver over it,
  so that fails. A Python driver runs without its discovery hints: that fails
  from the first release that reads ``requires:``, where a stamp skips the block
  instead, and is how a release before it treats a Python driver that carries
  the stamp (``discovery_release.discovery_stamp_errors`` asks the same);
* where it reads a probe the driver has a capture for, its matcher hits the
  capture and each extract rule pulls a value.

A release with no discovery reader (before 0.11.0) reads no block and refuses
none.

Usage:
  python scripts/discovery_by_release.py [--openavc PATH]
      Judge every driver against the release tags of an OpenAVC checkout
      (default: $OPENAVC_PLATFORM_ROOT, else the sibling ../openavc). A clone
      made with --depth has no tags: clone it whole. Exits 1 naming each
      driver a release mishandles, 2 when the checkout has no release tags.
"""

from __future__ import annotations

import argparse
import json
import os
import pickle
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from _vendor.spec import DEFS  # noqa: E402
from _vendor.version_rule import read_version  # noqa: E402
from build_index import collect_drivers  # noqa: E402

REPO_ROOT = _SCRIPTS_DIR.parent
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "discovery"
READER = _SCRIPTS_DIR / "release_reader.py"

# The first release that reads ``requires:``: from it a stamp skips the block,
# so a Python driver whose hints a release drops over an error is unstamped.
REQUIRES_READ_FROM: str = DEFS["discoveryBlock"]["fields"]["requires"]["discovery_since"]

# The first release whose discovery reader read a block. From it on, every
# release has a reader and a probe-reply matcher, and one release_reader does
# not find would pass every driver on that release unjudged.
BLOCK_READ_FROM: str = DEFS["discoveryBlock"]["discovery_since"]


@dataclass(frozen=True)
class Driver:
    """One catalog driver with a ``discovery:`` block, as a release installs it."""

    file: str
    driver_id: str
    tier: str
    floor: str | None
    definition: dict[str, Any] = field(compare=False)
    capture: str | None = None

    def offered(self, release: str) -> bool:
        """Whether the catalog offers this driver to ``release``."""
        if self.floor is None:
            return True
        floor = read_version(self.floor)
        return floor is None or read_version(release) >= floor


def release_tags(checkout: Path) -> list[str]:
    """Every release the checkout tags (``v<version>``), oldest first, as versions."""
    listed = subprocess.run(
        ["git", "-C", str(checkout), "tag", "--list", "v*"],
        capture_output=True, text=True, check=False,
    )
    versions = [tag.removeprefix("v") for tag in listed.stdout.split()]
    return sorted((v for v in versions if read_version(v) is not None), key=read_version)


def catalog_drivers(repo_root: Path = REPO_ROOT) -> list[Driver]:
    """Every driver file with a ``discovery:`` block, read as the build reads it."""
    drivers = []
    for path, raw in collect_drivers(repo_root):
        if not isinstance(raw.get("discovery"), dict) or not raw.get("id"):
            continue
        floor = raw.get("min_platform_version")
        drivers.append(Driver(
            file=path.relative_to(repo_root).as_posix(),
            driver_id=raw["id"],
            tier="yaml" if path.suffix == ".avcdriver" else "python",
            floor=floor if isinstance(floor, str) and floor else None,
            definition=raw,
            capture=_capture_for(raw["id"]),
        ))
    return drivers


def _capture_for(driver_id: str) -> str | None:
    for suffix in (".bin", ".txt"):
        candidate = FIXTURE_DIR / f"{driver_id}{suffix}"
        if candidate.is_file():
            return candidate.relative_to(REPO_ROOT).as_posix()
    return None


def read_on_release(checkout: Path, release: str, drivers: list[Driver]) -> dict[str, dict[str, Any]]:
    """Each driver's verdict from ``release``'s own reader (``release_reader``)."""
    return run_reader(checkout, release, [
        (d.driver_id, d.definition, (REPO_ROOT / d.capture).read_bytes() if d.capture else None)
        for d in drivers
    ])


def run_reader(
    checkout: Path, release: str, sent: list[tuple[str, dict[str, Any], bytes | None]],
) -> dict[str, dict[str, Any]]:
    """``release_reader``'s verdicts on ``(driver_id, definition, captured reply)``."""
    child = subprocess.run(
        [sys.executable, "-I", str(READER), str(checkout), f"v{release}"],
        input=pickle.dumps(sent), capture_output=True, check=False,
    )
    if child.returncode != 0:
        raise RuntimeError(
            f"OpenAVC {release}'s discovery reader could not be run:\n"
            + child.stderr.decode(errors="replace")[-2000:]
        )
    found = json.loads(child.stdout)
    require_reader(release, reader=found["reader"], matcher=found["matcher"])
    return found["verdicts"]


def require_reader(release: str, *, reader: bool, matcher: bool) -> None:
    """Stop on a release from the block's first reader on whose discovery
    reader or probe-reply matcher ``release_reader`` did not find."""
    if read_version(release) < read_version(BLOCK_READ_FROM):
        return
    missing = None if reader else "discovery reader"
    missing = missing or (None if matcher else "probe-reply matcher")
    if missing:
        raise RuntimeError(
            f"OpenAVC {release} has no {missing} where scripts/release_reader.py looks "
            "for one. Teach release_reader where that release keeps it."
        )


def verdicts_by_release(
    checkout: Path, drivers: list[Driver], releases: list[str],
) -> dict[str, dict[str, dict[str, Any]]]:
    """``{release: {driver_id: verdict}}`` for each driver on each release it is offered to."""
    jobs = {r: [d for d in drivers if d.offered(r)] for r in releases}
    jobs = {r: offered for r, offered in jobs.items() if offered}
    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 1)) as pool:
        read = {r: pool.submit(read_on_release, checkout, r, offered) for r, offered in jobs.items()}
        return {r: future.result() for r, future in read.items()}


# --- What a release's verdict means for the driver --------------------------------


def problem(driver: Driver, release: str, verdict: dict[str, Any]) -> tuple[str, str] | None:
    """``(kind, words)`` for what ``release`` gets wrong with the driver, or None.

    ``kind`` is "refuses" or "reply", and groups the releases one sentence
    names; ``words`` says it, from the first release of the group."""
    if verdict.get("outcome") == "refuses":
        return _refusal(driver, release, verdict.get("said"))
    return _reply_problem(driver, verdict.get("replies") or {})


def _refusal(driver: Driver, release: str, said: Any) -> tuple[str, str] | None:
    """A YAML loader refuses the whole driver. A Python driver runs without
    its hints, which only a release that reads ``requires:`` could have
    skipped cleanly."""
    if driver.tier == "yaml":
        return "refuses", f'the platform refuses the whole driver over its discovery block ("{said}")'
    if read_version(release) < read_version(REQUIRES_READ_FROM):
        return None
    return "refuses", (
        f'the platform reads none of the discovery block ("{said}") and runs the '
        "driver without its discovery hints"
    )


def _reply_problem(driver: Driver, replies: dict[str, list[str]]) -> tuple[str, str] | None:
    """The first probe whose capture a release does not read in full."""
    missed = [(kind, problems) for kind, problems in sorted(replies.items()) if problems]
    if not missed:
        return None
    kind, problems = missed[0]
    return "reply", f"the {kind} {' and '.join(problems)} (captured reply: {driver.capture})"


@dataclass
class _Run:
    """Consecutive offered releases that get a driver wrong the same way."""

    kind: str
    words: str
    releases: list[str]


def driver_errors(driver: Driver, verdicts: list[tuple[str, dict[str, Any]]]) -> list[str]:
    """One sentence per run of offered releases that get the driver wrong.

    ``verdicts`` is ``(release, verdict)`` for each release the driver is offered
    to, oldest first."""
    order = [release for release, _ in verdicts]
    runs: list[_Run] = []
    for at, (release, verdict) in enumerate(verdicts):
        found = problem(driver, release, verdict)
        if found is None:
            continue
        if _continues(runs, found[0], order[at - 1] if at else None):
            runs[-1].releases.append(release)
        else:
            runs.append(_Run(found[0], found[1], [release]))
    return [_sentence(driver, run, _after(order, run.releases[-1])) for run in runs]


def _continues(runs: list[_Run], kind: str, previous: str | None) -> bool:
    """Whether a problem of ``kind`` after ``previous`` extends the last run."""
    if not runs:
        return False
    return runs[-1].kind == kind and runs[-1].releases[-1] == previous


def _after(order: list[str], release: str) -> str | None:
    at = order.index(release)
    return order[at + 1] if at + 1 < len(order) else None


def _sentence(driver: Driver, run: _Run, next_release: str | None) -> str:
    span = run.releases
    releases = span[0] if len(span) == 1 else f"{span[0]} to {span[-1]}"
    offered = (
        f"from {driver.floor} (min_platform_version)" if driver.floor
        else "to every release (no min_platform_version)"
    )
    remedy = _reply_remedy(next_release) if run.kind == "reply" else _refusal_remedy(next_release)
    return (
        f"{driver.file}: on OpenAVC {releases}, {run.words}, and the catalog offers the "
        f"driver {offered}. {remedy}"
    )


def _refusal_remedy(next_release: str | None) -> str:
    if next_release is None:
        return "Raise min_platform_version to the release that reads the block."
    if read_version(next_release) >= read_version(REQUIRES_READ_FROM):
        return (
            f'Add requires: "{next_release}" to the discovery block, or raise '
            f'min_platform_version to "{next_release}".'
        )
    return f'Raise min_platform_version to "{next_release}".'


def _reply_remedy(next_release: str | None) -> str:
    if next_release is None:
        return "Write the probe so it reads the reply."
    if read_version(next_release) >= read_version(REQUIRES_READ_FROM):
        keep_out = f'add requires: "{next_release}" so those releases skip the block'
    else:
        keep_out = f'raise min_platform_version to "{next_release}"'
    return f"Write the probe so those releases read the reply too, or {keep_out}."


def check(checkout: Path, drivers: list[Driver], releases: list[str]) -> list[str]:
    """Every sentence for every driver, judged on every release it is offered to."""
    read = verdicts_by_release(checkout, drivers, releases)
    errors: list[str] = []
    for driver in drivers:
        verdicts = [(r, read[r][driver.driver_id]) for r in releases if driver.offered(r)]
        errors.extend(driver_errors(driver, verdicts))
    return errors


def default_checkout() -> Path:
    configured = os.environ.get("OPENAVC_PLATFORM_ROOT", "").strip()
    return Path(configured) if configured else REPO_ROOT.parent / "openavc"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--openavc", type=Path, default=None, help="an OpenAVC git checkout with its release tags")
    args = parser.parse_args(argv)
    checkout = args.openavc or default_checkout()
    releases = release_tags(checkout)
    if not releases:
        print(
            f"{checkout} has no OpenAVC release tags. Clone https://github.com/open-avc/openavc "
            "without --depth, or fetch its tags, and run this again.",
            file=sys.stderr,
        )
        return 2
    drivers = catalog_drivers()
    errors = check(checkout, drivers, releases)
    for error in errors:
        print(error)
    unreleased = [d.file for d in drivers if not any(d.offered(r) for r in releases)]
    if unreleased:
        print(
            f"Note: {len(unreleased)} driver(s) need a release newer than {releases[-1]}, so "
            f"no tagged release judges them; the catalog build reads them: {', '.join(unreleased)}."
        )
    print(
        f"Judged {len(drivers) - len(unreleased)} discovery block(s) on the OpenAVC releases "
        f"they are offered to, of {releases[0]} to {releases[-1]}: {len(errors)} problem(s)."
    )
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())

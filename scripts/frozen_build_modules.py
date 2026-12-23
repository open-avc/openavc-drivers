"""What a released OpenAVC frozen build holds: every module a driver can import there.

The Windows installer and the macOS app run a PyInstaller bundle, which holds
only the modules its build collected, so a driver importing anything else
installs on Linux, Docker and the Pi and fails to load on those two. Every
release publishes what each of its bundles holds, beside the installers:
``openavc-<version>-windows-modules.txt``,
``openavc-<version>-macos-arm64-modules.txt`` and
``openavc-<version>-macos-x86_64-modules.txt``.

This writes the modules all three hold to
``tests/fixtures/frozen_builds/<version>.txt``, which
``tests/test_drivers_import_what_frozen_builds_ship.py`` holds every driver
to. Run it once per final release, on any computer::

    python scripts/frozen_build_modules.py 0.43.0

It downloads the three lists and the release's ``SHA256SUMS.txt`` and checks
each list against it; ``--from <folder>`` reads the four files from a folder
instead. The lists for 0.41.0 and 0.42.0 (the macOS app alone) and 0.42.1
(both apps, read by hand) are from before releases published theirs.
"""

from __future__ import annotations

import argparse
import hashlib
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = REPO_ROOT / "tests" / "fixtures" / "frozen_builds"
RELEASE_URL = "https://github.com/open-avc/openavc/releases/download/v{version}/{name}"
BUILDS = ("windows", "macos-arm64", "macos-x86_64")
CHECKSUMS = "SHA256SUMS.txt"


def list_names(version: str) -> list[str]:
    """The module lists a release publishes, one per frozen build."""
    return [f"openavc-{version}-{build}-modules.txt" for build in BUILDS]


def _fetch(version: str, name: str, folder: Path | None) -> bytes:
    if folder is not None:
        path = folder / name
        if not path.is_file():
            raise SystemExit(f"{path} is not there")
        return path.read_bytes()
    try:
        with urllib.request.urlopen(RELEASE_URL.format(version=version, name=name)) as response:
            return response.read()
    except OSError as exc:
        raise SystemExit(f"v{version} publishes no {name} ({exc}); a release before the lists were published needs reading by hand") from exc


def _listed_sums(text: str) -> dict[str, str]:
    """``sha256sum``'s lines: the hash, then the name (``*`` in binary mode)."""
    sums = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            sums[parts[1].lstrip("*")] = parts[0].lower()
    return sums


def release_lists(version: str, folder: Path | None = None) -> dict[str, set[str]]:
    """Each frozen build's module list for ``version``, by file name, each
    checked against the release's checksum list."""
    sums = _listed_sums(_fetch(version, CHECKSUMS, folder).decode("utf-8"))
    lists = {}
    for name in list_names(version):
        data = _fetch(version, name, folder)
        if sums.get(name) != hashlib.sha256(data).hexdigest():
            raise SystemExit(f"{name} does not match the release's {CHECKSUMS}")
        lists[name] = set(data.decode("utf-8").split())
    return lists


def held_by_all(lists: dict[str, set[str]]) -> set[str]:
    """The modules every build holds, saying which each of the others lacks."""
    every = set.intersection(*lists.values())
    for name, modules in lists.items():
        print(f"only {name} holds: {' '.join(sorted(modules - every)) or 'nothing more'}")
    return every


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("version", help="the final release, e.g. 0.43.0")
    parser.add_argument("--from", dest="folder", type=Path, help="a folder holding the release's lists and SHA256SUMS.txt")
    args = parser.parse_args()
    modules = held_by_all(release_lists(args.version, args.folder))
    out = OUT_DIR / f"{args.version}.txt"
    out.write_text("\n".join(sorted(modules)) + "\n", encoding="utf-8", newline="\n")
    print(f"{len(modules)} modules -> {out}")


if __name__ == "__main__":
    main()

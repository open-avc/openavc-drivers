"""What a released OpenAVC frozen build holds: every module a driver can import there.

The Windows installer and the macOS app run a PyInstaller bundle, which holds
only the modules its build collected. Up to 0.41.0 that was what the
platform's own code imports, so a driver importing any other part of a
platform package, or a standard-library module the platform never uses,
installed on Linux, Docker and the Pi and failed to load on those two.

This reads a release's macOS app (``openavc-<version>-macos-arm64.tar.gz`` from
the platform's GitHub release) and writes the modules it holds to
``tests/fixtures/frozen_builds/<version>.txt``, which
``tests/test_drivers_import_what_frozen_builds_ship.py`` holds every driver
to. Run it once per release, with PyInstaller installed; it reads the bundle's
archive, and nothing in the bundle runs::

    python scripts/frozen_build_modules.py 0.41.0
    python scripts/frozen_build_modules.py 0.41.0 --tarball <downloaded .tar.gz>

The Windows installer is built from the same spec, but its own archive is not
read here, so a module that only the Windows build lacks is not seen.
"""

from __future__ import annotations

import argparse
import tarfile
import tempfile
import urllib.request
import zipfile
from collections.abc import Iterable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = REPO_ROOT / "tests" / "fixtures" / "frozen_builds"
RELEASE_URL = (
    "https://github.com/open-avc/openavc/releases/download/"
    "v{version}/openavc-{version}-macos-arm64.tar.gz"
)
_SOURCE_SUFFIXES = (".py", ".pyc")
_COMPILED_SUFFIXES = (".so", ".pyd")


def _module_from_path(relative: Path) -> str | None:
    """The dotted module a file in the bundle's folder is, or None: a source
    or compiled module under importable folder names (``pkg/_ext.abi3.so`` is
    ``pkg._ext``); the standard library's compiled modules (``lib-dynload``)
    are top-level."""
    name = relative.name
    if not name.endswith(_SOURCE_SUFFIXES + _COMPILED_SUFFIXES):
        return None
    stem = name.split(".")[0]
    parts = list(relative.parent.parts)
    if "lib-dynload" in parts:
        parts = []
    if not all(part.isidentifier() for part in [*parts, stem]):
        return None
    return ".".join(parts) if stem == "__init__" else ".".join([*parts, stem])


def bundle_modules(server_dir: Path) -> set[str]:
    """Every module in a frozen server folder: the archives in its executable,
    the standard library's base zip, and the module files beside them."""
    from PyInstaller.archive.readers import CArchiveReader

    executable = server_dir / "openavc-server"
    archive = CArchiveReader(str(executable))
    # The bootstrap's own modules (struct, the importers) sit in the
    # executable's archive itself; everything else frozen is in its PYZ.
    modules = {name for name, entry in archive.toc.items() if entry[-1] in ("m", "M")}
    modules |= set(archive.open_embedded_archive("PYZ.pyz").toc)
    internal = server_dir / "_internal"
    with zipfile.ZipFile(internal / "base_library.zip") as base:
        modules |= _named(Path(entry) for entry in base.namelist())
    modules |= _named(path.relative_to(internal) for path in internal.rglob("*") if path.is_file())
    return modules


def _named(paths: Iterable[Path]) -> set[str]:
    """The modules among ``paths`` (``_module_from_path``)."""
    return {module for module in map(_module_from_path, paths) if module}


def _server_dir(unpacked: Path) -> Path:
    found = sorted(unpacked.rglob("Resources/server/openavc-server"))
    if not found:
        raise SystemExit(f"No frozen server in {unpacked}")
    return found[0].parent


def release_modules(version: str, tarball: Path | None) -> set[str]:
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        if tarball is None:
            tarball = work / "release.tar.gz"
            urllib.request.urlretrieve(RELEASE_URL.format(version=version), tarball)
        unpacked = work / "unpacked"
        with tarfile.open(tarball) as archive:
            archive.extractall(unpacked, filter="data")
        return bundle_modules(_server_dir(unpacked))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("version", help="the release, e.g. 0.41.0")
    parser.add_argument("--tarball", type=Path, help="an already downloaded macOS tarball")
    args = parser.parse_args()
    modules = release_modules(args.version, args.tarball)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"{args.version}.txt"
    out.write_text("\n".join(sorted(modules)) + "\n", encoding="utf-8")
    print(f"{len(modules)} modules -> {out.relative_to(REPO_ROOT)}")


if __name__ == "__main__":
    main()

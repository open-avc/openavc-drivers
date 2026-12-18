"""What a released OpenAVC frozen build holds: every module a driver can import there.

The Windows installer and the macOS app run a PyInstaller bundle, which holds
only the modules its build collected. Up to 0.41.0 that was what the
platform's own code imports, so a driver importing any other part of a
platform package, or a standard-library module the platform never uses,
installed on Linux, Docker and the Pi and failed to load on those two.

This writes the modules both builds of a release hold to
``tests/fixtures/frozen_builds/<version>.txt``, which
``tests/test_drivers_import_what_frozen_builds_ship.py`` holds every driver
to. The two builds come from one spec and still differ: PyInstaller collects
what each operating system's own code imports, so the macOS app holds
``plistlib`` and the Windows installer does not (a driver importing it
installed everywhere but Windows until the list read both). Run it once per
release, with PyInstaller installed; it reads each bundle's archive, and
nothing in a bundle runs.

On a Windows computer with the release installed, list what its app holds::

    python scripts/frozen_build_modules.py --windows-app "C:/Program Files/OpenAVC" --out windows-0.42.1.txt

Then, anywhere, read the release's macOS app
(``openavc-<version>-macos-arm64.tar.gz`` from the platform's GitHub release)
and keep what the Windows list holds too::

    python scripts/frozen_build_modules.py 0.42.1 --windows-modules windows-0.42.1.txt
    python scripts/frozen_build_modules.py 0.42.1 --windows-modules windows-0.42.1.txt --tarball <downloaded .tar.gz>

``--mac-only`` writes the macOS app's list alone, for a release whose Windows
app cannot be read; a module only the Windows build lacks is then not seen.
The lists for 0.41.0 and 0.42.0 are that kind.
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


def bundle_modules(server_dir: Path, executable: str = "openavc-server") -> set[str]:
    """Every module in a frozen server folder: the archives in its executable,
    the standard library's base zip, and the module files beside them."""
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(server_dir / executable))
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


def windows_app_modules(app_dir: Path) -> set[str]:
    """Every module an installed Windows app holds, read on Windows from its
    install folder: the same archives and files, and the modules compiled
    into its Python library, which are no file anywhere (``math``, ``zlib``)."""
    library = next((app_dir / "_internal").glob("python3[0-9]*.dll"))
    return bundle_modules(app_dir, "openavc-server.exe") | _compiled_in(library)


def _compiled_in(library: Path) -> set[str]:
    """The modules a Python library was built with: the names in its own table
    of them. The library is loaded to read that table, and nothing in it runs."""
    import ctypes

    class Entry(ctypes.Structure):
        _fields_ = [("name", ctypes.c_char_p), ("init", ctypes.c_void_p)]

    table = ctypes.POINTER(Entry).in_dll(ctypes.CDLL(str(library)), "PyImport_Inittab")
    names = set()
    index = 0
    while table[index].name:
        names.add(table[index].name.decode())
        index += 1
    return names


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


def _write(modules: set[str], out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(sorted(modules)) + "\n", encoding="utf-8")
    print(f"{len(modules)} modules -> {out}")


def _both_hold(mac: set[str], windows_list: Path | None) -> set[str]:
    """The macOS app's modules the Windows app holds too; all of them with no
    Windows list (``--mac-only``)."""
    if windows_list is None:
        print("macOS app only: a module only the Windows installer lacks is not seen")
        return mac
    windows = set(windows_list.read_text(encoding="utf-8").split())
    print(f"only the macOS app holds: {' '.join(sorted(mac - windows)) or 'nothing'}")
    return mac & windows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("version", nargs="?", help="the release, e.g. 0.42.1")
    parser.add_argument("--tarball", type=Path, help="an already downloaded macOS tarball")
    parser.add_argument("--windows-app", type=Path, help="on Windows: the installed app's folder, listed to --out")
    parser.add_argument("--out", type=Path, help="where --windows-app writes its list")
    parser.add_argument("--windows-modules", type=Path, help="the list --windows-app wrote for this release")
    parser.add_argument("--mac-only", action="store_true", help="write the macOS app's list with no Windows list")
    args = parser.parse_args()
    if args.windows_app:
        if not args.out:
            parser.error("--windows-app needs --out")
        _write(windows_app_modules(args.windows_app), args.out)
        return
    if not args.version or bool(args.windows_modules) == args.mac_only:
        parser.error("give a release and either --windows-modules <list> or --mac-only")
    modules = _both_hold(release_modules(args.version, args.tarball), args.windows_modules)
    _write(modules, OUT_DIR / f"{args.version}.txt")


if __name__ == "__main__":
    main()

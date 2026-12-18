"""Every driver imports only what the frozen builds it installs on hold.

The Windows installer and the macOS app run a PyInstaller bundle. Up to 0.41.0
it held only the modules the platform's own code imports, so a driver that
imported another part of a platform package (``cryptography``'s AEAD), or a
standard-library module the platform never uses, installed on Linux, Docker
and the Pi and failed to load on those two. From 0.42.0
every package a driver may import ships whole (``driver_packages``, vendored
from openavc); the standard library still ships as far as the platform uses it.

``tests/fixtures/frozen_builds/<release>.txt`` lists what each release's two
builds both hold (``scripts/frozen_build_modules.py``, run once per release;
the lists before 0.42.1 are the macOS app's alone). The two differ: the macOS
app holds ``plistlib`` and the Windows installer does not. A driver, its
simulator and its discovery companion are held to the list of every listed
release the catalog offers the driver to (``min_platform_version`` on; a
release older than the oldest list is taken to hold what that one does). A
driver offered only after the newest listed release is held to the newest
list, except for a promised package's modules.

Telling ``from package import name`` a submodule from a name in the package
needs the platform's packages installed, so this runs in CI's platform job
(``OPENAVC_REQUIRE_PLATFORM`` turns their absence into a failure).
"""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from _platform_probe import platform_required
from _vendor.driver_packages import DRIVER_PACKAGES, FROZEN_BUILD_EXCLUDES, promised_module
from _vendor.version_rule import compare_versions, read_version
from catalog_files import category_files
from test_drivers_run_on_every_install import FORBIDDEN_STDLIB, _imports

ROOT = Path(__file__).resolve().parent.parent
LIST_DIR = ROOT / "tests" / "fixtures" / "frozen_builds"
LISTS = {path.stem: frozenset(path.read_text(encoding="utf-8").split()) for path in LIST_DIR.glob("*.txt")}
RELEASES = sorted(LISTS, key=read_version)
FILES = [path for path in category_files(ROOT) if path.suffix == ".py"]


def _floors() -> dict[str, str | None]:
    """Each catalog file's driver's ``min_platform_version``, by its path."""
    index = json.loads((ROOT / "index.json").read_text(encoding="utf-8"))
    floors: dict[str, str | None] = {}
    for entry in index["drivers"]:
        for name in entry.get("files") or {entry["file"]: None}:
            floors[name] = entry.get("min_platform_version")
    return floors


def _is_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _checked(module: str) -> bool:
    """Whether this check judges ``module``: the standard library and the
    promised packages (anything else is test_drivers_run_on_every_install's)."""
    top = module.split(".")[0]
    if top == "__future__" or top in FORBIDDEN_STDLIB:
        return False
    return top in DRIVER_PACKAGES or top in sys.stdlib_module_names


def _submodules_named(node: ast.AST, module: str) -> list[str]:
    """The names ``from module import ...`` brings in that are modules of their own."""
    if not isinstance(node, ast.ImportFrom):
        return []
    names = (f"{module}.{alias.name}" for alias in node.names if alias.name != "*")
    return [name for name in names if _is_module(name)]


def _needed(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """Each module a file's imports load, with the line: every package on the
    way down, and a name ``from`` imports when it is a module of its own."""
    for node, module, optional in _imports(tree):
        if optional or not _checked(module):
            continue
        parts = module.split(".")
        chain = [".".join(parts[:depth]) for depth in range(1, len(parts) + 1)]
        for name in chain + _submodules_named(node, module):
            yield node.lineno, name


def _held_to(floor: str | None) -> tuple[list[str], bool]:
    """The listed releases a driver offered from ``floor`` installs on, and
    whether it is offered only after them all."""
    if floor is None:
        return list(RELEASES), False
    if compare_versions(floor, RELEASES[-1]) == 1:
        return [RELEASES[-1]], True
    return [r for r in RELEASES if compare_versions(r, floor) != -1] or RELEASES[:1], False


def _exempt(module: str, after_them: bool) -> bool:
    """Built into the interpreter, or a promised module of a release after
    every listed one (which ships each promised package whole)."""
    if module in sys.builtin_module_names:
        return True
    return after_them and promised_module(module)


def _release_without(module: str, releases: list[str]) -> str | None:
    return next((release for release in releases if module not in LISTS[release]), None)


def problems(source: str, floor: str | None) -> list[str]:
    releases, after_them = _held_to(floor)
    found = []
    for line, module in _needed(ast.parse(source)):
        release = None if _exempt(module, after_them) else _release_without(module, releases)
        if release is not None:
            found.append(
                f"line {line}: imports '{module}', which the {release} Windows installer "
                f"and macOS app do not both include (it is offered to {release}: "
                f"min_platform_version {floor or 'none'}). Import what "
                f"tests/fixtures/frozen_builds/{release}.txt lists, or write that part yourself"
            )
    return found


@pytest.fixture(scope="module", autouse=True)
def _platform_packages() -> None:
    if _is_module("cryptography.hazmat.primitives"):
        return
    if platform_required():
        pytest.fail("OPENAVC_REQUIRE_PLATFORM is set but the platform's packages are not installed")
    pytest.skip("needs the platform's packages installed (CI's platform job)")


@pytest.mark.parametrize("path", FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_a_driver_imports_only_what_the_frozen_builds_it_installs_on_hold(path):
    floor = _floors().get(path.relative_to(ROOT).as_posix())
    found = problems(path.read_text(encoding="utf-8"), floor)
    assert not found, f"{path.relative_to(ROOT)}:\n  " + "\n  ".join(found)


def test_the_lists_are_real_bundles():
    assert RELEASES, "no frozen build list in tests/fixtures/frozen_builds"
    for release in RELEASES:
        assert len(LISTS[release]) > 1000
        assert "openavc.drivers.base" in LISTS[release]
        assert not LISTS[release] & FROZEN_BUILD_EXCLUDES


def test_a_module_only_one_of_the_two_builds_holds_is_caught():
    """The macOS app holds ``plistlib``; the Windows installer does not."""
    found = "\n".join(problems("import plistlib\n", "0.40.0"))
    assert "'plistlib'" in found and "0.42.1 Windows installer" in found
    assert problems("import struct\nimport math\nimport zlib\n", "0.40.0") == []


def test_the_check_catches_what_a_frozen_build_lacks():
    newest = RELEASES[-1]
    source = (
        "from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305\n"
        "from cryptography.hazmat.primitives import poly1305, hashes\n"
        "import xml.dom.minidom\n"
        "try:\n"
        "    from cryptography.hazmat.primitives.kdf.hkdf import HKDF\n"
        "except ImportError:\n"
        "    HKDF = None\n"
    )
    # 0.41.0 is the last release whose bundle left out parts of a promised package.
    found = "\n".join(problems(source, "0.41.0"))
    assert "'cryptography.hazmat.primitives.ciphers.aead'" in found
    assert "'cryptography.hazmat.primitives.poly1305'" in found
    assert "hashes'" not in found and "xml.dom" not in found and "hkdf" not in found
    # Offered only after every listed release: a promised package ships whole.
    later = f"{read_version(newest).release[0]}.{read_version(newest).release[1] + 1}.0"
    assert problems(source, later) == []

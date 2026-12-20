"""A release's frozen-build list, built from the module lists the release publishes.

``scripts/frozen_build_modules.py`` reads each frozen build's list (the
Windows installer and the two macOS apps), checks it against the release's
checksum list, and keeps what every one holds. Run here on stand-in files.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

import frozen_build_modules as script

VERSION = "9.8.7"


def _publish(folder: Path, lists: dict[str, str], sums_for: dict[str, str] | None = None) -> None:
    lines = []
    for build, text in lists.items():
        name = f"openavc-{VERSION}-{build}-modules.txt"
        (folder / name).write_text(text, encoding="utf-8")
        digest = hashlib.sha256((sums_for or lists)[build].encode()).hexdigest()
        lines.append(f"{digest}  {name}")
    (folder / script.CHECKSUMS).write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_the_list_is_what_every_build_holds(tmp_path, capsys):
    _publish(tmp_path, {
        "windows": "json\nmath\nnt\n",
        "macos-arm64": "json\nmath\nplistlib\nposix\n",
        "macos-x86_64": "json\nmath\nposix\n",
    })
    assert script.held_by_all(script.release_lists(VERSION, tmp_path)) == {"json", "math"}
    said = capsys.readouterr().out
    assert f"only openavc-{VERSION}-macos-arm64-modules.txt holds: plistlib posix" in said


def test_a_list_that_does_not_match_the_releases_checksums_is_refused(tmp_path):
    lists = {build: "json\n" for build in script.BUILDS}
    _publish(tmp_path, lists, sums_for={**lists, "windows": "something else\n"})
    with pytest.raises(SystemExit, match="windows-modules.txt does not match"):
        script.release_lists(VERSION, tmp_path)


def test_a_release_missing_a_list_is_refused(tmp_path):
    _publish(tmp_path, {"windows": "json\n", "macos-arm64": "json\n"})
    with pytest.raises(SystemExit, match="macos-x86_64-modules.txt is not there"):
        script.release_lists(VERSION, tmp_path)


def test_the_names_are_the_ones_a_release_publishes():
    assert script.list_names("0.43.0") == [
        "openavc-0.43.0-windows-modules.txt",
        "openavc-0.43.0-macos-arm64-modules.txt",
        "openavc-0.43.0-macos-x86_64-modules.txt",
    ]

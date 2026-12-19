"""A folded block of text reads as one paragraph per step.

Help text written as a folded block (``setup: >``) joins its lines with
spaces, except around a line indented deeper than the block's first line:
YAML keeps those line breaks. A numbered step whose wrapped lines are
indented under its text therefore reaches the Add Device dialog broken in
mid-sentence, with the steps themselves run together on one line.

Write each step's wrapped lines at the step's own indent, with a blank line
between steps (each step then reads as one line), or use a literal block
(``|``) with one step per line.
"""

from __future__ import annotations

import re
from pathlib import Path

from catalog_files import category_files

REPO_ROOT = Path(__file__).resolve().parent.parent

# A key whose value is a folded block: ``key: >``, ``>-`` or ``>+``, also as a
# list item (``- key: >``), with an optional comment after it.
FOLDED_KEY = re.compile(r"^(?P<lead>\s*(?:-\s+)?)(?P<key>[\w-]+):\s*>[-+]?\s*(?:#.*)?$")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def deeper_lines(text: str) -> list[tuple[int, str]]:
    """Each folded block's lines indented deeper than its first line, as
    (line number, key)."""
    lines = text.splitlines()
    found: list[tuple[int, str]] = []
    for number, line in enumerate(lines):
        match = FOLDED_KEY.match(line)
        if not match:
            continue
        key_column = len(match.group("lead"))
        block = []
        for following in lines[number + 1:]:
            if following.strip() and _indent(following) <= key_column:
                break
            block.append(following)
        body = [(n, ln) for n, ln in enumerate(block, start=number + 2) if ln.strip()]
        if not body:
            continue
        base = _indent(body[0][1])
        found += [(n, match.group("key")) for n, ln in body if _indent(ln) > base]
    return found


def _yaml_drivers() -> list[Path]:
    return [path for path in category_files(REPO_ROOT) if path.suffix == ".avcdriver"]


def test_the_corpus_is_found() -> None:
    assert len(_yaml_drivers()) > 50


def test_a_step_wrapped_under_its_text_is_found() -> None:
    text = (
        "help:\n"
        "  setup: >\n"
        "    1. Enter the address.\n"
        "    2. Turn on control in the menu\n"
        "       of the device.\n"
        "  connection: >\n"
        "    One paragraph, wrapped\n"
        "    at its own indent.\n"
    )
    assert deeper_lines(text) == [(5, "setup")]


def test_no_folded_block_breaks_a_sentence() -> None:
    offenders = [
        f"{path.relative_to(REPO_ROOT).as_posix()}:{number}: {key}"
        for path in _yaml_drivers()
        for number, key in deeper_lines(path.read_text(encoding="utf-8"))
    ]
    assert offenders == [], (
        "A line indented deeper than its folded block's first line keeps its "
        "line break, so the text breaks mid-sentence where it is shown:\n" + "\n".join(offenders)
    )

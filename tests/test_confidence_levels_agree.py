"""Every place this library says what a confidence level means says the same thing,
and the test report form takes the fields a Device Audit fills in.

The levels are the platform contract's (``scripts/_vendor/spec.py``
``CONFIDENCE_LEVELS``, strongest first), the list the catalog build checks
each ``compatible_models`` entry against. ``docs/contributing-drivers.md``
says what each one means. ``AGENTS.md`` says it again, word for word, and the
Driver test report form says it for the two levels a test on the hardware can
give. A Device Audit suggests a level by the same definitions, so a level the
contract adds, or a definition edited in one place only, fails here.

A Device Audit opens the form with its text fields filled in, by the ids the
contract lists (``TEST_REPORT_FIELDS``); a field the form renames would drop
out of every audit's link, so each one is held here.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _vendor.spec import CONFIDENCE_LEVELS, TEST_REPORT_FIELDS  # noqa: E402

GUIDE = REPO_ROOT / "docs" / "contributing-drivers.md"
AGENTS = REPO_ROOT / "AGENTS.md"
FORM = REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "driver-test-report.yml"

# The list under "Confidence values": "- `full`: what it means".
_DEFINITION = re.compile(r"^- `(\w+)`: (.+)$")
# The compatible_models example's comment naming every level.
_EXAMPLE = re.compile(r"confidence: \w+\s+# (.+)$", re.M)


def _definitions(path: Path) -> dict[str, str]:
    """The levels the file's "Confidence values" list defines, in order."""
    lines = path.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("Confidence values"))
    found: dict[str, str] = {}
    for line in lines[start + 1:]:
        match = _DEFINITION.match(line)
        if match:
            found[match.group(1)] = match.group(2)
        elif found:
            break
    return found


def _words(text: str) -> str:
    return " ".join(text.split())


def test_the_guide_defines_every_level_the_contract_has_in_its_order():
    assert list(_definitions(GUIDE)) == list(CONFIDENCE_LEVELS)


def test_agents_md_defines_each_level_in_the_guide_s_words():
    assert _definitions(AGENTS) == _definitions(GUIDE)


def test_the_test_report_form_offers_the_levels_a_test_gives_in_the_guide_s_words():
    form = yaml.safe_load(FORM.read_text(encoding="utf-8"))
    field = next(item for item in form["body"] if item.get("id") == "confidence")
    options = field["attributes"]["options"]
    # untested is what the catalog says of a model nobody has run.
    assert options == list(CONFIDENCE_LEVELS[:2])
    description = _words(field["attributes"]["description"])
    guide = _definitions(GUIDE)
    missing = [level for level in options if f"{level}: {_words(guide[level])}" not in description]
    assert missing == [], f"the form does not say these in the guide's words: {missing}"


def test_each_example_names_every_level():
    for path in (GUIDE, AGENTS):
        comments = _EXAMPLE.findall(path.read_text(encoding="utf-8"))
        assert comments == [" | ".join(CONFIDENCE_LEVELS)], path.name


def test_the_form_takes_every_field_an_audit_fills_in_as_text_in_order():
    form = yaml.safe_load(FORM.read_text(encoding="utf-8"))
    text = [item["id"] for item in form["body"] if item.get("type") in ("input", "textarea")]
    assert text == list(TEST_REPORT_FIELDS)

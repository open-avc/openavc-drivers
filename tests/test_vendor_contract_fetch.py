"""How scripts/vendor_platform_contract.py reads the platform's files.

The sync check compares this repo's vendored copies against the platform
repo's current ones, fetched over HTTP. It used to fetch them from the
mutable ``main`` URL, which looked fine and was quietly wrong: that host
serves through a CDN with a cache measured in minutes, so a run starting
shortly after the platform half of a paired change landed compared the new
vendored copies against the *old* platform bytes and failed with drift that
did not exist. Paired changes land minutes apart by nature, so that window
is the normal case.

The fix is to resolve the branch to a commit SHA once and fetch every file
at that SHA, since a SHA's URL cannot go stale. A busy server is asked again,
so one 503 among the files does not fail the run. These tests pin what that
has to keep doing, without touching the network.
"""

from __future__ import annotations

import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import vendor_platform_contract as vendor  # noqa: E402


def _fake_ref_response(sha: str):
    body = json.dumps({"object": {"sha": sha, "type": "commit"}}).encode()
    return io.BytesIO(body)


def test_the_branch_is_resolved_to_a_commit_sha(monkeypatch):
    sha = "0123456789abcdef0123456789abcdef01234567"
    monkeypatch.setattr(
        vendor.urllib.request, "urlopen", lambda *a, **k: _fake_ref_response(sha)
    )
    vendor._upstream_ref.cache_clear()
    try:
        assert vendor._upstream_ref() == sha
    finally:
        vendor._upstream_ref.cache_clear()


def test_an_unreachable_api_falls_back_to_the_branch(monkeypatch):
    """Degrade, never crash: without the network this has to keep working the
    way it always did, just without the staleness guarantee."""
    def _boom(*args, **kwargs):
        raise urllib.error.URLError("no network")

    monkeypatch.setattr(vendor.urllib.request, "urlopen", _boom)
    monkeypatch.setattr(vendor.time, "sleep", lambda seconds: None)
    vendor._upstream_ref.cache_clear()
    try:
        assert vendor._upstream_ref() == vendor.UPSTREAM_BRANCH
    finally:
        vendor._upstream_ref.cache_clear()


def test_files_are_fetched_at_the_resolved_ref(monkeypatch):
    """The whole point: the file URL carries the SHA, not the branch name."""
    sha = "89abcdef0123456789abcdef0123456789abcdef"
    seen: list[str] = []

    def _capture(url, *args, **kwargs):
        seen.append(url)
        return io.BytesIO(b"contents")

    monkeypatch.setattr(vendor, "_upstream_ref", lambda: sha)
    monkeypatch.setattr(vendor.urllib.request, "urlopen", _capture)

    assert vendor._fetch_upstream("openavc/drivers/spec.py") == b"contents"
    assert seen == [f"{vendor.RAW_BASE}{sha}/openavc/drivers/spec.py"]
    assert vendor.UPSTREAM_BRANCH not in seen[0].rsplit("/", 3)[0]


def test_every_vendored_module_imports_only_its_siblings():
    """The catalog checks run with nothing but requirements-dev.txt installed,
    so a copy that still imports the platform package cannot load there."""
    left = {
        path.name: found
        for path in sorted(vendor.VENDOR_DIR.glob("*.py"))
        if (found := vendor.platform_imports(path.read_text(encoding="utf-8")))
    }
    assert left == {}


def test_a_platform_import_with_no_rewrite_stops_the_vendoring():
    """A module the platform starts importing needs its own entry in FILES;
    without one the copy loads only where the platform is installed."""
    source = (
        b"from openavc.drivers.spec import COMMANDS\n"
        b"from openavc.drivers.acme_widget import (\n    WIDGET,\n)\n"
    )
    with pytest.raises(SystemExit) as stopped:
        vendor.transform("openavc/drivers/command_form.py", source)
    message = str(stopped.value)
    assert "openavc/drivers/command_form.py" in message
    assert "from openavc.drivers.acme_widget import (" in message
    assert "openavc.drivers.spec" not in message


def _answers(monkeypatch, *answers):
    """The server gives these answers in turn; returns the waits between them."""
    left = list(answers)
    waits: list[float] = []

    def _answer(*args, **kwargs):
        answer = left.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer)

    monkeypatch.setattr(vendor, "_upstream_ref", lambda: "0123abcd")
    monkeypatch.setattr(vendor.urllib.request, "urlopen", _answer)
    monkeypatch.setattr(vendor.time, "sleep", waits.append)
    return waits


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://example.invalid", code, "said so", {}, None)


def test_a_busy_server_is_asked_again(monkeypatch):
    waits = _answers(
        monkeypatch, _http_error(503), urllib.error.URLError("reset"), TimeoutError(), b"contents"
    )
    assert vendor._fetch_upstream("a/file.py") == b"contents"
    assert waits == list(vendor.RETRY_WAITS_S)


def test_a_server_that_stays_busy_fails_the_check(monkeypatch):
    waits = _answers(monkeypatch, *[_http_error(503)] * (len(vendor.RETRY_WAITS_S) + 1))
    with pytest.raises(SystemExit, match="could not fetch .*a/file.py.*503"):
        vendor._fetch_upstream("a/file.py")
    assert waits == list(vendor.RETRY_WAITS_S)


def test_a_file_that_is_not_there_is_not_asked_for_again(monkeypatch):
    waits = _answers(monkeypatch, _http_error(404))
    with pytest.raises(SystemExit, match="could not fetch .*404"):
        vendor._fetch_upstream("a/file.py")
    assert waits == []

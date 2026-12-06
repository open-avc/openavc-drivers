#!/usr/bin/env python3
"""One OpenAVC release's own discovery reader and probe matcher, read out of a git checkout.

``discovery_by_release`` runs this once per release, as a child process:

    python -I scripts/release_reader.py <openavc checkout> <tag>

It reads a pickled list of ``(driver_id, definition, captured_reply)`` from
stdin, where ``captured_reply`` is the bytes of the driver's probe capture or
None, and writes to stdout as JSON whether it found the release's discovery
reader and probe-reply matcher (``reader``, ``matcher``), and one verdict per
driver (``verdicts``):

* ``{"outcome": "none"}``: no discovery reader was found (a release before
  0.11.0 has none, so it reads no block and refuses none; for a later release
  ``discovery_by_release`` stops on it);
* ``{"outcome": "skips"}``: the reader returned no hints, which is how it skips a
  block whose ``requires:`` names a newer release;
* ``{"outcome": "refuses", "said": "..."}``: the reader raised, with its words;
* ``{"outcome": "reads", "replies": {"tcp_probe": [problem, ...], ...}}``: the
  reader read the block, and the capture went through each probe it read, by the
  release's own matcher and extract rules (an empty list is a capture it reads
  in full).

The release's modules are imported from the tag's own files (``git cat-file``),
never from a working tree or an installed ``openavc`` package. A package's
``__init__`` is read as empty, so only the modules the reader imports run, and
the release's ``version`` module answers with the tag's version, as an install
of that release does. The reader is ``discovery/hints.py``'s
``parse_driver_discovery`` in every release that has one; the matcher is
``drivers/discovery_hint.py``'s ``reply_matches`` and ``extract_values`` where
the release has them, and ``discovery/probe_runner.py``'s ``_matches`` and
``_apply_extract`` before that.

Standard library only, and ``-I`` keeps this directory and the environment's
``PYTHONPATH`` off ``sys.path``: nothing of this repository or of another
OpenAVC can stand in for the release.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.util
import json
import logging
import pickle
import subprocess
import sys
from types import ModuleType
from typing import Any, Callable

# The top-level package a release's code lives in: ``server`` before 0.25.0.
_ROOTS = ("openavc", "server")

_PROBES = ("tcp_probe", "udp_probe")


class _Blobs:
    """A tag's files, read through one ``git cat-file --batch``."""

    def __init__(self, checkout: str, tag: str) -> None:
        self._tag = tag
        self._git = subprocess.Popen(
            ["git", "-C", checkout, "cat-file", "--batch"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )

    def read(self, path: str) -> tuple[str, bytes] | None:
        """The (object type, content) at ``path`` in the tag, or None."""
        assert self._git.stdin is not None and self._git.stdout is not None
        self._git.stdin.write(f"{self._tag}:{path}\n".encode())
        self._git.stdin.flush()
        header = self._git.stdout.readline().decode().split()
        if len(header) != 3:
            return None
        _sha, kind, size = header
        content = self._git.stdout.read(int(size))
        self._git.stdout.read(1)
        return kind, content


class _ReleaseFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Imports ``openavc.*`` / ``server.*`` from the tag, and nothing else."""

    def __init__(self, blobs: _Blobs, version: str) -> None:
        self._blobs = blobs
        self._version = version
        self._sources: dict[str, bytes] = {}

    def find_spec(self, name: str, path: Any, target: Any = None) -> Any:
        parts = name.split(".")
        if parts[0] not in _ROOTS:
            return None
        if parts[1:] == ["version"]:
            return importlib.util.spec_from_loader(name, self, origin="version")
        where = "/".join(parts)
        module = self._blobs.read(f"{where}.py")
        if module is not None and module[0] == "blob":
            self._sources[name] = module[1]
            return importlib.util.spec_from_loader(name, self, origin=f"{where}.py")
        folder = self._blobs.read(where)
        if folder is not None and folder[0] == "tree":
            self._sources[name] = b""
            return importlib.util.spec_from_loader(name, self, origin=where, is_package=True)
        return None

    def create_module(self, spec: Any) -> None:
        return None

    def exec_module(self, module: ModuleType) -> None:
        spec = module.__spec__
        if spec.origin == "version":
            module.__version__ = self._version
            module.get_version = lambda: self._version
            return
        code = compile(self._sources[spec.name], spec.origin, "exec")
        exec(code, module.__dict__)


def _release_root(blobs: _Blobs) -> str | None:
    for root in _ROOTS:
        if blobs.read(f"{root}/discovery/hints.py") is not None:
            return root
    return None


def _optional(module: str) -> ModuleType | None:
    try:
        return importlib.import_module(module)
    except ImportError:
        return None


def _matcher(root: str) -> tuple[Callable[..., bool], Callable[..., Any]] | None:
    """The release's reply matcher and extract rules, or None before it had one."""
    shapes = _optional(f"{root}.drivers.discovery_hint")
    if shapes is not None and hasattr(shapes, "reply_matches"):
        return shapes.reply_matches, shapes.extract_values
    runner = _optional(f"{root}.discovery.probe_runner")
    if runner is not None and hasattr(runner, "_matches"):
        return runner._matches, runner._apply_extract
    return None


def _replies(hint: Any, reply: bytes, matcher: tuple[Callable[..., bool], Callable[..., Any]]) -> dict[str, list[str]]:
    matches, extract = matcher
    judged: dict[str, list[str]] = {}
    for kind in _PROBES:
        probe = getattr(hint, kind, None)
        if probe is None:
            continue
        if not matches(reply, probe.response_match):
            judged[kind] = ["does not match"]
            continue
        reserved, extracted = extract(reply, probe.extract)
        pulled = {**reserved, **extracted}
        judged[kind] = [
            f"pulls no {rule.field_name!r}" for rule in probe.extract if not pulled.get(rule.field_name)
        ]
    return judged


def _verdict(read: Callable[[dict], Any], definition: dict, reply: bytes | None, matcher: Any) -> dict[str, Any]:
    try:
        hint = read(definition)
    except ValueError as exc:  # the reader's own refusal (DiscoveryHintError)
        return {"outcome": "refuses", "said": str(exc)}
    except Exception as exc:  # noqa: BLE001 - a crash refuses the driver too
        return {"outcome": "refuses", "said": f"{type(exc).__name__}: {exc}"}
    if hint is None:
        return {"outcome": "skips"}
    verdict: dict[str, Any] = {"outcome": "reads"}
    if reply is not None and matcher is not None:
        verdict["replies"] = _replies(hint, reply, matcher)
    return verdict


def main() -> int:
    checkout, tag = sys.argv[1], sys.argv[2]
    drivers = pickle.load(sys.stdin.buffer)
    out = sys.stdout
    sys.stdout = sys.stderr  # whatever the release prints stays out of the verdicts
    logging.disable(logging.CRITICAL)
    for name in [m for m in sys.modules if m.split(".")[0] in _ROOTS]:
        del sys.modules[name]
    blobs = _Blobs(checkout, tag)
    root = _release_root(blobs)
    sys.meta_path.insert(0, _ReleaseFinder(blobs, tag.removeprefix("v")))
    hints = importlib.import_module(f"{root}.discovery.hints") if root else None
    read = getattr(hints, "parse_driver_discovery", None)
    matcher = _matcher(root) if read is not None else None
    verdicts = {
        driver_id: {"outcome": "none"} if read is None else _verdict(read, definition, reply, matcher)
        for driver_id, definition, reply in drivers
    }
    json.dump({"reader": read is not None, "matcher": matcher is not None, "verdicts": verdicts}, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())

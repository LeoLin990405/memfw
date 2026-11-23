"""Test-wide guards: no network, and no access to the real per-user data dirs."""

from __future__ import annotations

import socket
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.real_home_guard import guarding

# CI installs only ``pip install -e '.[dev]'``. The adapter packages live in
# this repo and are not dependencies of that extra, so tests import them from
# their source trees. An already-installed copy stays behind these entries.
_ROOT = Path(__file__).resolve().parents[1]
_SOURCES = [
    _ROOT / "packages" / "memfw-ports" / "src",
    _ROOT / "packages" / "memfw-recall" / "src",
    _ROOT / "packages" / "memfw-pipeline" / "src",
    _ROOT / "packages" / "memfw-wiki-gate" / "src",
]
_ADAPTERS = _ROOT / "packages" / "adapters"
if _ADAPTERS.is_dir():
    _SOURCES.extend(
        sorted(path / "src" for path in _ADAPTERS.iterdir() if (path / "src").is_dir())
    )
for _source in _SOURCES:
    _text = str(_source)
    if _source.is_dir() and _text not in sys.path:
        sys.path.insert(0, _text)


@pytest.fixture(autouse=True)
def guard_real_home() -> Any:
    """Fail any test that opens, connects to or lists a path under the real data dirs.

    ``tests.real_home_guard`` has the dirs, the audit hook and
    ``inspecting_real_home`` (for before/after snapshot fixtures only).
    """

    with guarding():
        yield


@pytest.fixture(autouse=True)
def disable_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Tests must not open network sockets")

    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)

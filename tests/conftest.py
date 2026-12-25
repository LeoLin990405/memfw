"""Test-wide guards: no network, and no access to the real per-user data dirs."""

from __future__ import annotations

import socket
import sys
from pathlib import Path
from typing import Any

import pytest

import tests.real_home_guard as guard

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
    """Fail any test that touches protected real-home paths or deactivates the guard.

    ``tests.real_home_guard`` provides ``PROTECTED_DIRS``, ``PROTECTED_WRITE_DIRS``,
    the audit hook, and ``assert_real_home_untouched`` for in-process provenance checks
    (``inspecting_real_home`` is reserved for guard self-test setup).
    """

    assert guard.TRANSCRIPT_ROOTS_ERROR is None, (
        f"incomplete real-home protection: {guard.TRANSCRIPT_ROOTS_ERROR}"
    )
    with guard.guarding():
        yield
        assert guard.is_guard_active(), "real_home_guard was deactivated during the test"


@pytest.fixture(autouse=True)
def disable_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Tests must not open network sockets")

    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)

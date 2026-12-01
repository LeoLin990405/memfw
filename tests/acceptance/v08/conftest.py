"""Shared fixtures for the 0.8.0 acceptance suite (rev 27).

Scope of this suite:

* ``grok-E1``  -- stale-conflict scoring: the three scoring rules, a 30%
  held-out split and a per-source split report.
* ``M21``      -- the HTTP rerank adapter: timeout, reordering, a wrong id
  set and exceptions all fall back to the input order.
* ``M22``      -- embedder fingerprint: the new formula behind a switch, the
  old formula by default, ``embedder_mismatch`` on a mismatch.
* ``M23``      -- placement: the derived field is not called ``layer``, the
  recall result is byte-identical once it is switched on, the counts show up
  in status.

Discipline (the same as the rev 26 catalog suite):

* black box -- only contracts, design drafts and public APIs / CLI are read;
  no implementation source is read to decide what to assert;
* synthetic data only -- every vault, note, question and candidate is built in
  ``tmp_path``; no real vault, note, conversation store or private question
  bank is ever read;
* nothing is downloaded and nothing is installed beyond the repository's own
  declared ``.[dev]`` extra.

Two rules that the whole suite depends on:

1. A feature that does not exist on the ref under test must make the test
   **fail with a readable reason**, never skip.  A skip would turn "the
   feature is missing" into a silent pass.
2. Every assertion that cannot be pinned to a contract line carries the
   contract line it came from, or says explicitly that the contract does not
   fix it.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

_V08_DIR = Path(__file__).resolve().parent
if str(_V08_DIR) not in sys.path:
    sys.path.insert(0, str(_V08_DIR))

from v08_support import FakeRerankServer  # noqa: E402


@pytest.fixture
def fake_rerank_server() -> Iterator[FakeRerankServer]:
    """A fake ``/rerank`` service on localhost; nothing is downloaded."""
    server = FakeRerankServer().start()
    try:
        yield server
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# superseded cases (Leo 2026-11-25, MX18-1 / MX18-2)
# ---------------------------------------------------------------------------


def _load_superseded() -> Any:
    """Load ``_superseded.py`` next to this file, whatever the import mode."""
    path = Path(__file__).with_name("_superseded.py")
    spec = importlib.util.spec_from_file_location("_v08_superseded", path)
    if spec is None or spec.loader is None:  # pragma: no cover - file missing
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pytest_collection_modifyitems(config: Any, items: list[Any]) -> None:
    """Skip every case the registry lists; the test files stay unchanged."""
    registry = _load_superseded()
    here = Path(__file__).resolve().parent
    for item in items:
        path = Path(str(item.fspath)).resolve()
        if path.parent != here:  # only this suite's files
            continue
        function_name = getattr(item, "originalname", None) or item.name
        reason = registry.reason_for(path.name, function_name)
        if reason is not None:
            item.add_marker(pytest.mark.skip(reason=reason))

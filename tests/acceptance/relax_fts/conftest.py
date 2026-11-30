# ruff: noqa: E501  (fixture data and spec quotes are kept on one line)
"""Shared fixtures for the ``relax-fts-all-terms`` acceptance suite (0.8.0, A2.19).

Normative documents
-------------------
``$MEMFW_INBOX/openspec-draft/changes/relax-fts-all-terms/specs/recall/spec.md``
and ``.../specs/eval-tool/spec.md`` -- **only their scenarios** are used; the
implementation of the change is never read.

Everything is synthetic: the FTS index is an in-memory SQLite database, the
questions and documents come from the public synthetic bank
``public-synthetic-v1`` (copied into ``_relaxfts_fixture_bank.py``) or are made
up in the test files.  No real vault, note tree, conversation store or private
evaluation set is read, and nothing leaves the machine.

The shared runner ``tests/acceptance/run_at_ref.sh`` copies only ``*.py`` from
this directory, so every fixture file is a Python module.  The helper modules
carry a ``_relaxfts_`` prefix so they cannot collide with another suite's
helpers on ``sys.path``.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from _relaxfts_env import PROXY_VARS, SETTING_ENV, subprocess_env  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test starts with the setting unset and no proxy variables."""
    monkeypatch.delenv(SETTING_ENV, raising=False)
    for name in PROXY_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def repo_root() -> Path:
    """The checkout under test (the nearest parent that has ``src/memfw``)."""
    for parent in HERE.parents:
        if (parent / "src" / "memfw").is_dir():
            return parent
    raise AssertionError(f"找不到被测仓库根目录（{HERE} 往上没有含 src/memfw 的目录）")

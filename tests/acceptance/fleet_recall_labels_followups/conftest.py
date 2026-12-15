"""Fixtures for the fleet_recall_labels_followups acceptance suite.

The suite is black box: it drives the public memfw CLI and the public
memfw-mcp stdio server over synthetic vaults and a throwaway HOME.  No product
module is imported by the tests and no product source file is read.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _g5f_goldens import V082_GOLDENS  # noqa: E402
from _g5f_support import (  # noqa: E402
    McpSession,
    build_vault,
    large_library,
    mcp_session,
)

#: Set G5F_RECORD=1 to print the observed golden values instead of comparing.
RECORD = os.environ.get("G5F_RECORD") == "1"


@pytest.fixture
def home(tmp_path: Path) -> Path:
    """A throwaway HOME for every child process of one test."""
    path = tmp_path / "home"
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture
def make_vault(tmp_path: Path, home: Path) -> Callable[..., Path]:
    """Build a synthetic vault under the test's tmp_path."""
    counter = {"n": 0}

    def factory(documents: Mapping[str, str]) -> Path:
        counter["n"] += 1
        return build_vault(tmp_path / ("vault" + str(counter["n"])), documents, home=home)

    return factory


@pytest.fixture(scope="session")
def large_vault_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The spec's large vault (1,500 memories), built once per session."""
    base = tmp_path_factory.mktemp("g5f-large")
    home = base / "home"
    home.mkdir()
    return build_vault(base / "template", large_library(), home=home)


@pytest.fixture
def large_vault(large_vault_template: Path, tmp_path: Path) -> Path:
    """A private copy of the large vault for one test."""
    target = tmp_path / "large"
    shutil.copytree(large_vault_template, target, symlinks=True)
    return target


@pytest.fixture
def mcp(home: Path) -> Callable[..., AbstractContextManager[McpSession]]:
    """Start a stdio server on a vault (Fleet compatible by default)."""

    def factory(
        vault: Path,
        *,
        compat: bool = True,
        patched: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> AbstractContextManager[McpSession]:
        return mcp_session(vault, home=home, compat=compat, patched=patched, env=env)

    return factory


@pytest.fixture
def golden() -> Callable[[str, Any], None]:
    """Compare a value with the one recorded on v0.8.2 (or print it)."""

    def check(key: str, observed: Any) -> None:
        if RECORD:
            print("GOLDEN " + key + " " + repr(observed))
            return
        assert key in V082_GOLDENS, "no v0.8.2 golden recorded for " + key
        expected = V082_GOLDENS[key]
        assert observed == expected, (
            "differs from the value recorded on v0.8.2 for "
            + key
            + "\nobserved: "
            + repr(observed)[:4000]
            + "\nexpected: "
            + repr(expected)[:4000]
        )

    return check

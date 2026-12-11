"""Fixtures for the delete_cascade acceptance suite.

Scope: tests/acceptance/delete_cascade/ only.

Every fixture builds its world out of synthetic data inside the test own
temporary directory and drives the real CLI through subprocesses.  No fixture
reads a real vault, a real conversation store, a real adapter data directory
or any private evaluation set.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from delete_cascade_support import (
    MEMFW,
    MEMFW_BM25S,
    MEMFW_MCP,
    Sandbox,
    require_binaries,
)


@pytest.fixture(scope="session", autouse=True)
def cli_binaries() -> None:
    """The three executables this suite measures must exist.

    A missing binary is a hard failure, never a skip: a skipped suite would
    report green while measuring nothing.
    """

    require_binaries(MEMFW.name, MEMFW_MCP.name, MEMFW_BM25S.name)


@pytest.fixture()
def sandbox(tmp_path: Path) -> Sandbox:
    """An empty temporary HOME with an outside-of-vault scratch directory."""

    return Sandbox(tmp_path / "sandbox")


@pytest.fixture()
def vault(sandbox: Sandbox) -> Sandbox:
    """An initialised vault holding the target and the control memory."""

    sandbox.init_vault()
    sandbox.add_target_and_control()
    return sandbox


@pytest.fixture()
def built_vault(vault: Sandbox) -> Sandbox:
    """A vault whose three default derived stores have been built."""

    vault.build_default_stores()
    return vault

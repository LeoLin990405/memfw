"""Fixtures for the delete_cascade_followups acceptance suite.

Scope: tests/acceptance/delete_cascade_followups/ only.

Every fixture builds its world out of synthetic data inside the test's own
temporary directory and drives the real CLI through subprocesses.  No fixture
reads a real vault, a real conversation store or any private data.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from cascade_followups_support import Sandbox, require_memfw


@pytest.fixture(scope="session", autouse=True)
def memfw_binary() -> None:
    """The CLI this suite measures must exist: a missing binary fails, never skips."""

    require_memfw()


@pytest.fixture()
def sandbox(tmp_path: Path) -> Sandbox:
    """An empty temporary HOME with a scratch and an outside-of-vault directory."""

    return Sandbox(tmp_path / "sandbox")


@pytest.fixture()
def world(sandbox: Sandbox) -> Sandbox:
    """The 通用约定 vault (m-del, m-keep, m-ev, m-new, m-other), no projection yet."""

    sandbox.build_world()
    return sandbox


@pytest.fixture()
def built_world(world: Sandbox) -> Sandbox:
    """The 通用约定 vault after ``memfw graph rebuild``."""

    world.graph_rebuild()
    return world

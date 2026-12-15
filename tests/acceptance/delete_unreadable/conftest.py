"""Fixtures for the delete_unreadable acceptance suite.

Every test gets its own synthetic world (HOME + vault with m-del and m-keep
and their derived stores) under pytest's tmp_path.  Teardown restores every
mode the test changed and then makes the whole sandbox removable, even when
the test failed half way, so tmp_path can always be cleaned up.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from delerr_support import World, make_removable


@pytest.fixture()
def world(tmp_path: Path) -> Iterator[World]:
    sandbox = World(tmp_path / "w")
    try:
        yield sandbox.build()
    finally:
        try:
            sandbox.restore()
        finally:
            make_removable(tmp_path)

"""Shared fixtures for the FTS punctuation acceptance suite.

Subject under test
------------------
The FTS ``MATCH`` entry points of the memfw recall line -- here the public
``memfw.recall.simple_fts.SimpleFtsProvider``.

Normative document
------------------
``$MEMFW_INBOX/openspec-draft/changes/fix-fts-phrase-060/specs/recall/spec.md``
-- only its **scenarios** are used; the implementation is never read.

Everything is synthetic: the index is an in-memory SQLite database built from
five made-up documents.  No real vault, note tree, conversation store or
private evaluation set is read, and nothing leaves the machine.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

#: The documents the suite indexes.  The first two are the ones the spec's
#: quoted-phrase scenario names; the rest carry the boolean and prefix
#: scenarios' material.
DOCUMENTS: tuple[tuple[str, str], ...] = (
    ("doc_adjacent", "north star is a phrase"),
    ("doc_separated", "north one star are separated"),
    ("doc_moss", "moss grows on rocks"),
    ("doc_ladder", "a ladder leans"),
    ("doc_filament", "filament wire spool"),
)


@pytest.fixture
def fts_connection() -> Iterator[sqlite3.Connection]:
    """An in-memory SQLite connection with the FTS table created."""
    connection = sqlite3.connect(":memory:")
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def fts_provider(fts_connection: sqlite3.Connection) -> Any:
    """A ``SimpleFtsProvider`` over the synthetic documents.

    The provider creates its own FTS table, so the connection is handed to it
    as it is.
    """
    from memfw.recall.simple_fts import SimpleFtsProvider

    provider = SimpleFtsProvider(fts_connection)
    for memory_id, body in DOCUMENTS:
        provider.index(memory_id, body)
    return provider


@pytest.fixture
def match_statements(fts_connection: sqlite3.Connection) -> list[str]:
    """Every SQL statement the connection executes, as a list.

    The spec's fifth scenario asks how many FTS statements a query may
    execute.  SQLite's own trace callback is the public way to see that.
    """
    statements: list[str] = []
    fts_connection.set_trace_callback(statements.append)
    return statements


@pytest.fixture
def repo_root() -> Path:
    """The checkout under test -- used only to report where a test ran."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "src" / "memfw").is_dir():
            return parent
    raise AssertionError(
        f"找不到被测仓库根目录（{here} 往上没有含 src/memfw 的目录）"
    )

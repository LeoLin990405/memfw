"""FTS5 Chinese segmentation through the ``simple`` extension, version 0.7.1.

Loading is injected in tests. When the extension is missing, the original
query is kept and the reason is ``simple_unavailable``. An empty segmentation
is not used: that would turn a real query into zero hits.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Sequence
from typing import Any

from memfw.ports.types import Availability, Candidate, ProviderUnavailable, RecallBudget

SIMPLE_VERSION = "0.7.1"
_TOKENIZE = ("unicode61", "simple")


class SimpleUnavailable(Exception):
    """The extension did not load or did not return a query string."""


def prepare_query(query: str, segment: Callable[[str], str]) -> tuple[str, str]:
    """Return ``(query, reason)``. ``reason`` is empty only when segmentation ran."""

    try:
        segmented = segment(query)
    except Exception:
        return query, "simple_unavailable"
    if not isinstance(segmented, str) or not segmented.strip():
        return query, "simple_unavailable"
    return segmented, ""


def load_simple(connection: sqlite3.Connection, path: str) -> None:
    """Load ``path`` into ``connection``. Raises ``SimpleUnavailable`` on failure."""

    if not path:
        raise SimpleUnavailable()
    try:
        connection.enable_load_extension(True)
        try:
            connection.load_extension(path)
        finally:
            connection.enable_load_extension(False)
    except (sqlite3.Error, AttributeError, OSError) as exc:
        raise SimpleUnavailable() from exc


def segment_with_library(query: str, path: str | None = None) -> str:
    """Tokenize ``query`` with ``simple_query`` from the extension at ``path``."""

    library = path if path is not None else os.environ.get("MEMFW_SIMPLE_PATH", "")
    connection = sqlite3.connect(":memory:")
    try:
        load_simple(connection, library)
        try:
            row = connection.execute("SELECT simple_query(?)", (query,)).fetchone()
        except sqlite3.Error as exc:
            raise SimpleUnavailable() from exc
    finally:
        connection.close()
    if row is None or not isinstance(row[0], str) or not row[0].strip():
        raise SimpleUnavailable()
    return row[0]


def create_memory_fts(
    connection: sqlite3.Connection,
    *,
    library_path: str = "",
    loader: Callable[[sqlite3.Connection], None] | None = None,
) -> str:
    """Create ``memfw_boundary_fts``. Return ``simple_unavailable`` when simple was not loaded."""

    tokenize = "unicode61"
    reason = "simple_unavailable"
    try:
        if loader is not None:
            loader(connection)
            tokenize = "simple"
            reason = ""
        elif library_path:
            load_simple(connection, library_path)
            tokenize = "simple"
            reason = ""
    except Exception:
        tokenize = "unicode61"
        reason = "simple_unavailable"
    if tokenize not in _TOKENIZE:
        tokenize = "unicode61"
        reason = "simple_unavailable"
    connection.execute(
        "CREATE VIRTUAL TABLE memfw_boundary_fts USING fts5("
        f"memory_id UNINDEXED, body, tokenize = '{tokenize}')"
    )
    return reason


def search_memory_fts(connection: sqlite3.Connection, query: str, limit: int) -> list[str]:
    try:
        rows = connection.execute(
            "SELECT memory_id FROM memfw_boundary_fts WHERE memfw_boundary_fts MATCH ? "
            "ORDER BY rank LIMIT ?",
            (query, limit),
        ).fetchall()
    except sqlite3.Error as exc:
        raise ProviderUnavailable("fts_query") from exc
    return [str(row[0]) for row in rows if row[0]]


class SimpleFtsProvider:
    """Vault-shaped FTS over a caller-owned connection. Name ``fts``."""

    name = "fts"
    lexical = True

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        library_path: str = "",
        loader: Callable[[sqlite3.Connection], None] | None = None,
        segment: Callable[[str], str] | None = None,
    ) -> None:
        self.connection = connection
        if segment is None:
            self.segment = lambda text: segment_with_library(text, library_path)
        else:
            self.segment = segment
        self.tokenizer_reason = create_memory_fts(
            connection, library_path=library_path, loader=loader
        )

    def available(self) -> Availability:
        return Availability.ok()

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: Any,
    ) -> Sequence[Candidate]:
        del budget, tenant, as_of
        prepared, reason = prepare_query(query, self.segment)
        if reason:
            self.tokenizer_reason = reason
        try:
            ids = search_memory_fts(self.connection, prepared, limit)
        except ProviderUnavailable:
            if reason:
                ids = search_memory_fts(self.connection, query, limit)
            else:
                raise
        return [
            Candidate(
                ref=memory_id,
                ref_kind="memory_id",
                score=1.0 / (index + 1),
                provider=self.name,
                rank=index + 1,
            )
            for index, memory_id in enumerate(ids)
        ]

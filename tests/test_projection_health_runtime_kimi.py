"""Runtime projection-health wiring with a synthetic vault and catalogue."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from memfw_catalog import CatalogBuilder

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.runtime import Runtime


def test_runtime_health_reads_projection_rows_and_marks_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Synthetic", "searchable synthetic body", memory_id="hit")
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(repository.root).build(database)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    MemoryIndex(repository.index_path).rebuild(repository)
    runtime = Runtime(
        repository.root,
        tenant="",
        allowed_sources=(),
        embedder=None,
        entity_enabled=False,
    )

    current = runtime.search("searchable", mode="fts")["retrieval_health"]
    assert current["projections"][0]["name"] == "fts"
    assert current["projections"][0]["fresh"] is True
    assert all(row["fresh"] is True for row in current["projections"])
    assert "source_unavailable:fts" not in current["reasons"]
    assert "source_unavailable:shadow" not in current["reasons"]

    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE objects SET content_hash = ?", ("c" * 64,))
    stale = runtime.search("searchable", mode="fts")["retrieval_health"]
    assert stale["projections"][0]["fresh"] is False
    assert stale["mode"] == "degraded"
    assert "source_unavailable:fts" in stale["reasons"]


def test_runtime_health_missing_catalog_is_unavailable_not_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Synthetic", "searchable synthetic body", memory_id="hit")
    MemoryIndex(repository.index_path).rebuild(repository)
    runtime = Runtime(
        repository.root,
        tenant="",
        allowed_sources=(),
        embedder=None,
        entity_enabled=False,
    )
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(tmp_path / "missing.sqlite3"))

    health = runtime.search("searchable", mode="fts")["retrieval_health"]

    assert health["projections"] == []
    assert health["mode"] == "degraded"
    assert "source_unavailable:catalog" in health["reasons"]

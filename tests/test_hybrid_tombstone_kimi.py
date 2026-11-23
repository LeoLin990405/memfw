"""Hybrid catalog tombstone regressions; synthetic documents only."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

import memfw.core.catalog_admit as catalog_admit
from memfw.core.repository import Repository
from memfw.memory_hybrid import MemoryHybridRetriever
from memfw.notes import HashEmbeddingProvider


def _hybrid(tmp_path: Path) -> tuple[Repository, MemoryHybridRetriever]:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Deleted", "hybridneedle deleted", memory_id="deleted")
    repository.add("Ordinary", "hybridneedle ordinary", memory_id="ordinary")
    hybrid = MemoryHybridRetriever(repository, embedder=HashEmbeddingProvider(8))
    hybrid.rebuild()
    return repository, hybrid


def _ids(payload: dict[str, Any]) -> list[str]:
    return [str(item["id"]) for item in payload["results"]]


def test_primary_hybrid_hits_use_tombstones_and_keep_normal_documents(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository, hybrid = _hybrid(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE tombstones (ref TEXT, reason TEXT, time TEXT, PRIMARY KEY(ref, time))"
        )
        connection.execute(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            ("mem:deleted", "deleted", "2026-01-02T00:00:00Z"),
        )

    real_active_tombstones = catalog_admit.active_tombstones
    reads: list[str] = []

    def tracked_active_tombstones(database: str | Path) -> dict[str, Any]:
        reads.append(str(database))
        return real_active_tombstones(database)

    monkeypatch.setattr(catalog_admit, "active_tombstones", tracked_active_tombstones)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_HYBRID", raising=False)
    legacy = hybrid.search("hybridneedle", limit=10, mode="hybrid")
    assert set(_ids(legacy)) == {"deleted", "ordinary"}
    assert reads == []

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")
    filtered = hybrid.search("hybridneedle", limit=10, mode="hybrid")
    assert filtered["mode"] == "hybrid"
    assert _ids(filtered) == ["ordinary"]
    assert (repository.root / "memories" / "deleted.md").is_file()
    assert reads


def test_catalog_read_failure_fails_closed_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, hybrid = _hybrid(tmp_path)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(tmp_path / "missing.sqlite3"))
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")

    blocked = hybrid.search("hybridneedle", limit=10, mode="hybrid")
    assert blocked["results"] == []

    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_HYBRID")
    legacy = hybrid.search("hybridneedle", limit=10, mode="hybrid")
    assert set(_ids(legacy)) == {"deleted", "ordinary"}

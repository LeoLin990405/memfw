"""Hybrid rebuild must never embed actively tombstoned memory bodies."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from memfw_catalog.registration import projection_health
from memfw_catalog.store import create_schema

import memfw.core.catalog_admit as catalog_admit
from memfw.core.catalog_admit import vault_content_head
from memfw.core.repository import Repository
from memfw.memory_hybrid import MemoryHybridRetriever


class RecordingEmbedder:
    """Offline embedder that records every text and role it receives."""

    dimension = 8
    fingerprint = "offline-recorder-v1"

    def __init__(self, events: list[str] | None = None) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.events = events

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        batch = tuple(texts)
        self.calls.append((role, batch))
        if self.events is not None and role == "document":
            self.events.append("embed")
        return [[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0] for _ in batch]

    def document_texts(self) -> list[str]:
        return [text for role, batch in self.calls if role == "document" for text in batch]


def _vault(tmp_path: Path) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add(
        "Deleted",
        "withdrawnsecretxyzz hybridneedle",
        memory_id="deleted",
    )
    repository.add(
        "Ordinary",
        "ordinary-body-token hybridneedle",
        memory_id="ordinary",
    )
    return repository


def _catalog(repository: Repository, database: Path, *, tombstone: bool = True) -> None:
    with sqlite3.connect(database) as connection:
        create_schema(connection)
        for document in repository.list():
            connection.execute(
                "INSERT INTO objects("
                "ref,kind,tenant,privacy,content_hash,input_hash,metadata"
                ") VALUES(?,?,?,?,?,?,?)",
                (
                    f"mem:{document.id}",
                    "memory",
                    document.tenant,
                    "public",
                    "a" * 64,
                    "b" * 64,
                    "{}",
                ),
            )
        if tombstone:
            connection.execute(
                "INSERT INTO tombstones(ref,reason,time) VALUES(?,?,?)",
                ("mem:deleted", "deleted", "2026-11-23T12:00:00Z"),
            )
        connection.execute(
            "INSERT INTO meta(key,value) VALUES('authority_head',?)",
            (vault_content_head(repository.root),),
        )


def _ids(payload: dict[str, Any]) -> list[str]:
    return [str(item["id"]) for item in payload["results"]]


def test_rebuild_withholds_tombstone_body_and_registers_accounting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository = _vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    _catalog(repository, database)
    events: list[str] = []
    embedder = RecordingEmbedder(events)
    hybrid = MemoryHybridRetriever(repository, embedder=embedder)
    real_active_tombstones = catalog_admit.active_tombstones
    reads: list[str | Path] = []

    def tracked_active_tombstones(database: str | Path) -> dict[str, Any]:
        reads.append(database)
        events.append("tombstones")
        return real_active_tombstones(database)

    monkeypatch.setattr(catalog_admit, "active_tombstones", tracked_active_tombstones)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))

    rebuilt = hybrid.rebuild()

    assert reads == [str(database)]
    assert events[0] == "tombstones"
    document_texts = embedder.document_texts()
    assert any("ordinary-body-token" in text for text in document_texts)
    assert all("withdrawnsecretxyzz" not in text for text in document_texts)
    assert rebuilt["embedded"] == 1
    health = projection_health(database)
    assert len(health) == 1
    assert health[0]["name"] == "hybrid"
    assert health[0]["counts"] == {"admitted": 1, "skipped": {"tombstone": 1}}
    assert health[0]["status"] == "ok"
    assert health[0]["fresh"] is True

    reads_before_search = len(reads)
    deleted = hybrid.search("withdrawnsecretxyzz", limit=10, mode="fts")
    ordinary = hybrid.search("ordinary-body-token", limit=10, mode="hybrid")
    hybrid_needle = hybrid.search("hybridneedle", limit=10, mode="hybrid")
    assert deleted["results"] == []
    assert _ids(ordinary) == ["ordinary"]
    assert _ids(hybrid_needle) == ["ordinary"]
    assert len(reads) > reads_before_search


def test_rebuild_tombstone_read_failure_never_calls_embedder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository = _vault(tmp_path)
    embedder = RecordingEmbedder()
    hybrid = MemoryHybridRetriever(repository, embedder=embedder)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(tmp_path / "missing.sqlite3"))

    with pytest.raises(RuntimeError, match="catalog tombstones unreadable"):
        hybrid.rebuild()

    assert embedder.calls == []


def test_disabled_rebuild_keeps_legacy_embedding_and_never_reads_tombstones(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository = _vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    _catalog(repository, database)
    embedder = RecordingEmbedder()
    hybrid = MemoryHybridRetriever(repository, embedder=embedder)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_HYBRID", raising=False)

    def unexpected_read(database: str | Path) -> dict[str, Any]:
        raise AssertionError(f"legacy hybrid rebuild read tombstones: {database}")

    monkeypatch.setattr(catalog_admit, "active_tombstones", unexpected_read)
    hybrid.rebuild()

    document_texts = embedder.document_texts()
    assert any("withdrawnsecretxyzz" in text for text in document_texts)
    assert any("ordinary-body-token" in text for text in document_texts)
    health = projection_health(database)
    assert health[0]["counts"] == {"admitted": 2, "skipped": {}}
    assert set(_ids(hybrid.search("hybridneedle", limit=10, mode="hybrid"))) == {
        "deleted",
        "ordinary",
    }

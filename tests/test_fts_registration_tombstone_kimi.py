"""FTS rebuild registration must account for active catalog tombstones."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from memfw_catalog import CatalogBuilder, retrieval_health

import memfw.core.catalog_admit as catalog_admit
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.index.readonly import search_vault


def _repository(tmp_path: Path) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add(
        "Kept",
        "sharedneedle kept body",
        memory_id="kept",
        tenant="tenant-a",
        privacy="public",
    )
    repository.add(
        "Withdrawn",
        "sharedneedle withdrawn body",
        memory_id="withdrawn",
        tenant="tenant-a",
        privacy="public",
    )
    return repository


def _catalog(repository: Repository, database: Path, *, withdrawn: bool) -> None:
    CatalogBuilder(repository.root).build(database)
    if withdrawn:
        with sqlite3.connect(database) as connection:
            connection.execute(
                "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
                ("mem:withdrawn", "deleted", "2026-01-02T00:00:00Z"),
            )


def _ids(payload: dict[str, Any]) -> list[str]:
    return [str(item["id"]) for item in payload["results"]]


def test_rebuild_registration_skips_tombstoned_documents(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository = _repository(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    _catalog(repository, database, withdrawn=True)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    index = MemoryIndex(repository.index_path)

    count = index.rebuild(repository)

    assert count == 2
    assert {str(row[0]) for row in index.rows()} == {"kept", "withdrawn"}
    row = next(row for row in retrieval_health(database) if row["name"] == "fts")
    assert row["counts"] == {"admitted": 1, "skipped": {"tombstone": 1}}
    assert row["fresh"] is True
    assert _ids(search_vault(repository.root, "sharedneedle", tenant="tenant-a")) == ["kept"]


def test_tombstone_read_failure_preserves_old_index_and_default_off_skips_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository = _repository(tmp_path)
    index = MemoryIndex(repository.index_path)
    index.rebuild(repository)
    before = index.path.read_bytes()
    repository.add(
        "New",
        "newneedle new body",
        memory_id="new",
        tenant="tenant-a",
        privacy="public",
    )
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(tmp_path / "missing.sqlite3"))
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")

    with pytest.raises(RuntimeError, match="catalog tombstones unreadable"):
        index.rebuild(repository)

    assert index.path.read_bytes() == before
    assert index.search("newneedle") == []
    assert [row[0] for row in index.search("sharedneedle")] == ["kept", "withdrawn"]

    database = tmp_path / "catalog.sqlite3"
    _catalog(repository, database, withdrawn=False)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_FTS")

    def unexpected_read(database: str | Path) -> dict[str, Any]:
        raise AssertionError(f"default-off rebuild read tombstones from {database}")

    monkeypatch.setattr(catalog_admit, "active_tombstones", unexpected_read)
    assert index.rebuild(repository) == 3
    assert [row[0] for row in index.search("newneedle")] == ["new"]

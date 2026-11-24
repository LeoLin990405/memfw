"""rev35 build-time registration tests with synthetic vaults only."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from memfw_catalog import CatalogBuilder, retrieval_health
from test_obsidian_projection import _vault

from memfw.core.repository import Repository
from memfw.ports import FixedClock, ProjectionPolicy
from memfw.projection import export_projection, stable_id
from memfw.projections import ObsidianProjector


def _qmd_vault(tmp_path: Path) -> tuple[Path, Path, dict[str, object]]:
    # rev38 fixed-clock requirement: before=wall clock → after=export_projection now;
    # generated_at no longer depends on real time or crosses the 600-second threshold.
    repository = Repository(
        tmp_path / "vault",
        clock=FixedClock(datetime(2026, 11, 23, 1, 0, tzinfo=UTC)).now,
    )
    repository.init()
    relative = "synthetic/memory.md"
    memory_id = stable_id(relative)
    repository.add(
        "Synthetic",
        "registration test",
        memory_id=memory_id,
        tags=[f"fleet_path:{relative}"],
        privacy="public",
    )
    meta: dict[str, object] = {
        "generated_at": "2026-11-24T00:05:00Z",
        "root": "/synthetic/files",
        "stats": {"items": 1},
        "items": [
            {
                "path": relative,
                "lifecycle": "active",
                "privacy": "none",
                "valid_until": None,
                "scope": "shared",
                "sensitivity": "fleet",
            }
        ],
    }
    meta_path = tmp_path / "status" / "memory-meta-index.json"
    meta_path.parent.mkdir(parents=True)
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    return repository.root, meta_path, meta


def test_qmd_export_registers_against_catalog_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, meta_path, meta = _qmd_vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database, meta_index=meta)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))

    result = export_projection(
        root,
        tmp_path / "qmd-out",
        lifecycle_source=meta_path,
        now=datetime(2026, 11, 23, 1, 0, tzinfo=UTC),
    )

    assert result["status"] == "exported"
    row = next(row for row in retrieval_health(database) if row["name"] == "qmd")
    assert row["authority_head"] == result["authority_content_head"]
    assert row["counts"]["admitted"] == result["counts"]["projected"] == 1
    assert row["fresh"] is True
    shadow = next(row for row in retrieval_health(database) if row["name"] == "shadow")
    assert shadow["fresh"] is True


def test_obsidian_build_registers_against_catalog_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(repository.root).build(database)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))

    result = ObsidianProjector(clock=FixedClock(datetime(2026, 1, 1, tzinfo=UTC))).build(
        repository.root,
        tmp_path / "obsidian-out",
        ProjectionPolicy("obsidian-v1"),
    )

    row = next(row for row in retrieval_health(database) if row["name"] == "obsidian")
    assert isinstance(row["authority_head"], str) and len(row["authority_head"]) == 64
    assert row["counts"]["admitted"] == result.manifest.projected
    assert row["counts"]["skipped"] == {
        key: value for key, value in result.manifest.skipped.items() if value
    } | {"unreadable": 0}
    assert row["fresh"] is True


def test_qmd_accounting_mismatch_happens_before_generation_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, meta_path, meta = _qmd_vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database, meta_index=meta)
    with sqlite3.connect(database) as connection:
        connection.execute("DELETE FROM objects WHERE rowid = (SELECT MIN(rowid) FROM objects)")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    out = tmp_path / "must-not-exist"

    with pytest.raises(ValueError, match="projection_accounting_mismatch"):
        export_projection(root, out, lifecycle_source=meta_path)

    assert not out.exists()


def test_bm25s_build_registers_through_optional_adapter_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_adapter_bm25s import _vault as bm25s_vault
    from test_adapter_bm25s import factory

    repository = bm25s_vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(repository.root).build(database)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))

    status = factory({"vault": str(repository.root)}).status()

    row = next(row for row in retrieval_health(database) if row["name"] == "bm25s")
    assert row["counts"]["admitted"] == status["documents"]
    assert row["counts"]["skipped"] == status["skipped"]
    assert row["fresh"] is True


def test_qdrant_sync_registers_through_optional_adapter_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from memfw_adapter_qdrant.sync import sync
    from test_adapter_qdrant import _provider as qdrant_provider
    from test_adapter_qdrant import _vault as qdrant_vault

    class Client:
        def call(self, method, path, body=None, allow_missing=False):
            del allow_missing
            if method == "GET":
                return None
            if "scroll" in path:
                return {"points": [], "next_page_offset": None}
            return {}

    repository = qdrant_vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(repository.root).build(database)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    provider = qdrant_provider(repository, SimpleNamespace(url="http://127.0.0.1"))
    provider.client = Client()
    report = sync(provider)

    assert report.complete
    row = next(row for row in retrieval_health(database) if row["name"] == "qdrant")
    assert row["counts"]["admitted"] == report.upserted + report.unchanged
    assert row["counts"]["skipped"] == report.skipped
    assert row["fresh"] is True


def test_fts_rebuild_registers_after_preflight_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_memory_hybrid import _vault as memory_vault

    from memfw.index import MemoryIndex

    repository = memory_vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(repository.root).build(database)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))

    count = MemoryIndex(repository.index_path).rebuild(repository)

    row = next(row for row in retrieval_health(database) if row["name"] == "fts")
    assert row["counts"] == {"admitted": count, "skipped": {}}
    assert row["embedder_fingerprint"] in {"trigram", "unicode61"}
    assert row["fresh"] is True


def test_hybrid_rebuild_registers_after_preflight_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_memory_hybrid import _vault as memory_vault

    from memfw.memory_hybrid import MemoryHybridRetriever
    from memfw.notes import HashEmbeddingProvider

    repository = memory_vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(repository.root).build(database)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))

    result = MemoryHybridRetriever(repository, embedder=HashEmbeddingProvider(8)).rebuild()

    row = next(row for row in retrieval_health(database) if row["name"] == "hybrid")
    assert row["counts"] == {"admitted": result["files"], "skipped": {}}
    assert row["embedder_fingerprint"] == result["manifest"]["embedding_fingerprint"]
    assert row["fresh"] is True


def test_qmd_authority_mismatch_happens_before_generation_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, meta_path, meta = _qmd_vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database, meta_index=meta)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE meta SET value = ? WHERE key = 'memory_meta_items_sha256'",
            ("c" * 64,),
        )
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    out = tmp_path / "must-not-exist"

    with pytest.raises(ValueError, match="projection_authority_mismatch"):
        export_projection(root, out, lifecycle_source=meta_path)

    assert not out.exists()

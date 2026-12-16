"""QMD catalog admission must honor active catalog tombstones."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import memfw_catalog_contract as catalog
import pytest

from memfw import projection as qmd
from memfw.core import catalog_admit
from memfw.projection import FilterSettings, ProjectionError

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _isolate_qmd_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QMD", raising=False)
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    monkeypatch.setattr(qmd, "_qmd_projection_registration", lambda **_: None)


def _write_vault(root: Path) -> tuple[Path, Path]:
    vault = root / "vault"
    memories = vault / "memories"
    memories.mkdir(parents=True)
    (vault / "vault.yaml").write_text("{}\n", encoding="utf-8")
    items = []
    for memory_id in ("deleted", "kept"):
        rel = f"synthetic/{memory_id}.md"
        (memories / f"{memory_id}.md").write_text(
            f"---\nid: {memory_id}\ntitle: {memory_id}\n"
            "created_at: '2026-11-23T12:00:00Z'\nupdated_at: '2026-11-23T12:00:00Z'\n"
            f"privacy: public\ntags: ['fleet_path:{rel}']\n---\n\n{memory_id} body\n",
            encoding="utf-8",
        )
        items.append({"path": rel, "lifecycle": "active", "privacy": "none"})
    meta = root / "meta.json"
    meta.write_text(
        json.dumps({"generated_at": NOW.isoformat(), "items": items}),
        encoding="utf-8",
    )
    return vault, meta


def _write_catalog(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE tombstones (ref TEXT, reason TEXT, time TEXT, PRIMARY KEY(ref, time))"
        )
        connection.execute(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            ("mem:deleted", "deleted", NOW.isoformat()),
        )


def _enable_catalog(monkeypatch: pytest.MonkeyPatch, database: Path) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))


def _spy_tombstone_reads(monkeypatch: pytest.MonkeyPatch) -> list[str | Path]:
    reads: list[str | Path] = []
    real_active_tombstones = catalog_admit.active_tombstones

    def spy(database: str | Path) -> dict[str, Any]:
        reads.append(database)
        return real_active_tombstones(database)

    monkeypatch.setattr(catalog_admit, "active_tombstones", spy)
    return reads


def test_export_passes_one_tombstone_snapshot_to_build_admit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, meta = _write_vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    _write_catalog(database)
    _enable_catalog(monkeypatch, database)
    reads = _spy_tombstone_reads(monkeypatch)
    seen: dict[str, tuple[Any, Any, Any]] = {}
    real_admit = catalog.admit

    def spy(obj: Any, profile: Any) -> Any:
        verdict = real_admit(obj, profile)
        seen[str(obj.ref)] = (obj, profile, verdict)
        return verdict

    monkeypatch.setattr(catalog, "admit", spy)
    result = qmd.export_projection(vault, tmp_path / "out", lifecycle_source=meta, now=NOW)

    assert result["counts"]["projected"] == 1
    assert result["counts"]["skipped"]["tombstone"] == 1
    assert (vault / "memories" / "deleted.md").is_file()
    exported = Path(result["tree"]) / "files" / "memories"
    assert not (exported / "deleted.md").exists()
    assert (exported / "kept.md").is_file()
    deleted_obj, profile, verdict = seen["mem:deleted"]
    assert deleted_obj.tombstone is not None
    assert str(deleted_obj.tombstone.ref) == "mem:deleted"
    assert profile.stage == "build"
    assert verdict.reason == "tombstone"
    assert len(reads) == 1

    cached = qmd.export_projection(
        vault,
        tmp_path / "out",
        lifecycle_source=meta,
        previous=Path(result["manifest_path"]),
        now=NOW,
    )
    assert cached["status"] == "no_change_fast_path"
    assert len(reads) == 2


def test_resolve_passes_one_tombstone_snapshot_to_resolve_admit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, meta = _write_vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    _write_catalog(database)
    _enable_catalog(monkeypatch, database)
    reads = _spy_tombstone_reads(monkeypatch)
    seen: dict[str, tuple[Any, Any, Any]] = {}
    real_admit = catalog.admit

    def spy(obj: Any, profile: Any) -> Any:
        verdict = real_admit(obj, profile)
        seen[str(obj.ref)] = (obj, profile, verdict)
        return verdict

    monkeypatch.setattr(catalog, "admit", spy)
    payload = qmd.resolve(vault, ["deleted", "kept"], lifecycle_source=meta)
    result = qmd.filter_resolved(payload, FilterSettings(now=NOW))

    assert [record["id"] for record in result["documents"]] == ["kept"]
    assert result["output_meta"]["fail_closed"] is False
    assert result["output_meta"]["filtered_tombstone"] == 1
    deleted_obj, profile, verdict = seen["mem:deleted"]
    assert deleted_obj.tombstone is not None
    assert str(deleted_obj.tombstone.ref) == "mem:deleted"
    assert profile.stage == "resolve"
    assert verdict.reason == "tombstone"
    assert seen["mem:kept"][0].tombstone is None
    assert len(reads) == 1


def test_tombstone_read_failure_fails_export_and_resolve_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, meta = _write_vault(tmp_path)
    _enable_catalog(monkeypatch, tmp_path / "missing.sqlite3")

    with pytest.raises(ProjectionError, match="catalog tombstones unreadable"):
        qmd.export_projection(vault, tmp_path / "out", lifecycle_source=meta, now=NOW)
    assert not (tmp_path / "out").exists()

    payload = qmd.resolve(vault, ["deleted", "kept"], lifecycle_source=meta)
    result = qmd.filter_resolved(payload, FilterSettings(now=NOW))
    assert result["documents"] == []
    assert result["output_meta"]["fail_closed"] is True
    assert result["output_meta"]["fallback_reason"] == "catalog_admission_unavailable"


def test_disabled_qmd_admission_never_reads_tombstones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, meta = _write_vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    _write_catalog(database)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))

    def unexpected_read(database: str | Path) -> dict[str, Any]:
        raise AssertionError(f"legacy QMD read catalog tombstones: {database}")

    monkeypatch.setattr(catalog_admit, "active_tombstones", unexpected_read)
    exported = qmd.export_projection(vault, tmp_path / "out", lifecycle_source=meta, now=NOW)
    assert exported["counts"]["projected"] == 2
    assert "tombstone" not in exported["counts"]["skipped"]

    payload = qmd.resolve(vault, ["deleted", "kept"], lifecycle_source=meta)
    resolved = qmd.filter_resolved(payload, FilterSettings(now=NOW))
    assert [record["id"] for record in resolved["documents"]] == ["deleted", "kept"]
    assert "filtered_tombstone" not in resolved["output_meta"]

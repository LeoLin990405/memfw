"""Export-level regressions for Obsidian catalog tombstones."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import memfw_catalog_contract as catalog
import pytest
from memfw_catalog.builder import CatalogBuilder

from memfw.projections.obsidian import ObsidianProjector


@pytest.fixture(autouse=True)
def _catalog_switches_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_OBSIDIAN", raising=False)
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)


def _write_vault(root: Path) -> None:
    memories = root / "memories"
    memories.mkdir(parents=True)
    (root / "vault.yaml").write_text("legacy_privacy_default: public\n", encoding="utf-8")
    (memories / "gone.md").write_text(
        "---\n"
        "id: gone\n"
        "title: Tombstoned memory\n"
        "privacy: public\n"
        "source: synthetic-source\n"
        "created_at: '2026-11-23T12:00:00Z'\n"
        "updated_at: '2026-11-23T12:00:00Z'\n"
        "---\n\n"
        "TOMBSTONED_BODY_MUST_NOT_EXPORT\n",
        encoding="utf-8",
    )


def _catalog_with_tombstone(root: Path, database: Path) -> None:
    CatalogBuilder(root).build(database)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            ("mem:gone", "deleted", "2026-11-23T13:00:00Z"),
        )


def test_export_excludes_active_tombstone_even_when_source_remains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "vault"
    database = tmp_path / "catalog.sqlite3"
    _write_vault(root)
    _catalog_with_tombstone(root, database)
    assert (root / "memories" / "gone.md").is_file()

    seen: dict[str, Any] = {}
    real_admit = catalog.admit

    def probe(obj: Any, profile: Any) -> Any:
        seen[str(obj.ref)] = obj.tombstone
        return real_admit(obj, profile)

    monkeypatch.setattr(catalog, "admit", probe)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_OBSIDIAN", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    out = tmp_path / "enabled"
    result = ObsidianProjector().build(root, out)

    assert result.manifest.projected == 0
    assert result.manifest.skipped == {"tombstone": 1}
    assert seen["mem:gone"] is not None
    assert seen["mem:gone"].reason == "deleted"
    assert not (out / "memories" / "gone.md").exists()
    assert b"TOMBSTONED_BODY_MUST_NOT_EXPORT" not in b"".join(
        path.read_bytes() for path in out.rglob("*") if path.is_file()
    )

    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_OBSIDIAN")
    legacy_out = tmp_path / "legacy"
    legacy = ObsidianProjector().build(root, legacy_out)
    assert legacy.manifest.projected == 1
    assert "tombstone" not in legacy.manifest.skipped
    assert b"TOMBSTONED_BODY_MUST_NOT_EXPORT" in (legacy_out / "memories" / "gone.md").read_bytes()


def test_tombstone_read_failure_fails_closed_before_export_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "vault"
    _write_vault(root)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_OBSIDIAN", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(tmp_path / "missing.sqlite3"))
    out = tmp_path / "board"

    with pytest.raises(sqlite3.OperationalError):
        ObsidianProjector().build(root, out)

    assert not out.exists()

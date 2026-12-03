"""Regression tests for rev5 Codex re-audit N4 (WAL/SHM) and N5 (symlink index)."""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from memfw.context import DEGRADED_INDEX_UNAVAILABLE
from memfw.core.repository import Repository
from memfw.memory_hybrid import MemoryHybridRetriever
from memfw.notes.index import HashEmbeddingProvider
from memfw.runtime import build_runtime


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))


NOW = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)


def _make_vault(
    tmp_path: Path,
    *,
    extended: bool = True,
    recall: bool = True,
    metering: bool = False,
    usage_enabled: bool = False,
    record_access: bool = True,
) -> Repository:
    root = tmp_path / "vault"
    repo = Repository(root, clock=lambda: NOW)
    repo.init()
    cfg = repo.read_config()
    cfg["runtime"] = {
        "record_access": record_access,
        "usage": {"enabled": usage_enabled},
        "context": {
            "extended": extended,
            "recall": recall,
            "metering": metering,
        },
    }
    repo.configure(cfg)
    return repo


def _switch_to_clean_wal(db_path: Path) -> None:
    """Switch SQLite database to WAL mode, checkpoint cleanly, and close without sidecars."""

    conn = sqlite3.connect(db_path)
    try:
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        assert str(mode).lower() == "wal"
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()
    assert not Path(f"{db_path}-wal").exists()
    assert not Path(f"{db_path}-shm").exists()


def _vault_snapshot(root: Path) -> tuple[dict[str, tuple[str, int]], list[str], int]:
    """Snapshot file contents/mtimes, top-level dir entries, and root dir mtime_ns."""

    files: dict[str, tuple[str, int]] = {}
    for dirpath, _dirnames, filenames in os.walk(root):
        for filename in sorted(filenames):
            full = Path(dirpath) / filename
            rel = str(full.relative_to(root))
            digest = hashlib.sha256(full.read_bytes()).hexdigest()
            files[rel] = (digest, full.stat().st_mtime_ns)
    entries = sorted(p.name for p in root.iterdir())
    root_mtime_ns = root.stat().st_mtime_ns
    return files, entries, root_mtime_ns


# --- N4: strict no-side-effect SQLite reads for read-only recall --------------


def test_n4_wal_fts_index_no_sidecar_or_dir_mtime_change(tmp_path: Path) -> None:
    """Cleanly-closed WAL index.sqlite3 returns cards with zero WAL/SHM or mtime drift."""

    repo = _make_vault(tmp_path, extended=True, recall=True, metering=False, record_access=True)
    repo.add(
        "Wal Orchid Entry",
        "synthetic-n4-wal-fts shared memory body",
        memory_id="m-n4-fts",
        privacy="shared",
    )
    rt = build_runtime(repo.root, clearance=frozenset({"public", "shared"}))
    rt.ensure_index()
    assert repo.index_path.is_file()

    _switch_to_clean_wal(repo.index_path)

    # Bump memories/ dir mtime past index.sqlite3 so is_search_index_fresh exercises _indexed_ids.
    idx_mtime = repo.index_path.stat().st_mtime
    os.utime(repo.memories_dir, (idx_mtime + 10.0, idx_mtime + 10.0))

    before_files, before_entries, before_mtime = _vault_snapshot(repo.root)

    payload = rt.memory_context(
        v=2,
        phase="query",
        query="synthetic-n4-wal-fts",
        now=NOW,
    )
    slot = payload["slots"][0]
    assert slot["name"] == "recall"
    assert slot.get("degraded") is None
    assert [entry["id"] for entry in slot["entries"]] == ["m-n4-fts"]

    assert not Path(f"{repo.index_path}-wal").exists()
    assert not Path(f"{repo.index_path}-shm").exists()

    after_files, after_entries, after_mtime = _vault_snapshot(repo.root)
    assert after_entries == before_entries
    assert after_mtime == before_mtime
    assert after_files == before_files


def test_n4_wal_hybrid_and_entities_index_no_sidecar_or_dir_mtime_change(tmp_path: Path) -> None:
    """Cleanly-closed WAL hybrid, FTS, and entities DBs create zero sidecars."""

    repo = _make_vault(tmp_path, extended=True, recall=True, metering=False, record_access=True)
    repo.add(
        "Zephyr Hybrid Record",
        "synthetic-n4-wal-hybrid ZephyrEngine shared architecture note",
        memory_id="m-n4-hybrid",
        privacy="shared",
    )
    embedder = HashEmbeddingProvider(dimension=32)
    hybrid = MemoryHybridRetriever(repo, embedder=embedder, entity_enabled=True)
    hybrid.rebuild()

    rt = build_runtime(
        repo.root,
        embedder=embedder,
        entity_enabled=True,
        clearance=frozenset({"public", "shared"}),
    )
    rt.ensure_index()

    hybrid_db = repo.root / ".memory-hybrid.sqlite"
    entities_db = repo.root / ".memory-entities.sqlite"
    assert repo.index_path.is_file()
    assert hybrid_db.is_file()
    assert entities_db.is_file()

    _switch_to_clean_wal(repo.index_path)
    _switch_to_clean_wal(hybrid_db)
    _switch_to_clean_wal(entities_db)

    before_files, before_entries, before_mtime = _vault_snapshot(repo.root)

    payload = rt.memory_context(
        v=2,
        phase="query",
        query="ZephyrEngine synthetic-n4-wal-hybrid",
        now=NOW,
    )
    slot = payload["slots"][0]
    assert slot["name"] == "recall"
    assert slot.get("degraded") is None
    assert [entry["id"] for entry in slot["entries"]] == ["m-n4-hybrid"]

    # Confirm hybrid actually queried the WAL .memory-hybrid.sqlite under read_only=True.
    ro_recall = rt.recall_query(
        "ZephyrEngine synthetic-n4-wal-hybrid",
        policy="compat_fts",
        read_only=True,
    )
    assert "hybrid" in ro_recall["recall"]["providers"]
    assert "fts" in ro_recall["recall"]["providers"]

    for db_path in (repo.index_path, hybrid_db, entities_db):
        assert not Path(f"{db_path}-wal").exists()
        assert not Path(f"{db_path}-shm").exists()

    after_files, after_entries, after_mtime = _vault_snapshot(repo.root)
    assert after_entries == before_entries
    assert after_mtime == before_mtime
    assert after_files == before_files


def test_n4_active_nonempty_wal_sidecar_degrades_safely_without_shm(tmp_path: Path) -> None:
    """Active non-empty -wal sidecar degrades recall to index_unavailable without creating -shm."""

    repo = _make_vault(tmp_path, extended=True, recall=True, metering=False, record_access=True)
    repo.add(
        "Uncheckpointed Entry",
        "synthetic-n4-active-wal shared body",
        memory_id="m-n4-active-wal",
        privacy="shared",
    )
    rt = build_runtime(repo.root, clearance=frozenset({"public", "shared"}))
    rt.ensure_index()

    # Produce a real non-empty WAL sidecar, then close cleanly and restore only the -wal file
    # (no -shm file present) to simulate uncheckpointed frames on disk.
    conn = sqlite3.connect(repo.index_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("UPDATE memory_rows SET summary = 'uncheckpointed-wal-frame'")
        conn.commit()
        wal_path = Path(f"{repo.index_path}-wal")
        assert wal_path.is_file()
        wal_bytes = wal_path.read_bytes()
        assert len(wal_bytes) > 0
    finally:
        conn.close()

    shm_path = Path(f"{repo.index_path}-shm")
    assert not shm_path.exists()
    wal_path.write_bytes(wal_bytes)
    assert wal_path.stat().st_size > 0

    before_files, before_entries, before_mtime = _vault_snapshot(repo.root)

    payload = rt.memory_context(
        v=2,
        phase="query",
        query="synthetic-n4-active-wal",
        now=NOW,
    )
    slot = payload["slots"][0]
    assert slot["name"] == "recall"
    assert slot["degraded"] == DEGRADED_INDEX_UNAVAILABLE
    assert slot["entries"] == []
    assert not shm_path.exists()

    after_files, after_entries, after_mtime = _vault_snapshot(repo.root)
    assert after_entries == before_entries
    assert after_mtime == before_mtime
    assert after_files == before_files


def test_n4_active_wal_hybrid_degrades_hybrid_without_shm_or_vault_lock(tmp_path: Path) -> None:
    """Active non-empty .memory-hybrid.sqlite-wal degrades hybrid cleanly without -shm or lock."""

    repo = _make_vault(tmp_path, extended=True, recall=True, metering=False, record_access=True)
    repo.add(
        "Hybrid Active Wal Note",
        "synthetic-n4-hybrid-active-wal shared body",
        memory_id="m-n4-hyb-wal",
        privacy="shared",
    )
    embedder = HashEmbeddingProvider(dimension=32)
    hybrid = MemoryHybridRetriever(repo, embedder=embedder, entity_enabled=True)
    hybrid.rebuild()

    rt = build_runtime(
        repo.root,
        embedder=embedder,
        entity_enabled=True,
        clearance=frozenset({"public", "shared"}),
    )
    rt.ensure_index()

    hybrid_db = repo.root / ".memory-hybrid.sqlite"
    conn = sqlite3.connect(hybrid_db)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("UPDATE notes SET title = 'changed-in-wal'")
        conn.commit()
        wal_path = Path(f"{hybrid_db}-wal")
        assert wal_path.is_file()
        wal_bytes = wal_path.read_bytes()
        assert len(wal_bytes) > 0
    finally:
        conn.close()

    shm_path = Path(f"{hybrid_db}-shm")
    assert not shm_path.exists()
    wal_path.write_bytes(wal_bytes)
    assert wal_path.stat().st_size > 0

    # Remove any lock file created during setup so we verify read-only recall does not recreate it.
    lock_path = repo.root / ".memfw.lock"
    lock_path.unlink(missing_ok=True)

    before_files, before_entries, before_mtime = _vault_snapshot(repo.root)

    payload = rt.memory_context(
        v=2,
        phase="query",
        query="synthetic-n4-hybrid-active-wal",
        now=NOW,
    )
    slot = payload["slots"][0]
    assert slot["name"] == "recall"
    assert slot.get("degraded") is None
    assert [entry["id"] for entry in slot["entries"]] == ["m-n4-hyb-wal"]
    assert not shm_path.exists()
    assert not lock_path.exists()

    after_files, after_entries, after_mtime = _vault_snapshot(repo.root)
    assert after_entries == before_entries
    assert after_mtime == before_mtime
    assert after_files == before_files


def test_n4_delete_mode_indexes_return_cards_with_zero_side_effects(tmp_path: Path) -> None:
    """Default DELETE-mode FTS + hybrid + entities indexes return cards with zero side effects."""

    repo = _make_vault(tmp_path, extended=True, recall=True, metering=False, record_access=True)
    repo.add(
        "Aurora Delete Mode",
        "synthetic-n4-delete AuroraCore shared content",
        memory_id="m-n4-delete",
        privacy="shared",
    )
    embedder = HashEmbeddingProvider(dimension=32)
    hybrid = MemoryHybridRetriever(repo, embedder=embedder, entity_enabled=True)
    hybrid.rebuild()

    rt = build_runtime(
        repo.root,
        embedder=embedder,
        entity_enabled=True,
        clearance=frozenset({"public", "shared"}),
    )
    rt.ensure_index()

    before_files, before_entries, before_mtime = _vault_snapshot(repo.root)

    payload = rt.memory_context(
        v=2,
        phase="query",
        query="AuroraCore synthetic-n4-delete",
        now=NOW,
    )
    slot = payload["slots"][0]
    assert slot["name"] == "recall"
    assert slot.get("degraded") is None
    assert [entry["id"] for entry in slot["entries"]] == ["m-n4-delete"]

    after_files, after_entries, after_mtime = _vault_snapshot(repo.root)
    assert after_entries == before_entries
    assert after_mtime == before_mtime
    assert after_files == before_files


# --- N5: normal recall_query preserves symlinked index.sqlite3 ----------------


def test_n5_symlink_index_preserved_by_normal_recall_and_degraded_by_context_recall(
    tmp_path: Path,
) -> None:
    """Normal recall_query preserves symlinked index; context recall degrades safely."""

    repo = _make_vault(
        tmp_path,
        extended=False,
        recall=False,
        metering=False,
        record_access=False,
    )
    repo.add(
        "Symlink Compatible Note",
        "synthetic-n5-symlink shared body",
        memory_id="m-n5-sym",
        privacy="shared",
    )

    rt_off = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    rt_off.ensure_index()
    assert repo.index_path.is_file() and not repo.index_path.is_symlink()

    external_dir = tmp_path / "external_store"
    external_dir.mkdir()
    external_index = external_dir / "shared-index.sqlite3"
    shutil.move(str(repo.index_path), str(external_index))
    repo.index_path.symlink_to(external_index)

    assert repo.index_path.is_symlink()
    assert os.readlink(repo.index_path) == str(external_index)
    target_digest_before = hashlib.sha256(external_index.read_bytes()).hexdigest()

    # With context switches OFF, normal recall_query reads through the symlink and preserves it.
    res = rt_off.recall_query("synthetic-n5-symlink", policy="compat_fts")
    assert [row["id"] for row in res["results"]] == ["m-n5-sym"]
    assert repo.index_path.is_symlink()
    assert os.readlink(repo.index_path) == str(external_index)
    assert repo.index_path.resolve() == external_index.resolve()
    assert hashlib.sha256(external_index.read_bytes()).hexdigest() == target_digest_before

    # With context extended=True, recall=True, context recall degrades and preserves symlink.
    cfg = repo.read_config()
    cfg["runtime"]["context"]["extended"] = True
    cfg["runtime"]["context"]["recall"] = True
    repo.configure(cfg)

    rt_on = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    payload = rt_on.memory_context(
        v=2,
        phase="query",
        query="synthetic-n5-symlink",
        now=NOW,
    )
    slot = payload["slots"][0]
    assert slot["name"] == "recall"
    assert slot["degraded"] == DEGRADED_INDEX_UNAVAILABLE
    assert slot["entries"] == []
    assert repo.index_path.is_symlink()
    assert os.readlink(repo.index_path) == str(external_index)
    assert hashlib.sha256(external_index.read_bytes()).hexdigest() == target_digest_before

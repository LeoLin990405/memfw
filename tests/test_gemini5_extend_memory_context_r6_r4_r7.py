"""Regression tests for D19-R4 (strict_readonly catalog) and D19-R7 (WAL open-question)."""

from __future__ import annotations

import os
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from memfw_catalog.registration import projection_health, record_projection, retrieval_health
from memfw_catalog.store import create_schema

from memfw.core.catalog_admit import active_tombstones, registered_projection_health
from memfw.core.epistemic import OPEN_QUESTION_TYPE
from memfw.core.repository import Repository
from memfw.index import MemoryIndex, readonly
from memfw.memory_hybrid import MemoryHybridRetriever
from memfw.recall import CONFLICTED_LABEL, FilterPolicy
from memfw.recall import builtin as recall_builtin
from memfw.recall.builtin import (
    _indexed_question_ids,
    open_question_index,
    open_question_labels_for,
    open_questions,
)
from memfw.runtime import build_runtime

NOW = datetime(2026, 12, 3, 8, 0, tzinfo=UTC)
CONCEPT = "concept:service-port"
QUESTION_ID = "q-port-conflict"


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))


def _dir_snapshot(directory: Path) -> tuple[list[str], int]:
    entries = sorted(p.name for p in directory.iterdir())
    return entries, directory.stat().st_mtime_ns


def _make_catalog_with_uncheckpointed_wal(
    tmp_path: Path,
    *,
    tombstone_ref: str = "mem:m-tombstoned",
    keep_shm: bool = False,
) -> Path:
    """Create a real WAL-mode catalog DB with non-empty uncheckpointed -wal and optional -shm."""
    src_dir = tmp_path / "catalog_src"
    src_dir.mkdir(parents=True, exist_ok=True)
    src_db = src_dir / "catalog.sqlite3"

    conn = sqlite3.connect(src_db)
    try:
        create_schema(conn)
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('authority_head', 'head-1')"
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.commit()
    finally:
        conn.close()

    record_projection(
        src_db,
        name="fts",
        kind_set=("memory",),
        authority_head="head-1",
        embedder_fingerprint="none",
        counts={"admitted": 0, "skipped": {}},
        status="ok",
    )

    # Open a writer with autocheckpoint disabled so newly committed tombstone stays in -wal.
    writer = sqlite3.connect(src_db)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            (tombstone_ref, "superseded", "2026-12-03T07:00:00+00:00"),
        )
        writer.commit()

        # Copy DB + non-empty -wal into target dir WITHOUT -shm (unless requested) so any
        # ?mode=ro SQLite open would visibly materialize a brand new -shm file on disk.
        wal_src = Path(f"{src_db}-wal")
        assert wal_src.exists() and wal_src.stat().st_size > 0

        target_dir = tmp_path / "catalog_live"
        target_dir.mkdir(parents=True, exist_ok=True)
        target_db = target_dir / "catalog.sqlite3"
        shutil.copy2(src_db, target_db)
        shutil.copy2(wal_src, Path(f"{target_db}-wal"))
        if keep_shm and Path(f"{src_db}-shm").exists():
            shutil.copy2(Path(f"{src_db}-shm"), Path(f"{target_db}-shm"))
    finally:
        writer.close()

    assert Path(f"{target_db}-wal").stat().st_size > 0
    if not keep_shm:
        assert not Path(f"{target_db}-shm").exists()
    return target_db


def _make_clean_catalog(tmp_path: Path, *, tombstone_ref: str = "mem:m-tombstoned") -> Path:
    db_dir = tmp_path / "catalog_clean"
    db_dir.mkdir(parents=True, exist_ok=True)
    db_path = db_dir / "catalog.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        create_schema(conn)
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('authority_head', 'head-1')"
        )
        conn.execute(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            (tombstone_ref, "superseded", "2026-12-03T07:00:00+00:00"),
        )
        conn.commit()
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()
    record_projection(
        db_path,
        name="fts",
        kind_set=("memory",),
        authority_head="head-1",
        embedder_fingerprint="none",
        counts={"admitted": 0, "skipped": {}},
        status="ok",
    )
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()
    assert not Path(f"{db_path}-wal").exists()
    assert not Path(f"{db_path}-shm").exists()
    return db_path


def _make_vault_with_memories(tmp_path: Path) -> Repository:
    repo = Repository(tmp_path / "vault", clock=lambda: NOW)
    repo.init()
    repo.add("Active Memory", "alpha searchable body", memory_id="m-active")
    repo.add("Tombstoned Memory", "alpha searchable tombstoned body", memory_id="m-tombstoned")
    MemoryIndex(repo.index_path).rebuild(repo)
    # Leave vault index cleanly checkpointed without sidecars so immutable=True can open it.
    conn = sqlite3.connect(repo.index_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()
    assert not Path(f"{repo.index_path}-wal").exists()
    assert not Path(f"{repo.index_path}-shm").exists()
    return repo


# ---------------------------------------------------------------------------
# D19-R4: Catalog admission & health checks under strict_readonly
# ---------------------------------------------------------------------------


def test_r4_projection_and_retrieval_health_strict_readonly_refuses_active_wal(
    tmp_path: Path,
) -> None:
    catalog_db = _make_catalog_with_uncheckpointed_wal(tmp_path)
    before = _dir_snapshot(catalog_db.parent)

    proj_strict = projection_health(catalog_db, strict_readonly=True)
    ret_strict = retrieval_health(catalog_db, include_placement=False, strict_readonly=True)
    reg_strict = registered_projection_health(catalog_db, strict_readonly=True)

    after = _dir_snapshot(catalog_db.parent)
    assert after == before
    assert not Path(f"{catalog_db}-shm").exists()

    for rows in (proj_strict, ret_strict, reg_strict):
        assert len(rows) == 1
        assert rows[0]["fresh"] is False
        assert rows[0]["healthy"] is False
        assert rows[0]["status"] == "unavailable"

    # Ordinary strict_readonly=False continues to read projections from the active WAL DB.
    proj_normal = projection_health(catalog_db, strict_readonly=False)
    assert any(row["name"] == "fts" and row["status"] == "ok" for row in proj_normal)


def test_r4_active_tombstones_strict_readonly_refuses_active_wal_without_shm(
    tmp_path: Path,
) -> None:
    catalog_db = _make_catalog_with_uncheckpointed_wal(tmp_path)
    before = _dir_snapshot(catalog_db.parent)

    with pytest.raises(sqlite3.Error):
        active_tombstones(catalog_db, strict_readonly=True)

    after = _dir_snapshot(catalog_db.parent)
    assert after == before
    assert not Path(f"{catalog_db}-shm").exists()

    # Ordinary strict_readonly=False reads the uncheckpointed WAL tombstone normally.
    tombstones = active_tombstones(catalog_db, strict_readonly=False)
    assert "mem:m-tombstoned" in tombstones


def test_r4_search_vault_immutable_fails_closed_on_active_wal_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault_with_memories(tmp_path)
    catalog_db = _make_catalog_with_uncheckpointed_wal(tmp_path)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(catalog_db))

    before = _dir_snapshot(catalog_db.parent)
    strict_payload = readonly.search_vault(repo.root, "alpha", immutable=True)
    after = _dir_snapshot(catalog_db.parent)

    assert after == before
    assert not Path(f"{catalog_db}-shm").exists()
    assert strict_payload["degraded"] is True
    assert "catalog_admission_unavailable" in strict_payload["errors"]
    assert strict_payload["results"] == []

    # Ordinary immutable=False succeeds and excludes the tombstoned memory.
    normal_payload = readonly.search_vault(repo.root, "alpha", immutable=False)
    assert normal_payload["degraded"] is False
    ids = [item["id"] for item in normal_payload["results"]]
    assert ids == ["m-active"]


def test_r4_memory_hybrid_read_only_fails_closed_on_active_wal_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault_with_memories(tmp_path)
    catalog_db = _make_catalog_with_uncheckpointed_wal(tmp_path)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(catalog_db))

    doc_active = repo.get("m-active")
    doc_tombstoned = repo.get("m-tombstoned")

    before = _dir_snapshot(catalog_db.parent)
    retriever_ro = MemoryHybridRetriever(repo, read_only=True)
    assert retriever_ro._is_document_visible(doc_active, include_history=False, as_of=None) is False
    assert (
        retriever_ro._is_document_visible(doc_tombstoned, include_history=False, as_of=None)
        is False
    )
    assert (
        MemoryHybridRetriever._visible(
            doc_active, include_history=False, as_of=None, strict_readonly=True
        )
        is False
    )
    after = _dir_snapshot(catalog_db.parent)

    assert after == before
    assert not Path(f"{catalog_db}-shm").exists()

    # Non-read_only retriever still uses ordinary active WAL read and filters only tombstoned doc.
    retriever_rw = MemoryHybridRetriever(repo, read_only=False)
    assert retriever_rw._is_document_visible(doc_active, include_history=False, as_of=None) is True
    assert (
        retriever_rw._is_document_visible(doc_tombstoned, include_history=False, as_of=None)
        is False
    )


def test_r4_symlink_catalog_refused_under_strict_readonly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault_with_memories(tmp_path)
    clean_db = _make_clean_catalog(tmp_path)
    link_dir = tmp_path / "catalog_link"
    link_dir.mkdir(parents=True, exist_ok=True)
    symlink_db = link_dir / "catalog.sqlite3"
    symlink_db.symlink_to(clean_db)

    before_clean = _dir_snapshot(clean_db.parent)
    before_link = _dir_snapshot(link_dir)

    proj = projection_health(symlink_db, strict_readonly=True)
    assert len(proj) == 1
    assert proj[0]["healthy"] is False
    assert proj[0]["fresh"] is False
    assert proj[0]["status"] == "unavailable"

    with pytest.raises(sqlite3.Error):
        active_tombstones(symlink_db, strict_readonly=True)

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(symlink_db))
    payload = readonly.search_vault(repo.root, "alpha", immutable=True)
    assert payload["degraded"] is True
    assert "catalog_admission_unavailable" in payload["errors"]
    assert payload["results"] == []

    assert _dir_snapshot(clean_db.parent) == before_clean
    assert _dir_snapshot(link_dir) == before_link


def test_r4_context_query_recall_with_active_wal_catalog_no_shm_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault_with_memories(tmp_path)
    cfg = repo.read_config()
    cfg["runtime"] = {"context": {"extended": True, "recall": True}}
    repo.configure(cfg)
    # M1 (r22) positive control: without catalog admission the same recall slot
    # returns the active memory under the real ``entries`` key, so the
    # fail-closed assertions below cannot pass vacuously.
    control = build_runtime(repo.root).memory_context(
        800,
        v=2,
        phase="query",
        query="alpha",
        slots=["recall"],
        now=NOW,
    )
    control_slot = next(slot for slot in control["slots"] if slot["name"] == "recall")
    assert "m-active" in [item["id"] for item in control_slot["entries"]]
    # Re-checkpoint index after config write just in case
    catalog_db = _make_catalog_with_uncheckpointed_wal(tmp_path)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(catalog_db))
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_RECALL", "1")

    rt = build_runtime(repo.root)
    before_cat = _dir_snapshot(catalog_db.parent)
    before_vault = _dir_snapshot(repo.root)
    res = rt.memory_context(
        800,
        v=2,
        phase="query",
        query="alpha",
        slots=["recall"],
        now=NOW,
    )
    after_cat = _dir_snapshot(catalog_db.parent)
    after_vault = _dir_snapshot(repo.root)

    assert after_cat == before_cat
    assert not Path(f"{catalog_db}-shm").exists()
    assert after_vault == before_vault
    recall_slot = next(slot for slot in res["slots"] if slot["name"] == "recall")
    # Fail-closed: neither active nor tombstoned memory leaks through active-WAL catalog
    item_ids = [item["id"] for item in recall_slot["entries"]]
    assert "m-tombstoned" not in item_ids
    assert "m-active" not in item_ids


# ---------------------------------------------------------------------------
# D19-R7: Ordinary recall uses valid WAL index for open-questions without scan
# ---------------------------------------------------------------------------


def _make_vault_with_25_memories_and_wal_index(
    tmp_path: Path,
) -> tuple[Repository, sqlite3.Connection]:
    """Create 25 memories (24 regular + 1 open-question) and an active uncheckpointed WAL index."""
    repo = Repository(tmp_path / "vault_r7", clock=lambda: NOW)
    repo.init()
    for i in range(24):
        about = [CONCEPT] if i < 2 else [f"concept:other-{i}"]
        repo.add(
            f"Memory {i}",
            f"Synthetic body for memory number {i}",
            memory_id=f"m-{i:02d}",
            about=about,
        )
    repo.add(
        "Port conflict question",
        "Which port should the service bind?",
        memory_id=QUESTION_ID,
        memory_type=OPEN_QUESTION_TYPE,
        about=[CONCEPT],
        open_question={"question": "Which port?", "conflicts": ["m-00"]},
    )
    MemoryIndex(repo.index_path).rebuild(repo)

    # Checkpoint main DB with QUESTION_ID temporarily absent from open-question rows,
    # then restore QUESTION_ID inside an uncheckpointed WAL transaction so only a reader
    # that genuinely reads the active WAL (?mode=ro, NOT immutable=1) can see it.
    prep = sqlite3.connect(repo.index_path)
    try:
        prep.execute(
            "UPDATE memory_access SET memory_type = 'fact' WHERE id = ?",
            (QUESTION_ID,),
        )
        prep.commit()
        prep.execute("PRAGMA journal_mode=WAL")
        prep.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        prep.commit()
    finally:
        prep.close()

    # Open a writer with autocheckpoint disabled and commit the real open-question row in -wal.
    writer = sqlite3.connect(repo.index_path)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute(
        "UPDATE memory_access SET memory_type = ? WHERE id = ?",
        (OPEN_QUESTION_TYPE, QUESTION_ID),
    )
    writer.commit()

    wal_path = Path(f"{repo.index_path}-wal")
    assert wal_path.exists() and wal_path.stat().st_size > 0
    return repo, writer


def test_r7_ordinary_recall_uses_active_wal_index_without_directory_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, writer = _make_vault_with_25_memories_and_wal_index(tmp_path)
    try:
        memories_dir = (repo.root / "memories").resolve()

        def _forbid_scan(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("ordinary recall must not scan memories/ when WAL index is valid")

        monkeypatch.setattr(recall_builtin, "_scanned_question_ids", _forbid_scan)
        real_glob = Path.glob

        def _guarded_glob(self: Path, pattern: str, *args: Any, **kwargs: Any) -> Any:
            if self.resolve() == memories_dir:
                raise AssertionError(f"unexpected Path.glob on memories/: {pattern}")
            return real_glob(self, pattern, *args, **kwargs)

        monkeypatch.setattr(Path, "glob", _guarded_glob)
        real_scandir = os.scandir

        def _guarded_scandir(path: Any = ".") -> Any:
            if Path(path).resolve() == memories_dir:
                raise AssertionError(f"unexpected os.scandir on memories/: {path}")
            return real_scandir(path)

        monkeypatch.setattr(os, "scandir", _guarded_scandir)

        policy = FilterPolicy.compat_fts(tenant="")
        q_docs = open_questions(repo, policy, now=NOW, strict_readonly=False)
        assert [doc.id for doc in q_docs] == [QUESTION_ID]

        q_index = open_question_index(repo, policy, now=NOW, strict_readonly=False)
        assert q_index.conflicted == {"m-00"}

        labels = open_question_labels_for(
            repo, ["m-00", "m-01", "m-05"], policy, now=NOW, strict_readonly=False
        )
        assert labels["m-00"] == (f"open_question:{QUESTION_ID}", CONFLICTED_LABEL)
        assert labels["m-01"] == (f"open_question:{QUESTION_ID}",)
        assert "m-05" not in labels
    finally:
        writer.close()


def test_r7_ordinary_recall_uses_valid_symlink_index_without_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, writer = _make_vault_with_25_memories_and_wal_index(tmp_path)
    try:
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.commit()
    finally:
        writer.close()

    external_dir = tmp_path / "external_idx"
    external_dir.mkdir()
    real_index = external_dir / "index.sqlite3"
    shutil.move(str(repo.index_path), str(real_index))
    repo.index_path.symlink_to(real_index)

    def _forbid_scan(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("ordinary recall must use valid symlinked index without scanning")

    monkeypatch.setattr(recall_builtin, "_scanned_question_ids", _forbid_scan)

    policy = FilterPolicy.compat_fts(tenant="")
    assert _indexed_question_ids(repo, "", strict_readonly=False) == [QUESTION_ID]
    labels = open_question_labels_for(repo, ["m-00"], policy, now=NOW, strict_readonly=False)
    assert labels["m-00"] == (f"open_question:{QUESTION_ID}", CONFLICTED_LABEL)

    # Under strict_readonly=True, symlinked index is refused without creating sidecars.
    before = _dir_snapshot(external_dir)
    assert _indexed_question_ids(repo, "", strict_readonly=True) is None
    assert _dir_snapshot(external_dir) == before


def test_r7_strict_readonly_refuses_active_wal_without_creating_shm(tmp_path: Path) -> None:
    repo, writer = _make_vault_with_25_memories_and_wal_index(tmp_path)
    try:
        # Copy the vault index + non-empty -wal into a second vault without -shm
        # so any ?mode=ro open would materialize a new -shm file.
        wal_src = Path(f"{repo.index_path}-wal")
        strict_repo = Repository(tmp_path / "vault_r7_strict", clock=lambda: NOW)
        strict_repo.init()
        shutil.copy2(repo.index_path, strict_repo.index_path)
        shutil.copy2(wal_src, Path(f"{strict_repo.index_path}-wal"))
        for md in (repo.root / "memories").glob("*.md"):
            shutil.copy2(md, strict_repo.root / "memories" / md.name)
    finally:
        writer.close()

    assert Path(f"{strict_repo.index_path}-wal").stat().st_size > 0
    assert not Path(f"{strict_repo.index_path}-shm").exists()

    before = _dir_snapshot(strict_repo.root)
    assert _indexed_question_ids(strict_repo, "", strict_readonly=True) is None
    policy = FilterPolicy.compat_fts(tenant="")
    labels = open_question_labels_for(
        strict_repo, ["m-00"], policy, now=NOW, strict_readonly=True
    )
    after = _dir_snapshot(strict_repo.root)

    assert after == before
    assert not Path(f"{strict_repo.index_path}-shm").exists()
    # Even when WAL index is refused, strict_readonly produces accurate labels via fallback scan
    # without touching disk.
    assert labels["m-00"] == (f"open_question:{QUESTION_ID}", CONFLICTED_LABEL)

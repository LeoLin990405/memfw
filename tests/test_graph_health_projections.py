"""Unit and integration tests for read-only graph health projection loaders."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from memfw.core.local_data import vault_identity
from memfw.core.repository import Repository
from memfw.edges import (
    SCHEMA_VERSION,
    SqliteProjectionStore,
    projection_path,
)
from memfw.edges import (
    rebuild as rebuild_typed_edges,
)
from memfw.graph_health.metrics import EXIT_OK, EXIT_UNAVAILABLE, SCHEMA
from memfw.graph_health.projections import (
    DEFAULT_RELATED_DB,
    load_related_projection,
    load_scoped_memory_nodes,
    load_typed_projection,
    open_projection_sqlite_readonly,
    run_graph_health,
)
from memfw.related import RelatedIndex


def _dir_snapshot(root: Path) -> dict[str, tuple[str, int, int]]:
    """Capture file list, content/target digest, mode, and mtime_ns recursively."""
    if not root.exists():
        return {}
    snap: dict[str, tuple[str, int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        rel_dir = base.relative_to(root).as_posix()
        st_dir = os.lstat(base)
        snap[f"D:{rel_dir}"] = ("dir", st_dir.st_mode, st_dir.st_mtime_ns)
        for name in filenames:
            path = base / name
            rel = path.relative_to(root).as_posix()
            st = os.lstat(path)
            if path.is_symlink():
                digest = f"symlink:{os.readlink(path)}"
            else:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            snap[f"F:{rel}"] = (digest, st.st_mode, st.st_mtime_ns)
    return snap


def _build_typed(repo: Repository, home: Path) -> Path:
    path = projection_path(repo.root, home=home)
    store = SqliteProjectionStore(
        path,
        forbid=repo.root,
        identity=vault_identity(repo),
    )
    rebuild_typed_edges(repo, store=store)
    return path


def _build_related(repo: Repository, db_path: Path) -> Path:
    RelatedIndex(db_path).rebuild_memory(repo)
    return db_path


def _remove_lock(repo: Repository) -> None:
    lock = repo.root / ".memfw.lock"
    if lock.exists():
        lock.unlink()


def _make_known_vault(tmp_path: Path) -> tuple[Repository, Path, Path]:
    vault = tmp_path / "vault"
    home = tmp_path / "home"
    rel_dir = tmp_path / "related_dir"
    rel_dir.mkdir()
    related_db = rel_dir / "related.sqlite"

    repo = Repository(vault)
    repo.init()
    repo.add(
        "Alphaone",
        "kestrelone",
        memory_id="m-a",
        memory_type="lesson",
        related=["m-b", "m-c"],
        privacy="shared",
    )
    repo.add(
        "Betatwo",
        "merlintwo",
        memory_id="m-b",
        memory_type="lesson",
        related=["m-c"],
        privacy="shared",
    )
    repo.add(
        "Gammathree",
        "ospreythree",
        memory_id="m-c",
        privacy="shared",
    )
    repo.add(
        "Deltafour",
        "falconfour",
        memory_id="m-d",
        related=["m-e"],
        privacy="shared",
    )
    repo.add(
        "Epsilonfive",
        "harrierfive",
        memory_id="m-e",
        privacy="shared",
    )
    repo.add(
        "Zetasix",
        "sparrowsix",
        memory_id="m-f",
        privacy="shared",
    )
    return repo, home, related_db


def _write_raw_memory(
    repo: Repository,
    memory_id: str,
    *,
    frontmatter_extra: str = "",
    tenant: str | None = None,
    tags: list[str] | None = None,
    body: str = "synthetic memory body",
) -> Path:
    now = "2026-01-01T00:00:00Z"
    lines = [
        "---",
        f"id: {memory_id}",
        f"title: Title {memory_id}",
        "layer: current",
        "tier: hot",
        f"created_at: {now}",
        f"updated_at: {now}",
    ]
    if tenant is not None:
        lines.append(f"tenant: {tenant}")
    if tags is not None:
        lines.append("tags:")
        for tag in tags:
            lines.append(f"  - {tag}")
    if frontmatter_extra:
        lines.append(frontmatter_extra.rstrip("\n"))
    lines.append("---")
    lines.append("")
    lines.append(body)
    lines.append("")
    path = repo.memories_dir / f"{memory_id}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _expected_iso(path: Path) -> str:
    return (
        datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
        .isoformat()
        .replace("+00:00", "Z")
    )


class TestDefaultConstant:
    def test_default_related_db_name(self) -> None:
        assert DEFAULT_RELATED_DB == Path(".memfw-related.sqlite")


class TestReadOnlyStrictness:
    def test_strictly_readonly_normal_and_no_lock_file(self, tmp_path: Path) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        typed_path = _build_typed(repo, home)
        _build_related(repo, related_db)
        _remove_lock(repo)
        assert not (repo.root / ".memfw.lock").exists()

        vault_before = _dir_snapshot(repo.root)
        rel_before = _dir_snapshot(related_db.parent)
        typed_before = _dir_snapshot(typed_path.parent)

        code, payload = run_graph_health(
            repo,
            tenant="",
            clearance=None,
            related_db=related_db,
            home=home,
        )

        assert code == EXIT_OK
        assert payload["schema"] == SCHEMA
        assert payload["projections"]["related"]["status"] == "ok"
        assert payload["projections"]["typed"]["status"] == "ok"
        assert payload["projections"]["related"]["projected_at"] == _expected_iso(related_db)
        assert payload["projections"]["typed"]["projected_at"] == _expected_iso(typed_path)

        assert not (repo.root / ".memfw.lock").exists()
        assert _dir_snapshot(repo.root) == vault_before
        assert _dir_snapshot(related_db.parent) == rel_before
        assert _dir_snapshot(typed_path.parent) == typed_before

    def test_strictly_readonly_with_dummy_wal_sidecars_no_shm_created(
        self, tmp_path: Path
    ) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        typed_path = _build_typed(repo, home)
        _build_related(repo, related_db)
        _remove_lock(repo)

        # Pre-create dummy -wal sidecars next to both projection databases.
        rel_wal = Path(f"{related_db}-wal")
        typed_wal = Path(f"{typed_path}-wal")
        rel_wal.write_bytes(b"")
        typed_wal.write_bytes(b"")

        vault_before = _dir_snapshot(repo.root)
        rel_before = _dir_snapshot(related_db.parent)
        typed_before = _dir_snapshot(typed_path.parent)

        code, payload = run_graph_health(
            repo,
            tenant="",
            clearance=None,
            related_db=related_db,
            home=home,
        )

        assert code == EXIT_OK
        assert payload["projections"]["related"]["status"] == "ok"
        assert payload["projections"]["typed"]["status"] == "ok"
        assert not Path(f"{related_db}-shm").exists()
        assert not Path(f"{typed_path}-shm").exists()
        assert _dir_snapshot(repo.root) == vault_before
        assert _dir_snapshot(related_db.parent) == rel_before
        assert _dir_snapshot(typed_path.parent) == typed_before

    def test_strictly_readonly_with_real_wal_mode_db_no_shm_created(
        self, tmp_path: Path
    ) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        _build_related(repo, related_db)
        typed_path = _build_typed(repo, home)
        _remove_lock(repo)

        # Convert related_db to real WAL mode, checkpoint schema/rows to main DB,
        # then write an uncheckpointed transaction and leave a real -wal sidecar
        # without -shm.
        conn = sqlite3.connect(related_db)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_checkpoint(FULL)")
            conn.execute("CREATE TABLE scratch_wal (k INTEGER)")
            conn.commit()
            # Copy the live -wal bytes before closing cleanly so a real WAL header exists.
            live_wal = Path(f"{related_db}-wal")
            wal_bytes = live_wal.read_bytes() if live_wal.exists() else b""
        finally:
            conn.close()

        # Remove any -shm left by the writer and place the real WAL bytes as -wal.
        shm_path = Path(f"{related_db}-shm")
        if shm_path.exists():
            shm_path.unlink()
        wal_path = Path(f"{related_db}-wal")
        wal_path.write_bytes(wal_bytes if wal_bytes else b"\x37\x7f\x06\x82" + b"\x00" * 28)

        rel_before = _dir_snapshot(related_db.parent)
        vault_before = _dir_snapshot(repo.root)
        typed_before = _dir_snapshot(typed_path.parent)

        ro_conn = open_projection_sqlite_readonly(related_db)
        assert ro_conn is not None
        try:
            # Verify query_only=ON is active.
            mode_val = ro_conn.execute("PRAGMA query_only").fetchone()[0]
            assert mode_val == 1
        finally:
            ro_conn.close()

        code, payload = run_graph_health(
            repo,
            tenant="",
            clearance=None,
            related_db=related_db,
            home=home,
        )

        assert code == EXIT_OK
        assert payload["projections"]["related"]["status"] == "ok"
        assert not shm_path.exists()
        assert _dir_snapshot(related_db.parent) == rel_before
        assert _dir_snapshot(repo.root) == vault_before
        assert _dir_snapshot(typed_path.parent) == typed_before

    def test_freshly_initialized_vault_never_creates_lock_file(self, tmp_path: Path) -> None:
        vault = tmp_path / "fresh_vault"
        home = tmp_path / "home"
        repo = Repository(vault)
        repo.init()
        _remove_lock(repo)
        assert not (vault / ".memfw.lock").exists()

        code, payload = run_graph_health(
            repo,
            related_db=tmp_path / "missing.sqlite",
            home=home,
        )

        assert code == EXIT_UNAVAILABLE
        assert payload == {"status": "unavailable", "reason": "graph_projections_missing"}
        assert not (vault / ".memfw.lock").exists()


class TestMissingAndUnreadableProjections:
    def test_missing_related_only(self, tmp_path: Path) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        typed_path = _build_typed(repo, home)
        assert not related_db.exists()

        code, payload = run_graph_health(repo, related_db=related_db, home=home)

        assert code == EXIT_OK
        assert payload["projections"]["related"] == {
            "status": "unavailable",
            "projected_at": None,
            "reason": "related_projection_missing",
        }
        assert payload["projections"]["typed"]["status"] == "ok"
        assert payload["projections"]["typed"]["projected_at"] == _expected_iso(typed_path)
        assert payload["graphs"]["related"] is None
        assert payload["graphs"]["merged"] == payload["graphs"]["typed"]
        assert not related_db.exists()

    def test_missing_typed_only(self, tmp_path: Path) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        _build_related(repo, related_db)
        typed_path = projection_path(repo.root, home=home)
        assert not typed_path.exists()

        code, payload = run_graph_health(repo, related_db=related_db, home=home)

        assert code == EXIT_OK
        assert payload["projections"]["typed"] == {
            "status": "unavailable",
            "projected_at": None,
            "reason": "typed_projection_missing",
        }
        assert payload["projections"]["related"]["status"] == "ok"
        assert payload["graphs"]["typed"] is None
        assert payload["graphs"]["merged"] == payload["graphs"]["related"]
        assert not typed_path.exists()

    def test_both_missing_returns_exit_4_exact_two_keys(self, tmp_path: Path) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        code, payload = run_graph_health(repo, related_db=related_db, home=home)

        assert code == EXIT_UNAVAILABLE
        assert payload == {
            "status": "unavailable",
            "reason": "graph_projections_missing",
        }
        assert set(payload.keys()) == {"status", "reason"}

    def test_corrupt_bytes_unreadable(self, tmp_path: Path) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        typed_path = _build_typed(repo, home)
        related_db.write_bytes(b"not a valid sqlite database at all")

        code, payload = run_graph_health(repo, related_db=related_db, home=home)
        assert code == EXIT_OK
        assert payload["projections"]["related"] == {
            "status": "unavailable",
            "projected_at": None,
            "reason": "related_projection_unreadable",
        }
        assert payload["projections"]["typed"]["status"] == "ok"

        # Now corrupt typed as well -> exit 4 with graph_projections_unreadable.
        typed_path.write_bytes(b"\x00\xffcorrupt-bytes")
        code2, payload2 = run_graph_health(repo, related_db=related_db, home=home)
        assert code2 == EXIT_UNAVAILABLE
        assert payload2 == {
            "status": "unavailable",
            "reason": "graph_projections_unreadable",
        }
        assert set(payload2.keys()) == {"status", "reason"}

    def test_one_missing_one_unreadable_returns_unreadable_exit_4(self, tmp_path: Path) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        typed_path = _build_typed(repo, home)
        typed_path.write_bytes(b"corrupt")

        code, payload = run_graph_health(repo, related_db=related_db, home=home)
        assert code == EXIT_UNAVAILABLE
        assert payload == {
            "status": "unavailable",
            "reason": "graph_projections_unreadable",
        }

    def test_missing_tables_unreadable(self, tmp_path: Path) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        typed_path = projection_path(repo.root, home=home)
        typed_path.parent.mkdir(parents=True, exist_ok=True)

        # Create empty valid SQLite DBs without expected tables.
        for db in (related_db, typed_path):
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE other (x INTEGER)")
            conn.commit()
            conn.close()

        all_docs = repo.list()
        rel_status, rel_edges = load_related_projection(related_db, all_docs)
        assert rel_status.status == "unavailable"
        assert rel_status.projected_at is None
        assert rel_status.reason == "related_projection_unreadable"
        assert rel_edges is None

        typed_status, typed_edges = load_typed_projection(repo, home=home)
        assert typed_status.status == "unavailable"
        assert typed_status.projected_at is None
        assert typed_status.reason == "typed_projection_unreadable"
        assert typed_edges is None

    def test_typed_wrong_schema_version_or_missing_version(self, tmp_path: Path) -> None:
        repo, home, _ = _make_known_vault(tmp_path)
        typed_path = _build_typed(repo, home)

        # Wrong schema_version.
        conn = sqlite3.connect(typed_path)
        conn.execute(
            "UPDATE meta SET value = ? WHERE key = 'schema_version'",
            (str(SCHEMA_VERSION + 1),),
        )
        conn.commit()
        conn.close()

        status, edges = load_typed_projection(repo, home=home)
        assert status.status == "unavailable"
        assert status.reason == "typed_projection_unreadable"
        assert edges is None

        # Restore schema_version, delete version key.
        conn = sqlite3.connect(typed_path)
        conn.execute(
            "UPDATE meta SET value = ? WHERE key = 'schema_version'",
            (str(SCHEMA_VERSION),),
        )
        conn.execute("DELETE FROM meta WHERE key = 'version'")
        conn.commit()
        conn.close()

        status2, edges2 = load_typed_projection(repo, home=home)
        assert status2.status == "unavailable"
        assert status2.reason == "typed_projection_unreadable"
        assert edges2 is None

    def test_typed_wrong_vault_identity_is_stale_without_using_edges(
        self, tmp_path: Path
    ) -> None:
        repo_a, home, _ = _make_known_vault(tmp_path)
        other_vault = tmp_path / "other_vault"
        repo_b = Repository(other_vault)
        repo_b.init()
        repo_b.add("Other one", "first other memory", memory_id="m-a", related=["m-b"])
        repo_b.add("Other two", "second other memory", memory_id="m-b")

        # Build typed projection for repo_b, then copy it into repo_a's slot.
        other_typed = _build_typed(repo_b, home)
        target_typed = projection_path(repo_a.root, home=home)
        target_typed.parent.mkdir(parents=True, exist_ok=True)
        target_typed.write_bytes(other_typed.read_bytes())

        status, edges = load_typed_projection(repo_a, home=home)
        assert status.status == "stale"
        assert status.projected_at == _expected_iso(target_typed)
        assert status.reason is None
        assert edges == set()

    @pytest.mark.parametrize("missing_key", ["vault_path", "vault_id", "vault_genesis"])
    def test_typed_missing_identity_metadata_is_unreadable(
        self, tmp_path: Path, missing_key: str
    ) -> None:
        repo, home, _ = _make_known_vault(tmp_path)
        path = _build_typed(repo, home)
        conn = sqlite3.connect(path)
        try:
            conn.execute("DELETE FROM meta WHERE key = ?", (missing_key,))
            conn.commit()
        finally:
            conn.close()

        status, edges = load_typed_projection(repo, home=home)
        assert status.status == "unavailable"
        assert status.reason == "typed_projection_unreadable"
        assert status.projected_at is None
        assert edges is None

    def test_symlinked_and_directory_dbs_unreadable(self, tmp_path: Path) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        real_rel = tmp_path / "real_related.sqlite"
        _build_related(repo, real_rel)
        related_db.symlink_to(real_rel)

        real_typed = tmp_path / "real_typed.sqlite3"
        built_typed = _build_typed(repo, home)
        real_typed.write_bytes(built_typed.read_bytes())
        built_typed.unlink()
        built_typed.symlink_to(real_typed)

        all_docs = repo.list()
        rel_status, rel_edges = load_related_projection(related_db, all_docs)
        assert rel_status.status == "unavailable"
        assert rel_status.reason == "related_projection_unreadable"
        assert rel_edges is None

        typed_status, typed_edges = load_typed_projection(repo, home=home)
        assert typed_status.status == "unavailable"
        assert typed_status.reason == "typed_projection_unreadable"
        assert typed_edges is None

        # Broken symlink also reports unreadable (not missing).
        related_db.unlink()
        related_db.symlink_to(tmp_path / "nonexistent_target.sqlite")
        broken_status, _ = load_related_projection(related_db, all_docs)
        assert broken_status.status == "unavailable"
        assert broken_status.reason == "related_projection_unreadable"

        # Directory at DB path also reports unreadable.
        related_db.unlink()
        related_db.mkdir()
        dir_status, _ = load_related_projection(related_db, all_docs)
        assert dir_status.status == "unavailable"
        assert dir_status.reason == "related_projection_unreadable"


class TestStaleDetection:
    def test_first_memory_marks_empty_projections_stale_even_at_same_mtime(
        self, tmp_path: Path
    ) -> None:
        repo = Repository(tmp_path / "vault")
        repo.init()
        home = tmp_path / "home"
        related_db = tmp_path / "related.sqlite"
        typed_path = _build_typed(repo, home)
        _build_related(repo, related_db)
        code, before = run_graph_health(repo, related_db=related_db, home=home)
        assert code == EXIT_OK
        assert before["projections"]["typed"]["status"] == "ok"
        assert before["projections"]["related"]["status"] == "ok"

        repo.add("First note", "isolated synthetic memory", memory_id="m-first")
        projection_tick = typed_path.stat().st_mtime_ns
        os.utime(repo.memories_dir / "m-first.md", ns=(projection_tick, projection_tick))
        os.utime(repo.memories_dir, ns=(projection_tick, projection_tick))

        code, after = run_graph_health(repo, related_db=related_db, home=home)
        assert code == EXIT_OK
        for label, path in (("typed", typed_path), ("related", related_db)):
            assert after["projections"][label] == {
                "status": "stale",
                "projected_at": _expected_iso(path),
                "reason": None,
            }
            assert after["graphs"][label]["nodes"] == 1
            assert after["graphs"][label]["edges"] == 0
        assert after["graphs"]["merged"]["isolated"] == {"count": 1, "ratio": 1.0}

    def test_same_path_replacement_drops_edges_even_when_ids_reused(
        self, tmp_path: Path
    ) -> None:
        original, home, related_db = _make_known_vault(tmp_path)
        typed_path = _build_typed(original, home)
        _, old_edges = load_typed_projection(original, home=home)
        assert ("m-a", "m-b") in old_edges
        original.root.rename(tmp_path / "old-vault")
        replacement = Repository(original.root)
        replacement.init()
        replacement.add("First new note", "isolated in replacement", memory_id="m-a")
        replacement.add("Second new note", "isolated in replacement", memory_id="m-b")

        code, report = run_graph_health(replacement, related_db=related_db, home=home)
        assert code == EXIT_OK
        assert report["projections"]["typed"] == {
            "status": "stale",
            "projected_at": _expected_iso(typed_path),
            "reason": None,
        }
        assert report["graphs"]["typed"]["nodes"] == 2
        assert report["graphs"]["typed"]["edges"] == 0
        assert report["graphs"]["merged"]["top_in_degree"] == []

    def test_same_tick_isolated_change_to_nonempty_vault_has_no_mtime_signal(
        self, tmp_path: Path
    ) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        typed_path = _build_typed(repo, home)
        _build_related(repo, related_db)
        before = load_typed_projection(repo, home=home)[0]
        assert before.status == "ok"

        repo.add("Same tick", "isolated synthetic memory", memory_id="m-same-tick")
        projection_tick = typed_path.stat().st_mtime_ns
        os.utime(repo.memories_dir / "m-same-tick.md", ns=(projection_tick, projection_tick))
        os.utime(repo.memories_dir, ns=(projection_tick, projection_tick))

        code, report = run_graph_health(repo, related_db=related_db, home=home)
        assert code == EXIT_OK
        assert report["projections"]["typed"]["status"] == "ok"
        assert report["projections"]["related"]["status"] == "stale"
        assert report["graphs"]["merged"]["isolated"]["count"] == 2

    def test_adding_isolated_memory_marks_both_stale_and_counts_isolated(
        self, tmp_path: Path
    ) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        typed_path = _build_typed(repo, home)
        _build_related(repo, related_db)

        code_ok, ok_payload = run_graph_health(repo, related_db=related_db, home=home)
        assert code_ok == EXIT_OK
        assert ok_payload["projections"]["related"]["status"] == "ok"
        assert ok_payload["projections"]["typed"]["status"] == "ok"
        assert ok_payload["graphs"]["merged"]["nodes"] == 6
        assert ok_payload["graphs"]["merged"]["isolated"]["count"] == 1

        # Sleep briefly to guarantee filesystem mtime_ns advances even on coarse clocks.
        time.sleep(0.02)
        repo.add(
            "Lonely note",
            "completely isolated memory with zero edges",
            memory_id="m-lonely",
            privacy="shared",
        )

        code_stale, stale_payload = run_graph_health(repo, related_db=related_db, home=home)
        assert code_stale == EXIT_OK
        assert stale_payload["projections"]["related"]["status"] == "stale"
        assert stale_payload["projections"]["typed"]["status"] == "stale"
        assert stale_payload["projections"]["related"]["projected_at"] == _expected_iso(related_db)
        assert stale_payload["projections"]["typed"]["projected_at"] == _expected_iso(typed_path)
        assert stale_payload["graphs"]["merged"]["nodes"] == 7
        assert stale_payload["graphs"]["merged"]["isolated"]["count"] == 2

    def test_editing_memory_marks_both_stale(self, tmp_path: Path) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        _build_typed(repo, home)
        _build_related(repo, related_db)

        time.sleep(0.02)
        repo.update("m-f", body="updated isolated body content")

        code, payload = run_graph_health(repo, related_db=related_db, home=home)
        assert code == EXIT_OK
        assert payload["projections"]["related"]["status"] == "stale"
        assert payload["projections"]["typed"]["status"] == "stale"

    def test_deleting_memory_marks_both_stale(self, tmp_path: Path) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        _build_typed(repo, home)
        _build_related(repo, related_db)

        time.sleep(0.02)
        repo.delete("m-f")

        code, payload = run_graph_health(repo, related_db=related_db, home=home)
        assert code == EXIT_OK
        assert payload["projections"]["related"]["status"] == "stale"
        assert payload["projections"]["typed"]["status"] == "stale"
        assert payload["graphs"]["merged"]["nodes"] == 5

    def test_typed_stale_by_edge_version_even_when_mtime_backdated(
        self, tmp_path: Path
    ) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        typed_path = _build_typed(repo, home)
        _build_related(repo, related_db)

        # Add a new edge from m-f -> m-a, then backdate all memory files and memories_dir
        # to be older than typed_path so only version_stale can detect staleness.
        repo.add(
            "Extra linked",
            "linked body",
            memory_id="m-extra",
            related=["m-a"],
            privacy="shared",
        )
        old_ns = typed_path.stat().st_mtime_ns - 60_000_000_000
        for md in repo.memories_dir.glob("*.md"):
            os.utime(md, ns=(old_ns, old_ns))
        os.utime(repo.memories_dir, ns=(old_ns, old_ns))

        status, _ = load_typed_projection(repo, home=home)
        assert status.status == "stale"

    def test_corrupt_concept_file_marks_typed_stale_without_crashing(
        self, tmp_path: Path
    ) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        _build_typed(repo, home)
        _build_related(repo, related_db)

        # Write a corrupt concept file so load_concepts / collect_edges raises OntologyError.
        bad_dir = repo.root / "concepts" / "Concept"
        bad_dir.mkdir(parents=True, exist_ok=True)
        (bad_dir / "broken.md").write_text("---\nnot: [valid\n---\n", encoding="utf-8")

        code, payload = run_graph_health(repo, related_db=related_db, home=home)
        assert code == EXIT_OK
        assert payload["projections"]["typed"]["status"] == "stale"
        assert payload["graphs"]["typed"] is not None


class TestScopeFiltering:
    def test_stubs_and_non_memory_nodes_edges_excluded(self, tmp_path: Path) -> None:
        repo, home, related_db = _make_known_vault(tmp_path)
        _build_typed(repo, home)
        _build_related(repo, related_db)

        # Write a stub memory directly and inject non-memory rows into both projections.
        _write_raw_memory(
            repo,
            "m-stub",
            frontmatter_extra="is_stub: true\nprivacy: shared",
        )
        typed_path = projection_path(repo.root, home=home)

        # Add concept/note edges and a stub edge to typed projection.
        conn_t = sqlite3.connect(typed_path)
        conn_t.execute(
            "INSERT INTO edges (relation, source, target, source_kind, target_kind, field,"
            " source_tenant, target_tenant, source_privacy, target_privacy,"
            " valid_from, valid_to, epistemic_max)"
            " VALUES ('about', 'm-a', 'concept:foo', 'memory', 'concept', 'about',"
            " '', NULL, 'shared', NULL, NULL, NULL, 'fact')"
        )
        conn_t.execute(
            "INSERT INTO edges (relation, source, target, source_kind, target_kind, field,"
            " source_tenant, target_tenant, source_privacy, target_privacy,"
            " valid_from, valid_to, epistemic_max)"
            " VALUES ('related', 'm-a', 'm-stub', 'memory', 'memory', 'related',"
            " '', '', 'shared', 'shared', NULL, NULL, 'fact')"
        )
        conn_t.commit()
        conn_t.close()

        # Add notes edge and stub edge to related projection.
        conn_r = sqlite3.connect(related_db)
        conn_r.execute(
            "INSERT INTO related_edges"
            " (src_source, src_id, dst_source, dst_id, method, score, evidence)"
            " VALUES ('memory', 'm-a', 'notes', 'note-1', 'lexical', 1.0, '{}')"
        )
        conn_r.execute(
            "INSERT INTO related_edges"
            " (src_source, src_id, dst_source, dst_id, method, score, evidence)"
            " VALUES ('memory', 'm-a', 'memory', 'm-stub', 'explicit', 3.0, '{}')"
        )
        conn_r.commit()
        conn_r.close()

        code, payload = run_graph_health(repo, related_db=related_db, home=home)
        assert code == EXIT_OK
        assert payload["graphs"]["merged"]["nodes"] == 6
        assert payload["graphs"]["typed"]["edges"] == 4
        assert "m-stub" not in {item["id"] for item in payload["graphs"]["merged"]["top_in_degree"]}

    def test_tenant_isolation_exact_match_including_whitespace(self, tmp_path: Path) -> None:
        vault = tmp_path / "tenant_vault"
        home = tmp_path / "home"
        related_db = tmp_path / "related.sqlite"

        repo = Repository(vault)
        repo.init()
        repo.add("Alphaone", "kestrel", memory_id="m-def-a", tenant="", privacy="shared")
        repo.add("Betatwo", "merlin", memory_id="m-def-b", tenant="", privacy="shared")
        repo.add(
            "Tenant2 A",
            "gamma",
            memory_id="m-t2-a",
            tenant="t2",
            related=["m-def-a"],
            privacy="shared",
        )
        _write_raw_memory(
            repo,
            "m-ws",
            tenant='"   "',
            frontmatter_extra="privacy: shared",
        )
        _build_typed(repo, home)
        _build_related(repo, related_db)

        # Verify the cross-tenant edge is present in related_edges before filtering.
        conn_r = sqlite3.connect(related_db)
        rows_r = conn_r.execute(
            "SELECT src_id, dst_id FROM related_edges "
            "WHERE src_id = 'm-t2-a' AND dst_id = 'm-def-a'"
        ).fetchall()
        conn_r.close()
        assert rows_r == [("m-t2-a", "m-def-a")]

        # Default tenant "" only sees m-def-a and m-def-b; edge from m-t2-a is excluded.
        code_def, payload_def = run_graph_health(
            repo, tenant="", clearance=None, related_db=related_db, home=home
        )
        assert code_def == EXIT_OK
        assert payload_def["scope"]["tenant"] == ""
        assert payload_def["graphs"]["merged"]["nodes"] == 2
        assert payload_def["graphs"]["merged"]["edges"] == 0

        # Tenant "t2" sees only m-t2-a.
        code_t2, payload_t2 = run_graph_health(
            repo, tenant="t2", clearance=None, related_db=related_db, home=home
        )
        assert code_t2 == EXIT_OK
        assert payload_t2["scope"]["tenant"] == "t2"
        assert payload_t2["graphs"]["merged"]["nodes"] == 1
        assert payload_t2["graphs"]["merged"]["edges"] == 0

        # Whitespace tenant "   " is NOT stripped to ""; it matches only m-ws.
        code_ws, payload_ws = run_graph_health(
            repo, tenant="   ", clearance=None, related_db=related_db, home=home
        )
        assert code_ws == EXIT_OK
        assert payload_ws["scope"]["tenant"] == "   "
        assert payload_ws["graphs"]["merged"]["nodes"] == 1
        assert payload_ws["graphs"]["merged"]["edges"] == 0

    @pytest.mark.parametrize(
        ("clearance", "expected_ids"),
        [
            # None: unfiltered (all valid memories admitted, even unknown privacy values).
            (
                None,
                {
                    "m-absent",
                    "m-null",
                    "m-empty",
                    "m-ws",
                    "m-int",
                    "m-list",
                    "m-bool",
                    "m-bogus",
                    "m-public-upper",
                    "m-shared-mixed",
                    "m-fleet",
                    "m-fleet-upper",
                    "m-local-private",
                    "m-sens-key",
                    "m-tag-priv",
                    "m-tag-sens",
                },
            ),
            # public only: only m-public-upper.
            (
                frozenset({"public"}),
                {"m-public-upper"},
            ),
            # public + shared: public, Shared, fleet, FLEET (NOT absent/null/unknown/tightened).
            (
                frozenset({"public", "shared"}),
                {"m-public-upper", "m-shared-mixed", "m-fleet", "m-fleet-upper"},
            ),
            # public + shared + local-private: admits absent, null, local-private,
            # sensitivity-tightened, and tag-tightened, but STILL rejects unknown values
            # ("", "   ", 123, [a], true, bogus) fail-closed!
            (
                frozenset({"public", "shared", "local-private"}),
                {
                    "m-absent",
                    "m-null",
                    "m-public-upper",
                    "m-shared-mixed",
                    "m-fleet",
                    "m-fleet-upper",
                    "m-local-private",
                    "m-sens-key",
                    "m-tag-priv",
                    "m-tag-sens",
                },
            ),
        ],
    )
    def test_privacy_conventions_6_1_matrix(
        self,
        tmp_path: Path,
        clearance: frozenset[str] | None,
        expected_ids: set[str],
    ) -> None:
        vault = tmp_path / "privacy_vault"
        repo = Repository(vault)
        repo.init()

        cases: list[tuple[str, str, list[str] | None]] = [
            ("m-absent", "", None),
            ("m-null", "privacy: null", None),
            ("m-empty", 'privacy: ""', None),
            ("m-ws", 'privacy: "   "', None),
            ("m-int", "privacy: 123", None),
            ("m-list", "privacy: [a]", None),
            ("m-bool", "privacy: true", None),
            ("m-bogus", "privacy: bogus", None),
            ("m-public-upper", "privacy: PUBLIC", None),
            ("m-shared-mixed", "privacy: Shared", None),
            ("m-fleet", "privacy: fleet", None),
            ("m-fleet-upper", "privacy: FLEET", None),
            ("m-local-private", "privacy: local-private", None),
            ("m-sens-key", "privacy: public\nsensitivity: local-private", None),
            ("m-tag-priv", "privacy: public", ["privacy:local-private"]),
            ("m-tag-sens", "privacy: public", ["sensitivity:private"]),
        ]
        for mid, extra, tags in cases:
            _write_raw_memory(repo, mid, frontmatter_extra=extra, tags=tags)

        _, nodes = load_scoped_memory_nodes(repo, tenant="", clearance=clearance)
        actual_ids = {node.id for node in nodes}
        assert actual_ids == expected_ids

    def test_privacy_filtering_excludes_edges_to_hidden_memories(self, tmp_path: Path) -> None:
        vault = tmp_path / "priv_edges_vault"
        home = tmp_path / "home"
        related_db = tmp_path / "related.sqlite"

        repo = Repository(vault)
        repo.init()
        repo.add("A", "alpha", memory_id="m-a", related=["m-b", "m-c"], privacy="shared")
        repo.add("B", "beta", memory_id="m-b", related=["m-c"], privacy="shared")
        repo.add("C", "gamma", memory_id="m-c", privacy="local-private")
        repo.add("D", "delta", memory_id="m-d", related=["m-e"], privacy="shared")
        repo.add("E", "epsilon", memory_id="m-e", privacy="shared")
        repo.add("F", "zeta", memory_id="m-f", privacy="shared")

        _build_typed(repo, home)
        _build_related(repo, related_db)

        code, payload = run_graph_health(
            repo,
            tenant="",
            clearance=frozenset({"public", "shared"}),
            related_db=related_db,
            home=home,
        )
        assert code == EXIT_OK
        assert payload["scope"] == {"tenant": "", "clearance": ["public", "shared"]}
        assert payload["graphs"]["merged"]["nodes"] == 5
        assert payload["graphs"]["merged"]["edges"] == 2
        top_ids = {item["id"] for item in payload["graphs"]["merged"]["top_in_degree"]}
        assert "m-c" not in top_ids
        assert top_ids == {"m-b", "m-e"}

        # With custom legacy_privacy_default: shared, an absent-privacy doc is admitted.
        repo.configure({**repo.read_config(), "legacy_privacy_default": "shared"})
        _write_raw_memory(repo, "m-legacy-shared")
        _, nodes = load_scoped_memory_nodes(
            repo, tenant="", clearance=frozenset({"public", "shared"})
        )
        assert "m-legacy-shared" in {node.id for node in nodes}


def test_null_cells_in_corrupt_related_db_marked_unreadable(tmp_path: Path) -> None:
    from memfw.graph_health.metrics import ProjectionStatus

    db = tmp_path / "null_related.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE related_items (source TEXT, id TEXT, hash TEXT)")
    conn.execute(
        "CREATE TABLE related_edges (src_source TEXT, src_id TEXT, dst_source TEXT, dst_id TEXT)"
    )
    conn.execute("INSERT INTO related_items VALUES ('memory', 'm-a', 'h')")
    conn.execute("INSERT INTO related_edges VALUES ('memory', NULL, 'memory', 'm-a')")
    conn.commit()
    conn.close()

    status, edges = load_related_projection(db, [])
    assert status == ProjectionStatus("unavailable", None, "related_projection_unreadable")
    assert edges is None

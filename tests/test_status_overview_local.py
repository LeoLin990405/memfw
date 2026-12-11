from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest
from memfw_catalog.store import create_schema

from memfw.core.models import Tier
from memfw.core.repository import Repository
from memfw.notes.index import NotesIndex


@pytest.fixture(autouse=True)
def _isolated_user_dirs(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the worker state default (``~/.local/share/memfw``) off the real home.

    Without it the conversations and cost segments open the operator's real
    worker database, which ``tests/real_home_guard.py`` (0.8.1) refuses. The
    home sits outside ``tmp_path``, which some tests use as the vault itself.
    """

    home = tmp_path_factory.mktemp("isolated-home")
    monkeypatch.setenv("HOME", str(home))
    for key in ("XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def vault(tmp_path: Path) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    return repository


def _snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.relative_to(root).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in root.rglob("*")
        if path.is_file()
    }


def test_empty_local_sections(vault: Repository) -> None:
    from memfw.runtime.status_overview_local import (
        collect_candidates,
        collect_catalog,
        collect_memories,
        collect_notes,
        collect_tiers,
    )

    before = _snapshot(vault.root)
    assert collect_memories(vault.root)["log"] == {"event_count": 0, "head": "0" * 64}
    assert collect_tiers(vault.root)["hot_count"] == 0
    assert collect_candidates(vault.root)["pending_total"] == 0
    assert collect_notes(vault.root) == {"state": "absent", "reasons": []}
    assert collect_catalog(vault.root) == {"state": "absent", "reasons": []}
    assert _snapshot(vault.root) == before


def test_vault_metrics_and_candidate_age_are_read_only(vault: Repository) -> None:
    from memfw.runtime.status_overview_local import (
        collect_candidates,
        collect_memories,
        collect_tiers,
    )

    vault.add("Example", "Synthetic body canary", tier=Tier.HOT)
    candidate = vault.root / "_candidates" / "synthetic-name.canary.invalid" / "preview.md"
    candidate.parent.mkdir(parents=True)
    candidate.write_text("Synthetic candidate canary", encoding="utf-8")
    saved_at = time.time() - 4.5 * 86400
    os.utime(candidate, (saved_at, saved_at))
    before = _snapshot(vault.root)
    memories = collect_memories(vault.root)
    tiers = collect_tiers(vault.root)
    candidates = collect_candidates(vault.root)
    assert memories["state"] == "ok"
    assert memories["memory_documents"] == 1
    assert memories["tiers"] == {"hot": 1, "cold": 0}
    assert memories["log"] == {"event_count": 1, "head": vault.events()[-1].event_hash}
    assert tiers["state"] == "ok"
    assert tiers["hot_count"] == 1
    assert tiers["hot_body_bytes"] == len(vault.list()[0].body.encode("utf-8"))
    assert tiers["physical_disk_bytes"] > tiers["hot_body_bytes"]
    assert candidates == {
        "state": "ok",
        "reasons": [],
        "pending_total": 1,
        "oldest_pending_days": 4,
        "approved": 0,
        "rejected": 0,
        "pending_count": 0,
        "oldest_age_days": None,
    }
    assert _snapshot(vault.root) == before


def _notes_fixture(path: Path) -> None:
    NotesIndex(path).initialize()
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executemany(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
            (
                ("dimension", "12"),
                ("notes", "1000000"),
                ("vec_enabled", "yes"),
                ("state", "synthetic-state-canary"),
                ("fts_tokenizer", "synthetic-tokenizer-canary"),
                ("embedding_model", "synthetic-provider.canary.invalid"),
                ("embedding_identity", "/synthetic/private/path"),
                ("embedding_fingerprint", "synthetic-fingerprint-canary"),
                ("synthetic-key-canary", "synthetic-value-canary"),
            ),
        )


def _catalog_fixture(path: Path) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        create_schema(connection)
        connection.execute("INSERT INTO meta VALUES ('authority_head', '/synthetic/private/path')")
        connection.execute("INSERT INTO objects(ref, kind) VALUES ('synthetic-object', 'memory')")
        connection.executemany(
            "INSERT INTO projections (name, generation, built_at, authority_head, "
            "embedder_fingerprint, counts, status) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                (
                    "fts",
                    2,
                    "2026-01-15T22:30:12+00:00",
                    "synthetic-head-canary",
                    "synthetic-fingerprint-canary",
                    '{"admitted":1,"synthetic-key-canary":5}',
                    "stale",
                ),
                (
                    "synthetic-provider.canary.invalid",
                    3,
                    "synthetic-date-canary",
                    "synthetic-head-canary",
                    "synthetic-fingerprint-canary",
                    "{}",
                    "synthetic-state-canary",
                ),
            ),
        )


def test_projection_metadata_uses_typed_fields(vault: Repository) -> None:
    from memfw.runtime.status_overview_local import collect_catalog, collect_notes

    _notes_fixture(vault.root / ".memfw-notes.sqlite")
    _catalog_fixture(vault.root / "catalog.sqlite3")
    before = _snapshot(vault.root)
    notes = collect_notes(vault.root)
    catalog = collect_catalog(vault.root)
    assert notes["state"] == catalog["state"] == "ok"
    assert notes["exists"] is catalog["exists"] is True
    assert catalog["authority_head"] is None
    assert notes["notes"] == 0
    assert notes["sections"] == 0
    assert notes["vectors"] == 0
    assert notes["fts_tokenizer"] in {"trigram", "unicode61"}
    assert isinstance(notes["vec_enabled"], bool)
    assert notes["dimension"] == 12
    assert catalog["schema_version"] == 3
    assert catalog["generation"] == 3
    assert catalog["counts"]["objects"] == 1
    assert [row["name"] for row in catalog["projections"]] == ["fts"]
    assert catalog["projections"][0]["status"] == "stale"
    assert catalog["projections"][0]["built_at"] == "2026-01-15T22:30:12+00:00"
    assert catalog["projections"][0]["counts"] == {"admitted": 1}
    assert "canary" not in json.dumps([notes, catalog])
    assert "/synthetic/private/path" not in json.dumps([notes, catalog])
    assert _snapshot(vault.root) == before


@pytest.mark.parametrize("filename", [".memfw-notes.sqlite", "catalog.sqlite3"])
def test_corrupt_sqlite_source_is_error(vault: Repository, filename: str) -> None:
    from memfw.runtime.status_overview_local import collect_catalog, collect_notes

    broken = vault.root / filename
    broken.write_bytes(b"synthetic broken SQLite")
    before = _snapshot(vault.root)
    collector = collect_catalog if filename == "catalog.sqlite3" else collect_notes
    assert collector(vault.root) == {"state": "error", "reasons": ["corrupt"]}
    assert _snapshot(vault.root) == before


@pytest.mark.parametrize(
    ("filename", "initialize", "insert", "count_key"),
    [
        (
            ".memfw-notes.sqlite",
            _notes_fixture,
            "INSERT INTO notes(path, title, content_hash, mtime, frontmatter, tags, course) "
            "VALUES ('synthetic.md', 'Synthetic note', 'hash', 0, '{}', '', '')",
            "notes",
        ),
        (
            "catalog.sqlite3",
            _catalog_fixture,
            "INSERT INTO links (relation) VALUES ('related')",
            "links",
        ),
    ],
)
def test_committed_offline_wal_is_unavailable_without_creating_sidecars(
    tmp_path: Path,
    vault: Repository,
    filename: str,
    initialize: Callable[[Path], None],
    insert: str,
    count_key: str,
) -> None:
    from memfw.runtime.status_overview_local import collect_catalog, collect_notes

    producer = tmp_path / f"source-{filename}"
    initialize(producer)
    target = vault.root / filename
    with closing(sqlite3.connect(producer)) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        connection.execute(insert)
        connection.commit()
        shutil.copyfile(producer, target)
        shutil.copyfile(f"{producer}-wal", f"{target}-wal")
    before = _snapshot(vault.root)
    collector = collect_catalog if filename == "catalog.sqlite3" else collect_notes
    # M9: uncheckpointed WAL is reduced availability for both sources.
    assert collector(vault.root) == {"state": "degraded", "reasons": ["unreadable"]}
    assert _snapshot(vault.root) == before
    # Recovery belongs to the source owner. Run it against the synthetic
    # fixture only, then verify that the regular immutable read sees the row.
    with closing(sqlite3.connect(target)) as connection:
        assert connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    before = _snapshot(vault.root)
    result = collector(vault.root)
    assert result["state"] == "ok"
    counts = result["counts"] if filename == "catalog.sqlite3" else result
    assert counts[count_key] == 1
    assert _snapshot(vault.root) == before


def test_sqlite_change_during_read_discards_snapshot(
    vault: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memfw.runtime.status_overview_local import collect_notes

    path = vault.root / ".memfw-notes.sqlite"
    _notes_fixture(path)
    original = NotesIndex.read_status

    def change_after_read(
        index: NotesIndex, connection: sqlite3.Connection, *, overview: bool = False
    ) -> dict[str, object]:
        result = original(index, connection, overview=overview)
        metadata = path.stat()
        os.utime(path, ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 1_000_000_000))
        return result

    monkeypatch.setattr(NotesIndex, "read_status", change_after_read)
    assert collect_notes(vault.root) == {"state": "degraded", "reasons": ["unreadable"]}


def test_local_sections_report_corrupt_event_log_without_repair(vault: Repository) -> None:
    from memfw.runtime.status_overview_local import (
        collect_candidates,
        collect_memories,
        collect_tiers,
    )

    vault.events_path.write_text("Synthetic invalid event", encoding="utf-8")
    before = _snapshot(vault.root)
    for collector in (collect_candidates, collect_memories, collect_tiers):
        assert collector(vault.root) == {"state": "error", "reasons": ["corrupt"]}
    assert _snapshot(vault.root) == before


def test_catalog_uses_the_core_wheel_reader_when_present(
    vault: Repository, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from types import ModuleType

    from memfw_catalog.store import read_catalog_status

    from memfw.runtime.status_overview_local import collect_catalog

    _catalog_fixture(vault.root / "catalog.sqlite3")
    packaged_reader = ModuleType("memfw.core._catalog_status_reader")
    packaged_reader.read_catalog_status = read_catalog_status
    monkeypatch.setitem(sys.modules, "memfw.core._catalog_status_reader", packaged_reader)
    monkeypatch.setitem(sys.modules, "memfw_catalog.store", None)
    catalog = collect_catalog(vault.root)
    assert catalog["state"] == "ok"
    assert catalog["counts"]["objects"] == 1


def test_status_sqlite_sort_storage_is_memory_only(vault: Repository) -> None:
    from memfw.core.status_sqlite import open_status_database

    path = vault.root / ".memfw-notes.sqlite"
    _notes_fixture(path)
    with open_status_database(path) as connection:
        assert connection.execute("PRAGMA temp_store").fetchone()[0] == 2


def test_notes_vec_index_without_extension_is_unavailable(
    vault: Repository, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.runtime.status_overview_local import collect_notes

    sqlite_vec = pytest.importorskip("sqlite_vec")
    path = vault.root / ".memfw-notes.sqlite"
    _notes_fixture(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.enable_load_extension(True)
        sqlite_vec.load(connection)
        connection.enable_load_extension(False)
        connection.execute(
            "CREATE VIRTUAL TABLE vec_sections USING vec0(section_id INTEGER PRIMARY KEY,"
            " embedding FLOAT[2])"
        )
        connection.execute(
            "INSERT INTO vec_sections(section_id, embedding) VALUES (1, '[0.5, 0.5]')"
        )
    assert collect_notes(vault.root)["vectors"] == 1

    monkeypatch.setattr(NotesIndex, "_load_vec", lambda _index, _connection: None)
    before = _snapshot(vault.root)
    assert collect_notes(vault.root) == {"state": "degraded", "reasons": ["unreadable"]}
    assert _snapshot(vault.root) == before


def test_notes_read_only_wal_without_shm_and_journal_residue_degrade(
    tmp_path: Path, vault: Repository,
) -> None:
    """M9: a read-only -wal with no -shm, or a rollback -journal, never reads as corrupt."""
    from memfw.runtime.status_overview_local import collect_notes

    target = vault.root / ".memfw-notes.sqlite"
    producer = tmp_path / "producer.sqlite"
    _notes_fixture(producer)
    with closing(sqlite3.connect(producer)) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("INSERT INTO meta(key, value) VALUES ('synthetic', 'row')")
        connection.commit()
        shutil.copyfile(producer, target)
        shutil.copyfile(f"{producer}-wal", f"{target}-wal")
    os.chmod(f"{target}-wal", 0o444)
    assert not Path(f"{target}-shm").exists()
    before = _snapshot(vault.root)
    assert collect_notes(vault.root) == {"state": "degraded", "reasons": ["unreadable"]}
    assert _snapshot(vault.root) == before
    assert not Path(f"{target}-shm").exists()

    os.chmod(f"{target}-wal", 0o644)
    Path(f"{target}-wal").unlink()
    target.unlink()
    _notes_fixture(target)
    Path(f"{target}-journal").write_bytes(b"\0" * 512)
    before = _snapshot(vault.root)
    assert collect_notes(vault.root) == {"state": "degraded", "reasons": ["unreadable"]}
    assert _snapshot(vault.root) == before


def test_notes_pending_journal_exits_degraded_not_error(
    vault: Repository, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M9: the overview exits 1 (degraded), not 2, for a pending notes journal."""
    from typer.testing import CliRunner

    from memfw.cli import app

    monkeypatch.setenv("MEMFW_TESTING", "1")
    target = vault.root / ".memfw-notes.sqlite"
    _notes_fixture(target)
    Path(f"{target}-journal").write_bytes(b"\0" * 512)
    before = _snapshot(vault.root)
    result = CliRunner().invoke(
        app, ["status", "--full", "--json", "--root", str(vault.root), "--deadline-ms", "60000"],
    )
    payload = json.loads(result.stdout)
    assert payload["segments"]["notes"]["state"] == "degraded"
    assert payload["segments"]["notes"]["reasons"] == ["unreadable"]
    assert "notes:unreadable" in payload["overall"]["reasons"]
    assert payload["overall"]["state"] == "degraded"
    assert result.exit_code == 1, result.output
    assert _snapshot(vault.root) == before


def test_notes_status_closes_connection(vault: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    path = vault.root / ".memfw-notes.sqlite"
    NotesIndex(path).initialize()
    with closing(sqlite3.connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        monkeypatch.setattr(NotesIndex, "_connect", lambda _index: connection)
        assert NotesIndex(path, diagnostic=True).status()["notes"] == 0
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")

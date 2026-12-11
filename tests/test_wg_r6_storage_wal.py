"""D14 working-graph reads use committed WAL without writing source files."""

import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
import yaml

from memfw.core.repository import Repository
from memfw.runtime.runtime import build_runtime
from memfw.usage import projection_path
from memfw.working.store import working_store_path


def _manifest(*dirs: Path) -> bytes:
    # Avoid opening and closing descriptors in the process owning the SQLite writer.
    code = """
import hashlib
from pathlib import Path
import sys
for directory in map(Path, sys.argv[1:]):
    for path in sorted(directory.rglob('*')):
        print(path.relative_to(directory), end=' ')
        print(hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else 'dir')
"""
    return subprocess.check_output(
        [sys.executable, "-I", "-S", "-c", code, *map(str, dirs)],
        timeout=5,
    )


@pytest.mark.parametrize("metering", [False, True], ids=["no-metering", "metering"])
@pytest.mark.parametrize("wal", ["checkpointed", "active", "active-without-shm"])
def test_wal_committed_snapshot_all_working_read_surfaces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wal: str,
    metering: bool,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    config = repo.read_config()
    config["runtime"] = {
        "usage": {"enabled": metering},
        "context": {"extended": True, "recall": False, "metering": metering},
        "working": {"enabled": True},
    }
    repo.config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    rt = build_runtime(vault)
    rt.working_update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "n1", "type": "finding", "text": "original finding"}],
    )
    path = working_store_path(vault)
    wal_path = path.with_name(path.name + "-wal")
    shm_path = path.with_name(path.name + "-shm")

    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        if wal == "active-without-shm":
            assert con.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone() == ("exclusive",)
        assert con.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        con.execute("PRAGMA wal_autocheckpoint=0")
        con.execute("UPDATE nodes SET text='committed finding' WHERE id='n1'")
        if wal == "checkpointed":
            con.close()
            assert not wal_path.exists() and not shm_path.exists()
        else:
            assert shm_path.exists() == (wal == "active")
            committed_size = wal_path.stat().st_size
            assert committed_size > 32
            con.execute("PRAGMA cache_size=5")
            con.execute("BEGIN IMMEDIATE")
            con.execute("UPDATE nodes SET text='uncommitted finding' WHERE id='n1'")
            con.executemany(
                "INSERT INTO meta VALUES (?, ?)", [(f"dirty{n}", "x" * 4000) for n in range(30)]
            )
            assert wal_path.stat().st_size > committed_size
        before = _manifest(path.parent, vault)
        direct = rt.working_read(app="appx", session_ref="s1")
        assert [node["text"] for node in direct["nodes"]] == ["committed finding"]
        assert _manifest(path.parent, vault) == before

        pack = rt.memory_context(
            v=2, phase="start", slots=["working"], app="appx", session_ref="s1"
        )
        slot = next(slot for slot in pack["slots"] if slot["name"] == "working")
        assert slot.get("degraded") is None
        assert [(entry["id"], entry["text"]) for entry in slot["entries"]] == [
            ("working:n1", "committed finding")
        ]
        assert _manifest(path.parent, vault) == before

        close = rt.memory_context(v=2, phase="closing", app="appx", session_ref="s1")
        assert close["writeback"]["generator"] == "working"
        assert [
            (suggestion["node_id"], suggestion["text"])
            for suggestion in close["writeback"]["suggestions"]
        ] == [("n1", "committed finding")]
        assert _manifest(path.parent, vault) == before

    usage = projection_path(vault)
    if metering:
        assert usage.exists()
        with closing(sqlite3.connect(usage)) as recorder:
            rows = recorder.execute(
                "SELECT phase, slot, item_ids_json, suggestion_count "
                "FROM context_assemblies WHERE session_ref='s1' ORDER BY phase"
            ).fetchall()
        assert rows == [("closing", "closing", "[]", 1), ("start", "working", '["working:n1"]', 0)]
        assert b"committed finding" not in usage.read_bytes()
    else:
        assert not usage.exists()


def test_working_snapshot_preserves_external_sqlite_wal_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, vault = tmp_path / "home", tmp_path / "vault"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    Repository(vault).init()
    rt = build_runtime(vault)
    rt.working_update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "n1", "type": "finding", "text": "synthetic"}],
    )
    path = working_store_path(vault)
    contender = """
import sqlite3
import sys
with sqlite3.connect(sys.argv[1], timeout=0.05) as con:
    con.execute("PRAGMA locking_mode=EXCLUSIVE")
    try:
        con.execute("SELECT * FROM nodes").fetchall()
    except sqlite3.OperationalError as exc:
        print(exc.sqlite_errorname)
    else:
        print("ACQUIRED")
"""
    command = [sys.executable, "-I", "-B", "-S", "-c", contender, str(path)]
    with closing(sqlite3.connect(path, isolation_level=None)) as external:
        assert external.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        external.execute("UPDATE nodes SET text='committed WAL finding'")
        external.execute("BEGIN")
        external.execute("SELECT * FROM nodes").fetchall()
        assert subprocess.check_output(command, timeout=5).strip() == b"SQLITE_BUSY"
        result = rt.working_read(app="appx", session_ref="s1")
        assert [node["text"] for node in result["nodes"]] == ["committed WAL finding"]
        assert subprocess.check_output(command, timeout=5).strip() == b"SQLITE_BUSY"
        external.execute("ROLLBACK")
    assert subprocess.check_output(command, timeout=5).strip() == b"ACQUIRED"

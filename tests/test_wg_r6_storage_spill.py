"""Readers wait through dirty-page spill in a working-graph mutation."""

import hashlib
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from memfw.ports.working import WorkingStoreError
from memfw.working import store as working

NOW = datetime(2026, 12, 3, tzinfo=UTC)


@pytest.mark.parametrize("rollback", [False, True], ids=["commit", "rollback"])
def test_read_waits_for_retention_spill(tmp_path: Path, rollback: bool) -> None:
    home, vault = tmp_path / "home", tmp_path / "vault"
    home.mkdir()
    vault.mkdir()
    path = working.working_store_path(vault, home=home)

    class SmallCacheStore(working.SqliteWorkingGraphStore):
        def _prune_in_tx(self, conn, *args):
            conn.execute("PRAGMA cache_size = 5")
            return super()._prune_in_tx(conn, *args)

    seed = working.SqliteWorkingGraphStore(path, vault_root=vault, home=home, clock=lambda: NOW)
    ops = [{"op": "add", "id": "seed", "type": "finding", "text": "synthetic"}]
    seed.update(app="appx", session_ref="old1", ops=ops)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO nodes (app, session_ref, id, type, text, status, parents_json,"
            " source_json, removed, created_at, updated_at)"
            " SELECT app, 'old' || ?, ?, type, ?, status, parents_json, source_json,"
            " removed, created_at, updated_at FROM nodes WHERE id = 'seed'",
            [(index % 4 + 1, f"n{index}", "数" * 500) for index in range(512)],
        )
        conn.execute("UPDATE sessions SET last_written_epoch = 0")
        conn.executemany(
            "INSERT INTO sessions VALUES ('appx', ?, '1970-01-01T00:00:00Z', 0)",
            [("old2",), ("old3",), ("old4",)],
        )
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    spilled = threading.Event()
    finish = threading.Event()

    def pause(_conn):
        # An uncommitted DELETE transaction has already changed the main file.
        journal = path.with_name(path.name + "-journal")
        assert journal.stat().st_size > 100_000
        probe = (
            "import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], 'rb').read()).hexdigest())"
        )
        observed = subprocess.check_output(
            [sys.executable, "-I", "-B", "-S", "-c", probe, str(path)],
            text=True,
            timeout=5,
        ).strip()
        assert observed != before
        spilled.set()
        assert finish.wait(5)
        if rollback:
            raise sqlite3.OperationalError("synthetic rollback")

    writer = SmallCacheStore(
        path, vault_root=vault, home=home, clock=lambda: NOW, before_commit_hook=pause
    )
    with ThreadPoolExecutor(max_workers=3) as pool:
        update = pool.submit(writer.update, app="appx", session_ref="new", ops=ops)
        try:
            assert spilled.wait(5)
            get = pool.submit(seed.read, app="appx", session_ref="old1")
            context = pool.submit(seed.read_for_context, app="appx", session_ref="new")
            for read in (get, context):
                with pytest.raises(TimeoutError):
                    read.result(timeout=0.15)
        finally:
            finish.set()
        if rollback:
            with pytest.raises(WorkingStoreError, match="store_unavailable"):
                update.result(timeout=5)
        else:
            assert update.result(timeout=5)["results"] == [{"index": 0, "ok": True}]
        assert len(get.result(timeout=5)["nodes"]) == (129 if rollback else 0)
        assert [node["id"] for node in context.result(timeout=5)] == ([] if rollback else ["seed"])

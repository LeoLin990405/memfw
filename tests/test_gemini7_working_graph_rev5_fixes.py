"""Regression tests for rev5 D13 fixes (Codex reaudit N1-N9 + Round 25 Rulings 1-3)."""

from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.ports.working import WorkingStoreError
from memfw.working.store import SqliteWorkingGraphStore, working_store_path

NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)


def _make_store(
    tmp_path: Path,
    *,
    max_rows: int = 10_000,
    max_age_days: int = 30,
    clock: Any = None,
    before_connect_hook: Any = None,
    before_commit_hook: Any = None,
) -> tuple[Path, Path, SqliteWorkingGraphStore]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    vault = tmp_path / "vault"
    vault.mkdir(exist_ok=True)
    path = working_store_path(vault, home=home)
    store = SqliteWorkingGraphStore(
        path,
        vault_root=vault,
        home=home,
        max_rows=max_rows,
        max_age_days=max_age_days,
        clock=clock or (lambda: NOW),
        before_connect_hook=before_connect_hook,
        before_commit_hook=before_commit_hook,
    )
    return home, vault, store


def _flip_db_to_wal(db_path: Path) -> bytes:
    """Switch an existing working DB to WAL with a real write and verify no sidecars remain."""
    conn = sqlite3.connect(str(db_path))
    try:
        mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        assert str(mode).lower() == "wal"
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('wal_probe', '1')")
        conn.commit()
    finally:
        conn.close()
    raw = db_path.read_bytes()
    assert raw[18:20] == b"\x02\x02", f"Expected WAL header bytes (2,2), got {raw[18:20]!r}"
    assert sorted(os.listdir(db_path.parent)) == [db_path.name]
    return raw


# ---------------------------------------------------------------------------
# Commit 1: N1 (permission tightening race) + N3 (WAL-safe read-only path)
# ---------------------------------------------------------------------------


def test_n1_existing_non_0600_db_rejected_without_chmod(tmp_path: Path) -> None:
    """N1: pre-existing working DB with mode != 0600 is rejected without chmodding it."""
    _home, _vault, store = _make_store(tmp_path)
    store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "seed"}],
    )
    os.chmod(store.path, 0o644)
    bytes_before = store.path.read_bytes()

    for call in (
        lambda: store.read(app="appx", session_ref="s1"),
        lambda: store.read_for_context(app="appx", session_ref="s1"),
        lambda: store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "g2", "type": "finding", "text": "more"}],
        ),
    ):
        with pytest.raises(WorkingStoreError, match="store_unavailable"):
            call()

    assert stat.S_IMODE(store.path.stat().st_mode) == 0o644
    assert store.path.read_bytes() == bytes_before


@pytest.mark.parametrize("swap_on_call", [1, 2])
def test_n1_hook_swap_to_vault_hardlink_never_chmods_vault_file(
    tmp_path: Path, swap_on_call: int
) -> None:
    """N1: replacing DB path with a vault hardlink in hook never chmods or modifies vault file."""
    home, vault, seed = _make_store(tmp_path)
    seed.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "seed"}],
    )

    vault_file = vault / "innocent.md"
    vault_file.write_bytes(seed.path.read_bytes())
    os.chmod(vault_file, 0o644)
    vault_bytes_before = vault_file.read_bytes()

    calls = 0

    def hook() -> None:
        nonlocal calls
        calls += 1
        if calls == swap_on_call:
            seed.path.unlink()
            os.link(vault_file, seed.path)

    attacker_store = SqliteWorkingGraphStore(
        seed.path,
        vault_root=vault,
        home=home,
        clock=lambda: NOW,
        before_connect_hook=hook,
    )
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        attacker_store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "g2", "type": "finding", "text": "blocked"}],
        )

    assert calls == swap_on_call
    assert stat.S_IMODE(vault_file.stat().st_mode) == 0o644
    assert vault_file.read_bytes() == vault_bytes_before


def test_n1_newly_initialized_store_has_0600_mode(tmp_path: Path) -> None:
    """N1: freshly initialized working DB is created and published with strict 0600 mode."""
    _home, _vault, store = _make_store(tmp_path)
    old_umask = os.umask(0o000)
    try:
        store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "g1", "type": "goal", "text": "fresh"}],
        )
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    ("op_kind", "flip_on_call"),
    [
        ("read", 1),
        ("read_for_context", 1),
        ("update", 1),
        ("update", 2),
    ],
)
def test_n3_wal_flip_in_before_connect_hook_rejected_with_zero_sidecars(
    tmp_path: Path, op_kind: str, flip_on_call: int
) -> None:
    """N3: flipping DB to WAL inside before_connect_hook fails cleanly with zero -wal/-shm."""
    home, vault, seed = _make_store(tmp_path)
    seed.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "seed"}],
    )

    calls = 0
    wal_bytes: list[bytes] = []

    def hook() -> None:
        nonlocal calls
        calls += 1
        if calls == flip_on_call:
            wal_bytes.append(_flip_db_to_wal(seed.path))

    store = SqliteWorkingGraphStore(
        seed.path,
        vault_root=vault,
        home=home,
        clock=lambda: NOW,
        before_connect_hook=hook,
    )

    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        if op_kind == "read":
            store.read(app="appx", session_ref="s1")
        elif op_kind == "read_for_context":
            store.read_for_context(app="appx", session_ref="s1")
        else:
            store.update(
                app="appx",
                session_ref="s1",
                ops=[{"op": "add", "id": "g2", "type": "finding", "text": "blocked"}],
            )

    assert calls == flip_on_call
    assert len(wal_bytes) == 1
    assert sorted(os.listdir(seed.path.parent)) == [seed.path.name]
    assert seed.path.read_bytes() == wal_bytes[0]


def test_n3_concurrent_reader_writer_stress_with_dir_lock(tmp_path: Path) -> None:
    """N3: mode=ro&nolock=1 + dir flock handles concurrent cross-process writes cleanly."""
    home, vault, store = _make_store(tmp_path)
    store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g0", "type": "goal", "text": "seed"}],
    )

    writer_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from memfw.working.store import SqliteWorkingGraphStore\n"
        "s = SqliteWorkingGraphStore(Path(sys.argv[1]), vault_root=Path(sys.argv[2]), "
        "home=Path(sys.argv[3]))\n"
        "for i in range(1, 61):\n"
        "    s.update(app='appx', session_ref='s1', "
        "ops=[{'op': 'add', 'id': f'g{i}', 'type': 'finding', 'text': f'node-{i}'}])\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", writer_code, str(store.path), str(vault), str(home)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    reads = 0
    try:
        while proc.poll() is None:
            res = store.read(app="appx", session_ref="s1")
            assert len(res["nodes"]) >= 1
            ctx = store.read_for_context(app="appx", session_ref="s1")
            assert len(ctx) >= 1
            reads += 2
        stdout, stderr = proc.communicate(timeout=30.0)
        assert proc.returncode == 0, f"writer failed: stdout={stdout} stderr={stderr}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    assert reads > 0
    final = store.read(app="appx", session_ref="s1")
    assert len(final["nodes"]) == 61
    assert sorted(os.listdir(store.path.parent)) == [store.path.name]

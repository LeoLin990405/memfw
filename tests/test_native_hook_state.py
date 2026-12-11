from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Barrier

import pytest

from memfw import hook_state
from memfw.hook_state import HookFailure, enqueue, record_degraded


def _request(queue: Path, session: str) -> Path:
    key = hashlib.sha256(f"test-agent\0{session}".encode()).hexdigest()[:16]
    return queue / f"{key}.json"


def _degrade(state: Path, vault: Path | None = None, elapsed_ms: int = 27) -> None:
    record_degraded(state, vault, "session-start", "test-agent", "timeout", elapsed_ms)


def test_degraded_metadata_and_cap(tmp_path: Path) -> None:
    state = tmp_path / "state"
    vault = tmp_path / "synthetic-vault"
    _degrade(state, vault)
    path = state / "degraded.jsonl"
    entry = json.loads(path.read_bytes())
    assert set(entry) == {"schema", "at", "command", "agent", "reason", "elapsed_ms"}
    assert entry["schema"] == "memfw-hook-degraded/1"
    assert entry["command"] == "session-start"
    assert entry["agent"] == "test-agent"
    assert entry["reason"] == "timeout"
    assert entry["elapsed_ms"] == 27
    assert datetime.fromisoformat(entry["at"]).utcoffset() is not None
    assert b"synthetic-vault" not in path.read_bytes()
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    prior = [json.dumps(entry | {"elapsed_ms": i}).encode() for i in range(1000)]
    path.write_bytes(b"\n".join(prior) + b"\n")
    record_degraded(state, vault, "closing", "/sensitive/path", "bad_args", -1)
    rows = path.read_bytes().splitlines()
    assert len(rows) == 1000
    assert rows[:-1] == prior[1:]
    assert json.loads(rows[-1])["agent"] is None
    assert json.loads(rows[-1])["elapsed_ms"] == 0
    assert b"sensitive" not in rows[-1]


def test_request_file_dedupes_and_updates_timestamp(tmp_path: Path) -> None:
    state = tmp_path / "new" / "state"
    session = "synthetic-session-2"
    enqueue(state, None, "test-agent", session)
    queue = state / "ingest-queue"
    request = _request(queue, session)
    assert list(queue.iterdir()) == [request]
    original = json.loads(request.read_bytes())
    assert original == {
        "schema": "memfw-hook-ingest-request/1",
        "app": "test-agent",
        "session_ref": session,
        "requested_at": original["requested_at"],
    }
    assert datetime.fromisoformat(original["requested_at"]).utcoffset() is not None

    enqueue(state, None, "test-agent", session)
    assert list(queue.iterdir()) == [request]
    second = json.loads(request.read_bytes())
    assert second == original | {"requested_at": second["requested_at"]}
    assert datetime.fromisoformat(second["requested_at"]) >= datetime.fromisoformat(
        original["requested_at"]
    )
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert stat.S_IMODE(queue.stat().st_mode) == 0o700
    assert stat.S_IMODE(request.stat().st_mode) == 0o600
    assert not (state / "degraded.jsonl").exists()


def test_concurrent_producers_observe_queue_cap(tmp_path: Path) -> None:
    state = tmp_path / "state"
    for i in range(199):
        enqueue(state, None, "test-agent", f"previous-{i}")

    gate = Barrier(2)

    def put(session: str) -> str:
        gate.wait(timeout=2)
        try:
            enqueue(state, None, "test-agent", session)
        except HookFailure as failure:
            return failure.reason
        return "queued"

    with ThreadPoolExecutor(2) as workers:
        assert sorted(workers.map(put, ("new-1", "new-2"))) == ["queue_full", "queued"]

    queue = state / "ingest-queue"
    assert len(list(queue.iterdir())) == 200
    enqueue(state, None, "test-agent", "previous-0")
    assert len(list(queue.iterdir())) == 200


def test_concurrent_degraded_records_are_retained(tmp_path: Path) -> None:
    state = tmp_path / "state"
    gate = Barrier(2)

    def insert(elapsed: int) -> None:
        gate.wait(timeout=2)
        _degrade(state, elapsed_ms=elapsed)

    with ThreadPoolExecutor(2) as workers:
        list(workers.map(insert, (11, 22)))
    rows = (state / "degraded.jsonl").read_bytes().splitlines()
    assert sorted(json.loads(row)["elapsed_ms"] for row in rows) == [11, 22]


def test_vault_paths_and_unwritable_directory_are_refused(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(vault, target_is_directory=True)
    for state, root in (
        (vault / "state", vault),
        (vault / "state", alias),
        (alias / "state", vault),
    ):
        _degrade(state, root)
        with pytest.raises(HookFailure, match="^internal$"):
            enqueue(state, root, "test-agent", "synthetic-session")
    assert list(vault.iterdir()) == []

    state = tmp_path / "state"
    state.mkdir(mode=0o500)
    _degrade(state, vault)
    with pytest.raises(HookFailure, match="^internal$"):
        enqueue(state, vault, "test-agent", "synthetic-session")
    assert list(state.iterdir()) == []
    assert stat.S_IMODE(state.stat().st_mode) == 0o500


def test_queue_directory_cannot_be_vault(tmp_path: Path) -> None:
    state = tmp_path / "state"
    vault = state / "ingest-queue"
    vault.mkdir(parents=True)
    with pytest.raises(HookFailure, match="^internal$"):
        enqueue(state, vault, "test-agent", "synthetic-session")
    assert list(state.iterdir()) == [vault]
    assert list(vault.iterdir()) == []


@pytest.mark.parametrize("unsafe_kind", ["symlink", "hardlink", "fifo"])
def test_unsafe_log_and_request_destinations_are_refused(tmp_path: Path, unsafe_kind: str) -> None:
    state = tmp_path / "state"
    queue = state / "ingest-queue"
    queue.mkdir(parents=True)
    foreign = tmp_path / "untouched"
    foreign.write_bytes(b"synthetic")
    log = state / "degraded.jsonl"
    request = _request(queue, "synthetic-session")
    for destination in (log, request):
        if unsafe_kind == "symlink":
            destination.symlink_to(foreign)
        elif unsafe_kind == "hardlink":
            os.link(foreign, destination)
        else:
            os.mkfifo(destination)
    before = [path.lstat().st_ino for path in (log, request)]

    _degrade(state)
    with pytest.raises(HookFailure, match="^internal$"):
        enqueue(state, None, "test-agent", "synthetic-session")
    assert [path.lstat().st_ino for path in (log, request)] == before
    assert foreign.read_bytes() == b"synthetic"
    assert list(queue.iterdir()) == [request]


def test_held_lock_does_not_block_hooks(tmp_path: Path) -> None:
    state = tmp_path / "state"
    _degrade(state)
    log = state / "degraded.jsonl"
    previous = log.read_bytes()
    with (state / "degraded.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        start = time.monotonic()
        _degrade(state)
        with pytest.raises(HookFailure, match="^internal$"):
            enqueue(state, None, "test-agent", "synthetic-session")
        assert time.monotonic() - start < 1
    assert log.read_bytes() == previous
    assert not (state / "ingest-queue").exists()


def test_request_replaced_with_symlink_between_stat_and_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    queue = state / "ingest-queue"
    session = "synthetic-session"
    enqueue(state, None, "test-agent", session)
    request = _request(queue, session)
    foreign = tmp_path / "untouched"
    foreign.write_bytes(request.read_bytes())
    original = foreign.read_bytes()
    original_open = os.open

    def replace_before_open(
        path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        if path == request.name:
            request.unlink()
            request.symlink_to(foreign)
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(hook_state.os, "open", replace_before_open)
    with pytest.raises(HookFailure, match="^internal$"):
        enqueue(state, None, "test-agent", session)
    assert request.is_symlink()
    assert foreign.read_bytes() == original


def test_interrupted_queue_replace_keeps_old_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    queue = state / "ingest-queue"
    session = "synthetic-session"
    enqueue(state, None, "test-agent", session)
    request = _request(queue, session)
    original = request.read_bytes()

    class Deadline(BaseException):
        pass

    def interrupt(*args: object, **kwargs: object) -> None:
        raise Deadline()

    with monkeypatch.context() as patch:
        patch.setattr(hook_state.os, "replace", interrupt)
        with pytest.raises(Deadline):
            enqueue(state, None, "test-agent", session)
    assert list(queue.iterdir()) == [request]
    assert request.read_bytes() == original
    enqueue(state, None, "test-agent", session)


def test_hash_named_directories_do_not_fill_request_slots(tmp_path: Path) -> None:
    state = tmp_path / "state"
    queue = state / "ingest-queue"
    queue.mkdir(parents=True, mode=0o700)
    for index in range(200):
        (queue / f"{index:016x}.json").mkdir()
    enqueue(state, None, "test-agent", "synthetic-session")
    assert sum(path.is_file() for path in queue.iterdir()) == 1


def test_permissive_umask_keeps_state_private(tmp_path: Path) -> None:
    """D10: a lax umask (common on Linux hosts) must not widen hook state modes."""

    state = tmp_path / "lax" / "state"
    previous = os.umask(0o000)
    try:
        enqueue(state, None, "test-agent", "synthetic-session-umask")
        _degrade(state)
    finally:
        os.umask(previous)
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    entries = list(state.rglob("*"))
    assert (state / "ingest-queue").is_dir() and (state / "degraded.jsonl").is_file()
    for entry in entries:
        mode = stat.S_IMODE(entry.lstat().st_mode)
        assert mode == (0o700 if entry.is_dir() else 0o600), (entry.name, oct(mode))

"""Regressions for working-graph round 8 (reaudit #3 I-1 and I-2).

I-1 and I-2 are written against the r7 tip first: both fail there, then pass
after the deadline and clearance filters land.
"""

from __future__ import annotations

import json
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.ports.context import CLOSING_READ_TIMEOUT_S
from memfw.ports.privacy import REMOTE_CLEARANCE
from memfw.ports.working import WorkingStoreError

_LOCK_HOLD_S = 8.0
_PRIVATE_ID = "private-anchor"


def _vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repository:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)
    repo = Repository(tmp_path / "vault")
    repo.init()
    config = repo.read_config()
    config["runtime"] = {"context": {"extended": True}, "working": {"enabled": True}}
    repo.config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    repo.add(
        "Public anchor",
        "Synthetic public anchor",
        memory_id="public-anchor",
        layer=Layer.ANCHOR,
        privacy="public",
    )
    repo.add(
        "Private anchor",
        "Synthetic private anchor",
        memory_id=_PRIVATE_ID,
        layer=Layer.ANCHOR,
        privacy="local-private",
    )
    return repo


def _gateway(repo: Repository) -> Gateway:
    gateway = Gateway(repo.root, app="appx")
    gateway.runtime.clearance = REMOTE_CLEARANCE
    return gateway


def _hold_directory_lock(directory: Path, seconds: float, ready: Path) -> None:
    script = textwrap.dedent(
        """\
        import fcntl, os, sys, time
        directory, seconds, ready = sys.argv[1:]
        fd = os.open(directory, os.O_RDONLY)
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(os.open(ready, os.O_CREAT | os.O_WRONLY, 0o600), b"held")
        time.sleep(float(seconds))
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        """
    )
    import subprocess
    import sys

    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(directory), str(seconds), str(ready)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 5
    while not ready.exists():
        if proc.poll() is not None or time.monotonic() > deadline:
            raise RuntimeError("lock holder did not acquire the directory lock")
        time.sleep(0.01)
    return proc  # type: ignore[return-value]


def test_i1_closing_and_working_read_stop_at_the_shared_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exclusive directory lock must not stall closing past its read budget.

    Closing shares the request's remaining read deadline and comes back as the
    free pack with ``working_timeout``. ``working_read`` shares the 5s port
    budget and returns ``store_unavailable`` instead of waiting out the lock.
    """

    repo = _vault(tmp_path, monkeypatch)
    gateway = _gateway(repo)
    gateway.runtime.working_update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "f1", "type": "finding", "text": "visible finding"}],
    )
    store_dir = gateway.runtime.working_store(repo).path.parent
    ready = tmp_path / "lock-ready"
    proc = _hold_directory_lock(store_dir, _LOCK_HOLD_S, ready)

    def _closing() -> tuple[float, dict[str, Any]]:
        started = time.monotonic()
        payload = gateway.runtime.memory_context(
            v=2, phase="closing", session_ref="s1", app="appx"
        )
        return time.monotonic() - started, payload

    def _reading() -> tuple[float, str | None]:
        started = time.monotonic()
        try:
            gateway.runtime.working_read(session_ref="s1", app="appx")
        except WorkingStoreError as exc:
            return time.monotonic() - started, str(exc)
        return time.monotonic() - started, None

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            closing_future = pool.submit(_closing)
            read_future = pool.submit(_reading)
            closing_elapsed, closing = closing_future.result(timeout=_LOCK_HOLD_S + 5)
            read_elapsed, read_error = read_future.result(timeout=_LOCK_HOLD_S + 5)
    finally:
        proc.wait(timeout=_LOCK_HOLD_S + 5)

    assert closing_elapsed < CLOSING_READ_TIMEOUT_S + 0.75, closing_elapsed
    assert closing["writeback"]["generator"] == "free"
    assert closing["degraded"] == "working_timeout"
    assert len(closing["writeback"]["suggestions"]) == 3
    assert read_error == "store_unavailable"
    assert read_elapsed < 5.5, read_elapsed


def test_i2_working_slot_and_read_hide_invisible_memory_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Remote clearance drops the same mem ids that closing already hides."""

    repo = _vault(tmp_path, monkeypatch)
    gateway = _gateway(repo)
    gateway.runtime.working_update(
        app="appx",
        session_ref="s1",
        ops=[
            {
                "op": "add",
                "id": "pub",
                "type": "finding",
                "text": "ordinary finding",
                "source": ["file:notes.md"],
            },
            {
                "op": "add",
                "id": "refonly",
                "type": "finding",
                "text": "wording without the private id",
                "source": [f"mem:{_PRIVATE_ID}", "file:notes.md"],
            },
            {
                "op": "add",
                "id": "mentioned",
                "type": "finding",
                "text": f"Derived from {_PRIVATE_ID} (private)",
                "source": ["file:notes.md"],
            },
        ],
    )

    pack = gateway.runtime.memory_context(
        v=2, slots=["core", "working"], session_ref="s1", app="appx"
    )
    rendered = json.dumps(pack, ensure_ascii=False)
    assert _PRIVATE_ID not in rendered
    working = next(slot for slot in pack["slots"] if slot["name"] == "working")
    assert working.get("degraded") in (None, "")
    ids = [entry["id"] for entry in working["entries"]]
    assert "working:pub" in ids
    assert "working:mentioned" not in ids
    refonly = next(entry for entry in working["entries"] if entry["id"] == "working:refonly")
    assert f"mem:{_PRIVATE_ID}" not in refonly.get("refs", [])
    assert "file:notes.md" in refonly.get("refs", [])

    read_back = gateway.runtime.working_read(session_ref="s1", app="appx")
    read_ids = [node["id"] for node in read_back["nodes"]]
    assert "mentioned" not in read_ids
    assert "pub" in read_ids
    ref_node = next(node for node in read_back["nodes"] if node["id"] == "refonly")
    assert f"mem:{_PRIVATE_ID}" not in ref_node["source"]
    assert "file:notes.md" in ref_node["source"]

    closing = gateway.runtime.memory_context(
        v=2, phase="closing", session_ref="s1", app="appx"
    )
    closing_text = json.dumps(closing, ensure_ascii=False)
    assert _PRIVATE_ID not in closing_text
    assert "mentioned" not in closing_text


def test_m5_reaps_only_dead_owners_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import subprocess

    repo = _vault(tmp_path, monkeypatch)
    gateway = _gateway(repo)
    gateway.runtime.working_update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "f1", "type": "finding", "text": "visible finding"}],
    )
    store_dir = gateway.runtime.working_store(repo).path.parent
    dead = subprocess.Popen(["/usr/bin/true"])
    dead.wait()
    orphan = store_dir / f".tmp-working-{dead.pid}-abcd1234.sqlite3"
    orphan.write_bytes(b"not a database")
    os.chmod(orphan, 0o600)
    live = subprocess.Popen(["/bin/sleep", "30"])
    try:
        kept = store_dir / f".tmp-working-{live.pid}-abcd1234.sqlite3"
        kept.write_bytes(b"still publishing")
        os.chmod(kept, 0o600)
        gateway.runtime.working_update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "f2", "type": "finding", "text": "second finding"}],
        )
        assert not orphan.exists()
        assert kept.is_file()
    finally:
        live.kill()
        live.wait(timeout=5)


def test_m7_working_prefix_is_not_a_cited_id(tmp_path: Path) -> None:
    from memfw.runtime.auth_meta import verify_writeback_outer

    out = verify_writeback_outer(
        {
            "schema": "memfw-writeback/1",
            "advisory": True,
            "generator": "free",
            "cited_ids": ["working:n1", "file:notes.md"],
            "cited_basis": "metering",
            "suggestions": [],
        },
        vault_root=tmp_path,
        memory_visible=lambda _memory_id: True,
        task_visible=lambda _task_id: True,
        invisible_mem_ids=set(),
        invisible_task_ids=set(),
        max_cited_ids=20,
    )
    assert out["cited_ids"] == ["file:notes.md"]

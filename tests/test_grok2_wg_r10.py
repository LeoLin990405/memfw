"""r10: working outputs follow the catalog delete-marker verdict.

A ``mem:`` id marked deleted in the FTS catalog must not appear in the closing
working suggestions, ``working_read``, or a handoff attachment. With admission
off those outputs stay as they were. A catalog strict read-only mode refuses
(active WAL, symlink, sidecar) is invisible, not an error. Each stage reads
the catalog once.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml
from memfw_catalog.registration import record_projection
from memfw_catalog.store import create_schema

from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.runtime.runtime import Runtime
from tests.conversation_fixtures import turn, write_store

_KEEP = "m-keep"
_VICTIM = "m-victim"


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    (tmp_path / "home").mkdir()
    (tmp_path / "xdg").mkdir()
    for var in (
        "MEMFW_MCP_CLEARANCE",
        "MEMFW_ALLOWED_SOURCES",
        "MEMFW_TENANT",
        "MEMFW_APP",
        "MEMFW_CATALOG_DB",
        "MEMFW_CATALOG_ADMIT_FTS",
        "MEMFW_CATALOG_ADMIT_HYBRID",
        "MEMFW_CATALOG_ADMIT_RECALL",
        "MEMFW_WORKING_GRAPH",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    ):
        monkeypatch.delenv(var, raising=False)


def _catalog_with_tombstones(db_path: Path, refs: Sequence[str]) -> Path:
    """A clean catalog (no WAL or journal) holding ``refs`` as delete markers."""

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        create_schema(conn)
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('authority_head', 'head-1')")
        for ref in refs:
            conn.execute(
                "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
                (ref, "deleted", "2026-12-03T07:00:00+00:00"),
            )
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
        conn.execute("PRAGMA journal_mode=DELETE")
    finally:
        conn.close()
    for suffix in ("-wal", "-journal", "-shm"):
        assert not Path(f"{db_path}{suffix}").exists()
    return db_path


def _vault(tmp_path: Path) -> Repository:
    store = tmp_path / "conversations.sqlite3"
    write_store(
        store,
        [
            turn(
                "appx",
                "sess-1",
                0,
                "user",
                "Goal: prepare a synthetic handoff.",
                "2026-12-07T10:00:00Z",
            )
        ],
    )
    repo = Repository(tmp_path / "vault")
    repo.init()
    config = repo.read_config()
    config["conversation_store"] = {"path": str(store)}
    config["conversation_share"] = {"enabled": True}
    config["runtime"] = {"context": {"extended": True}, "working": {"enabled": True}}
    repo.config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    repo.add(
        "Keep anchor",
        "Synthetic public anchor that stays",
        memory_id=_KEEP,
        layer=Layer.ANCHOR,
        privacy="public",
    )
    repo.add(
        "Victim anchor",
        "Synthetic public anchor the catalog may delete",
        memory_id=_VICTIM,
        layer=Layer.ANCHOR,
        privacy="public",
    )
    assert (repo.root / "memories" / f"{_VICTIM}.md").is_file()
    return repo


def _seed(gateway: Gateway) -> None:
    gateway.runtime.working_update(
        app="appx",
        session_ref="sess-1",
        ops=[
            {
                "op": "add",
                "id": "keep",
                "type": "finding",
                "text": "ordinary finding",
                "source": [f"mem:{_KEEP}", "file:notes.md"],
            },
            {
                "op": "add",
                "id": "refonly",
                "type": "finding",
                "text": "wording without the deleted id",
                "source": [f"mem:{_VICTIM}", "file:notes.md"],
            },
            {
                "op": "add",
                "id": "mentioned",
                "type": "finding",
                "text": f"Derived from {_VICTIM} (catalog)",
                "source": ["file:notes.md"],
            },
        ],
    )


def _handoff(gateway: Gateway) -> dict[str, Any]:
    replies: list[dict[str, Any]] = []
    gateway.respond = replies.append  # type: ignore[method-assign]
    gateway.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "conversations_handoff",
                "arguments": {"session_id": "sess-1", "app": "appx", "session_ref": "sess-1"},
            },
        }
    )
    result = replies[0]["result"]
    assert result.get("isError") is not True, result
    return json.loads(result["content"][0]["text"])


def _working_slot(gateway: Gateway) -> dict[str, Any]:
    pack = gateway.runtime.memory_context(
        v=2, slots=["core", "working"], session_ref="sess-1", app="appx"
    )
    return next(slot for slot in pack["slots"] if slot["name"] == "working")


def test_catalog_deleted_mem_id_is_absent_from_working_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three working paths, one catalog read each; admission off is unchanged."""

    calls = {"n": 0}
    real = Runtime._catalog_memory_exclusion

    def _counted() -> Any:
        calls["n"] += 1
        return real()

    monkeypatch.setattr(Runtime, "_catalog_memory_exclusion", staticmethod(_counted))

    repo = _vault(tmp_path)
    gateway = Gateway(repo.root, app="appx")
    assert gateway.runtime.clearance is None
    _seed(gateway)

    def _one(label: str, fn: Any) -> Any:
        before = calls["n"]
        value = fn()
        assert calls["n"] - before == 1, label
        return value

    def _read() -> dict[str, Any]:
        return gateway.runtime.working_read(session_ref="sess-1", app="appx")

    def _close() -> dict[str, Any]:
        before = calls["n"]
        value = gateway.runtime.memory_context(
            v=2, phase="closing", session_ref="sess-1", app="appx"
        )
        # Metering is off, so history does not read. The working stage reads
        # once and the output phase reads once. Three nodes must not add reads.
        assert calls["n"] - before == 2
        return value

    read_off = _one("working_read", _read)
    handoff_off = _one("handoff", lambda: _handoff(gateway))
    slot_off = _one("working slot", lambda: _working_slot(gateway))
    closing_off = _close()

    def _has_victim(payload: Any) -> bool:
        return _VICTIM in json.dumps(payload, ensure_ascii=False)

    assert _has_victim(read_off)
    assert _has_victim(handoff_off)
    assert _has_victim(slot_off)
    assert _has_victim(closing_off)
    assert f"mem:{_VICTIM}" in json.dumps(read_off["nodes"])

    db = _catalog_with_tombstones(tmp_path / "cat" / "c.sqlite3", [f"mem:{_VICTIM}"])
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(db))
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")

    read_on = _one("working_read admitted", _read)
    handoff_on = _one("handoff admitted", lambda: _handoff(gateway))
    slot_on = _one("working slot admitted", lambda: _working_slot(gateway))
    closing_on = _close()
    for payload in (read_on, handoff_on, slot_on, closing_on):
        assert not _has_victim(payload)

    # Active WAL: strict read-only refuses the catalog. Every memory id is
    # invisible and the read does not raise. ``m-keep`` disappearing (not only
    # the tombstoned id) shows this took the unreadable path.
    Path(f"{db}-wal").write_bytes(b"active")
    read_wal = _one("working_read wal", _read)
    handoff_wal = _one("handoff wal", lambda: _handoff(gateway))
    slot_wal = _one("working slot wal", lambda: _working_slot(gateway))
    closing_wal = _close()
    for payload in (read_wal, handoff_wal, slot_wal, closing_wal):
        rendered = json.dumps(payload, ensure_ascii=False)
        assert _VICTIM not in rendered
        assert _KEEP not in rendered
        assert "ordinary finding" in rendered

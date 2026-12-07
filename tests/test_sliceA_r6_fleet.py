"""Slice A round 6: newest private history, and notes without the unified switch."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.ports.privacy import current_unified
from memfw.recall.coordinator import RecallHit

PRIVATE_TITLE = "Quill Private Title r6"
PRIVATE_SNIPPET = "quill-private-snippet-r6"
PUBLIC_TITLE = "Quill Public Title r6"
PUBLIC_SNIPPET = "quill-public-snippet-r6"
NULL_NOTE_TITLE = "Null Privacy Title r6"
NULL_NOTE_PATH = "guides/null-privacy.md"
NULL_NOTE_SNIPPET = "null-privacy-snippet-r6"
SHOWN_NOTE_TITLE = "Shown Note Title r6"
SHOWN_NOTE_SNIPPET = "shown-note-snippet-r6"
NULL_MEMORY_TITLE = "Null Memory Title r6"
NULL_MEMORY_SNIPPET = "null-memory-snippet-r6"


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in (
        "MEMFW_MCP_CLEARANCE",
        "MEMFW_MCP_FLEET_COMPAT",
        "MEMFW_ROOT",
        "MEMFW_CATALOG_DB",
        "MEMFW_APP",
    ):
        monkeypatch.delenv(name, raising=False)


def _call(
    gateway: Gateway,
    name: str,
    arguments: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> Any:
    capsys.readouterr()
    gateway.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    raw = capsys.readouterr().out.strip()
    assert raw
    response = json.loads(raw)
    assert "error" not in response, response
    result = response["result"]
    assert result["isError"] is False, result
    return json.loads(result["content"][0]["text"])


def _terminal_hash(repository: Repository, memory_id: str) -> str:
    terminal = None
    for event in repository.events():
        if event.memory_id == memory_id and isinstance(event.after_hash, str):
            terminal = event.after_hash
    assert terminal
    return terminal


def _history_meta(repository: Repository, memory_id: str, digest: str) -> Path:
    return repository.history_dir / memory_id / f"{digest}.meta.json"


def _plant_index(root: Path, memory_id: str, title: str, privacy: str) -> None:
    database = root / ".memory-hybrid.sqlite"
    frontmatter = json.dumps(
        {"id": memory_id, "title": title, "privacy": privacy},
        sort_keys=True,
    )
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                mtime REAL NOT NULL,
                frontmatter TEXT NOT NULL,
                tags TEXT NOT NULL,
                course TEXT NOT NULL
            )
            """
        )
        connection.execute("DELETE FROM notes WHERE path = ?", (f"{memory_id}.md",))
        connection.execute(
            """
            INSERT INTO notes
                (path, title, content_hash, mtime, frontmatter, tags, course)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (f"{memory_id}.md", title, "0" * 64, 0.0, frontmatter, "", ""),
        )


def _mapping_from_fenced(raw: str) -> dict[str, Any]:
    text = raw.replace("\r\n", "\n")
    lines = text.split("\n")
    assert lines[0] == "---"
    close = lines.index("---", 1)
    loaded = yaml.safe_load("\n".join(lines[1:close]))
    assert isinstance(loaded, dict)
    return loaded


def _write_private_then_delete(
    tmp_path: Path,
    *,
    memory_id: str,
    mode: str,
) -> tuple[Repository, str]:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add(
        PUBLIC_TITLE,
        f"body {PUBLIC_SNIPPET}",
        memory_id=memory_id,
        privacy="public",
    )
    repository.update(
        memory_id,
        title=PRIVATE_TITLE,
        body=f"body {PRIVATE_SNIPPET}",
        privacy="local-private",
    )
    newest = _terminal_hash(repository, memory_id)
    meta = _history_meta(repository, memory_id, newest)
    if mode == "schema2":
        payload = json.loads(meta.read_text(encoding="utf-8"))
        metadata = _mapping_from_fenced(str(payload["frontmatter"]))
        assert metadata["privacy"] == "local-private"
        rewritten = {
            "schema_version": 2,
            "metadata": metadata,
            "body_hash": payload["body_hash"],
        }
        if "base_hash" in payload:
            rewritten["base_hash"] = payload["base_hash"]
        meta.write_text(json.dumps(rewritten, sort_keys=True) + "\n", encoding="utf-8")
    elif mode == "corrupt":
        meta.write_text("{", encoding="utf-8")
    elif mode == "same-mtime":
        decoy = repository.history_dir / memory_id / f"{'f' * 64}.md"
        decoy.write_text(
            "---\nprivacy: public\ntitle: Decoy Public r6\n---\n"
            f"body {PUBLIC_SNIPPET}\n",
            encoding="utf-8",
        )
        stamp = time.time()
        for path in (repository.history_dir / memory_id).iterdir():
            os.utime(path, (stamp, stamp))
    (repository.memories_dir / f"{memory_id}.md").unlink()
    _plant_index(repository.root, memory_id, PUBLIC_TITLE, "public")
    return repository, newest


def _stub_search(monkeypatch: pytest.MonkeyPatch, gateway: Gateway, memory_id: str) -> None:
    def search(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "mode": "fts",
            "degraded": False,
            "errors": [],
            "model_versions": {},
            "results": [
                {
                    "id": memory_id,
                    "title": PRIVATE_TITLE,
                    "snippet": PRIVATE_SNIPPET,
                    "score": 1.0,
                    "source": "manual",
                    "path": f"memories/{memory_id}.md",
                }
            ],
        }

    monkeypatch.setattr(gateway.runtime, "search", search)


def _stub_recall_hit(
    monkeypatch: pytest.MonkeyPatch, gateway: Gateway, memory_id: str
) -> None:
    original = gateway.runtime.build_recall_kernel

    def build(*args: Any, **kwargs: Any) -> Any:
        kernel = original(*args, **kwargs)
        search = kernel.search

        def patched(query: str, boundary: Any) -> Any:
            outcome = search(query, boundary)
            extra = RecallHit(
                memory_id=memory_id,
                score=1.0,
                providers=("fts",),
                ranks={"fts": 1},
                provider_scores={"fts": 1.0},
            )
            return replace(outcome, hits=(*outcome.hits, extra))

        kernel.search = patched
        return kernel

    monkeypatch.setattr(gateway.runtime, "build_recall_kernel", build)


def _assert_absent(payload: dict[str, Any], memory_id: str) -> None:
    dumped = json.dumps(payload)
    assert memory_id not in dumped
    assert PRIVATE_TITLE not in dumped
    assert PRIVATE_SNIPPET not in dumped


@pytest.mark.parametrize("mode", ["schema3", "schema2", "same-mtime", "corrupt"])
def test_remote_tools_omit_newest_private_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    memory_id = f"mem-r6-{mode}"
    repository, _newest = _write_private_then_delete(tmp_path, memory_id=memory_id, mode=mode)
    gateway = Gateway(repository.root, fleet_compat=True)
    _stub_search(monkeypatch, gateway, memory_id)
    _stub_recall_hit(monkeypatch, gateway, memory_id)
    args = {"query": "history-probe"}
    search = _call(gateway, "memory_search", args, capsys)
    explore = _call(gateway, "memory_explore", args, capsys)
    recall = _call(gateway, "recall", args, capsys)
    for payload in (search, explore, recall):
        _assert_absent(payload, memory_id)


def test_schema3_public_history_beats_a_private_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    memory_id = "mem-r6-public-history"
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add(
        PUBLIC_TITLE,
        f"body {PUBLIC_SNIPPET}",
        memory_id=memory_id,
        privacy="public",
    )
    repository.update(memory_id, title=PUBLIC_TITLE)
    (repository.memories_dir / f"{memory_id}.md").unlink()
    _plant_index(repository.root, memory_id, PUBLIC_TITLE, "local-private")
    gateway = Gateway(repository.root, fleet_compat=True)

    def search(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "mode": "fts",
            "degraded": False,
            "errors": [],
            "model_versions": {},
            "results": [
                {
                    "id": memory_id,
                    "title": PUBLIC_TITLE,
                    "snippet": PUBLIC_SNIPPET,
                    "score": 1.0,
                    "source": "manual",
                    "path": f"memories/{memory_id}.md",
                }
            ],
        }

    monkeypatch.setattr(gateway.runtime, "search", search)
    explore = _call(gateway, "memory_explore", {"query": "history-probe"}, capsys)
    dumped = json.dumps(explore)
    assert memory_id in dumped
    assert PUBLIC_TITLE in dumped


def test_schema2_public_metadata_beats_a_private_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    memory_id = "mem-r6-schema2-public"
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add(
        PUBLIC_TITLE,
        f"body {PUBLIC_SNIPPET}",
        memory_id=memory_id,
        privacy="public",
    )
    repository.update(memory_id, title=PUBLIC_TITLE)
    newest = _terminal_hash(repository, memory_id)
    meta = _history_meta(repository, memory_id, newest)
    payload = json.loads(meta.read_text(encoding="utf-8"))
    metadata = _mapping_from_fenced(str(payload["frontmatter"]))
    assert metadata["privacy"] == "public"
    rewritten = {
        "schema_version": 2,
        "metadata": metadata,
        "body_hash": payload["body_hash"],
    }
    if "base_hash" in payload:
        rewritten["base_hash"] = payload["base_hash"]
    meta.write_text(json.dumps(rewritten, sort_keys=True) + "\n", encoding="utf-8")
    (repository.memories_dir / f"{memory_id}.md").unlink()
    _plant_index(repository.root, memory_id, PUBLIC_TITLE, "local-private")
    gateway = Gateway(repository.root, fleet_compat=True)

    def search(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "mode": "fts",
            "degraded": False,
            "errors": [],
            "model_versions": {},
            "results": [
                {
                    "id": memory_id,
                    "title": PUBLIC_TITLE,
                    "snippet": PUBLIC_SNIPPET,
                    "score": 1.0,
                    "source": "manual",
                    "path": f"memories/{memory_id}.md",
                }
            ],
        }

    monkeypatch.setattr(gateway.runtime, "search", search)
    explore = _call(gateway, "memory_explore", {"query": "history-probe"}, capsys)
    dumped = json.dumps(explore)
    assert memory_id in dumped
    assert PUBLIC_TITLE in dumped


def test_notes_null_stays_hidden_and_memory_null_uses_legacy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import memfw.runtime.fleet_compat as fleet_compat

    seen: list[bool] = []
    original = fleet_compat._compat_privacy_level

    def spy(*args: Any, **kwargs: Any) -> str:
        seen.append(current_unified())
        return original(*args, **kwargs)

    monkeypatch.setattr(fleet_compat, "_compat_privacy_level", spy)

    class _Notes:
        legacy_privacy_default = "public"

        def search(self, query: str, limit: int) -> list[dict[str, Any]]:
            del query
            rows = [
                {
                    "path": NULL_NOTE_PATH,
                    "title": NULL_NOTE_TITLE,
                    "snippet": NULL_NOTE_SNIPPET,
                    "score": 1.0,
                    "privacy": None,
                },
                {
                    "path": "guides/shown-note.md",
                    "title": SHOWN_NOTE_TITLE,
                    "snippet": SHOWN_NOTE_SNIPPET,
                    "score": 0.4,
                    "privacy": "public",
                },
            ]
            return rows[:limit]

        def read(self, path: str) -> str:
            if path == NULL_NOTE_PATH:
                return (
                    "---\nprivacy: null\n---\n"
                    f"# {NULL_NOTE_TITLE}\n\n{NULL_NOTE_SNIPPET}\n"
                )
            return (
                "---\nprivacy: public\n---\n"
                f"# {SHOWN_NOTE_TITLE}\n\n{SHOWN_NOTE_SNIPPET}\n"
            )

    notes_root = tmp_path / "notes-vault"
    repository = Repository(notes_root)
    repository.init()
    gateway = Gateway(notes_root, fleet_compat=True, notes_gateway=_Notes())
    args = {"query": "synthetic", "source": "qmd", "limit": 5}
    try:
        searched = _call(gateway, "notes_search", args, capsys)
        explored = _call(gateway, "notes_explore", args, capsys)
    finally:
        gateway.close_notes_gateway()
    for payload in (searched, explored):
        dumped = json.dumps(payload)
        assert NULL_NOTE_TITLE not in dumped
        assert NULL_NOTE_PATH not in dumped
        assert NULL_NOTE_SNIPPET not in dumped
        assert SHOWN_NOTE_TITLE in dumped
        assert SHOWN_NOTE_SNIPPET in dumped
    assert seen
    assert all(item is False for item in seen)

    seen.clear()
    memory_root = tmp_path / "memory-vault"
    memory = Repository(memory_root)
    memory.init()
    config = memory.read_config()
    config["legacy_privacy_default"] = "public"
    memory.configure(config)
    memory.add(
        NULL_MEMORY_TITLE,
        f"body {NULL_MEMORY_SNIPPET}",
        memory_id="mem-r6-null",
        privacy="public",
    )
    path = memory.memories_dir / "mem-r6-null.md"
    text = path.read_text(encoding="utf-8")
    assert "privacy: public" in text
    path.write_text(text.replace("privacy: public", "privacy: null", 1), encoding="utf-8")
    MemoryIndex(memory.index_path).rebuild(memory)
    memory_gateway = Gateway(memory.root, fleet_compat=True)
    found = _call(memory_gateway, "memory_search", {"query": NULL_MEMORY_SNIPPET}, capsys)
    dumped = json.dumps(found)
    assert "mem-r6-null" in dumped
    assert NULL_MEMORY_TITLE in dumped
    assert seen
    assert all(item is True for item in seen)

"""0.8.1 step 19: progress visibility before the page, with or without since.

A public caller asks for progress and does not pass since. Five or more
stronger local-private events must not fill the page ahead of one weaker
public event. limit=2 and limit=25 both have to return that public event.

The same prefilter can hit the memory deadline. On mode still has to write
the degraded shadow line for that timeout.
"""

from __future__ import annotations

import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.runtime import fleet_compat


def _recall(root: Path, limit: int, *, since: str | None = None) -> dict[str, Any]:
    gateway = Gateway(root, app="codex", clearance="public", fleet_compat=True)
    responses: list[dict[str, Any]] = []
    gateway.respond = responses.append  # type: ignore[method-assign]
    arguments: dict[str, Any] = {
        "query": "Spectrograph", "intent": "progress", "limit": limit,
    }
    if since is not None:
        arguments["since"] = since
    gateway.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "recall", "arguments": arguments},
    })
    result = responses.pop()["result"]
    assert not result.get("isError"), result
    return dict(json.loads(result["content"][0]["text"]))


def _vault(tmp_path: Path, private_count: int) -> Repository:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    config = repo.read_config()
    config["runtime"] = {"recall": {"adapter_mode": "off"}}
    repo.configure(config)
    when = datetime(2026, 6, 1, tzinfo=UTC)
    for index in range(private_count):
        writer = Repository(vault, clock=lambda moment=when: moment)
        identifier = f"priv-{index:02d}"
        writer.add(
            "Spectrograph Spectrograph Spectrograph", "Spectrograph log",
            tags=[f"fleet_path:feedback-change-event-{identifier}.md"],
            memory_id=identifier, privacy="local-private",
        )
    writer = Repository(vault, clock=lambda moment=when: moment)
    writer.add(
        "Weekly note",
        "A long unrelated note mentions Spectrograph once near its end.",
        tags=["fleet_path:feedback-change-event-new-weak.md"],
        memory_id="new-weak", privacy="public",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    return repo


@pytest.mark.parametrize("private_count", [5, 25])
def test_progress_without_since_keeps_the_public_event(
    tmp_path: Path, private_count: int,
) -> None:
    """Invisible events must not occupy the page when since is omitted."""

    repo = _vault(tmp_path, private_count)
    for limit in (2, 25):
        page = _recall(repo.root, limit)
        assert page.get("degraded") in (None, {}, False, [])
        assert {row["id"] for row in page.get("events") or []} == {"new-weak"}, (
            private_count, limit,
        )
        assert "priv-" not in json.dumps(page)


def test_prefilter_timeout_still_writes_the_shadow_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timeout inside the progress prefilter still appends the degraded line."""

    area = tmp_path.resolve()
    repo = _vault(area, 24)
    log = area / "outside" / "trace.jsonl"
    log.parent.mkdir()
    config = repo.read_config()
    config["runtime"] = {"recall": {
        "adapter_mode": "on",
        "shadow_log": str(log),
        "total_timeout_seconds": 10.0,
        "source_timeouts": {"memory": 1.0, "shadow": 8.0},
    }}
    repo.configure(config)
    real_inspect = fleet_compat._inspect_live_memory_file

    def slow_inspect(*args: Any, **kwargs: Any) -> Any:
        if sys._getframe(1).f_code.co_name == "_events_since_before_page":
            time.sleep(0.25)
        return real_inspect(*args, **kwargs)

    monkeypatch.setattr(fleet_compat, "_inspect_live_memory_file", slow_inspect)
    gateway = Gateway(repo.root, app="codex", clearance="public", fleet_compat=True)
    responses: list[dict[str, Any]] = []
    gateway.respond = responses.append  # type: ignore[method-assign]
    gateway.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "recall", "arguments": {
            "query": "Spectrograph", "intent": "progress", "limit": 2,
            "since": "2026-01-01T00:00:00Z",
        }},
    })
    result = responses.pop()["result"]
    assert not result.get("isError"), result
    page = dict(json.loads(result["content"][0]["text"]))
    assert page["degraded"].get("memory") == "source_timeout:memory"
    assert "priv-" not in json.dumps(page)
    assert gateway.runtime.drain_recall_shadow()
    rows = [
        json.loads(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(
        row.get("reason") == "source_timeout:memory" and row.get("degraded") is True
        for row in rows
    )

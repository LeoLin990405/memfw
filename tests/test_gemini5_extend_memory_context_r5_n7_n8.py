"""Canon TDD tests for extend-memory-context rev5 Codex re-audit N7 and N8.

N7: ``task`` 200-item cap applies only when ``runtime.context.extended`` is enabled.
N8: ``phase="closing"`` rejects ``if_version=""`` with
    ``invalid_argument:if_version:not_allowed`` before reading vault or writing metering.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.context import TASK_SLOT
from memfw.context.task import TaskSlotProvider
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.ports.context import MAX_METERING_SLOT_IDS, SlotRequest
from memfw.runtime import build_runtime
from memfw.usage import projection_path

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _write_short_tasks(path: Path, count: int) -> None:
    tasks = [
        {
            "id": f"t-{i:03d}",
            "title": "T",
            "status": "open",
            "next_step": "S",
            "updated_at": "2026-11-20T11:00:00+00:00",
        }
        for i in range(count)
    ]
    payload = {
        "schema": "memfw-task-view/1",
        "generated_at": "2026-11-20T12:00:00+00:00",
        "tasks": tasks,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _make_vault(tmp_path: Path, *, runtime_cfg: dict[str, Any]) -> Repository:
    vault = tmp_path / "vault"
    repo = Repository(vault, clock=lambda: NOW)
    repo.init()
    repo.add("Anchor One", "Synthetic anchor rule A.", memory_id="a-1", layer=Layer.ANCHOR)
    cfg = repo.read_config()
    cfg["runtime"] = runtime_cfg
    repo.configure(cfg)
    return repo


def _rpc(gateway: Gateway, method: str, params: Any = None) -> dict[str, Any]:
    sent: list[dict[str, Any]] = []
    gateway.respond = sent.append  # type: ignore[method-assign]
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        msg["params"] = params
    gateway.handle(msg)
    assert len(sent) == 1
    return sent[0]


class _SpyUsageSink:
    """Usage sink spy that records every call made to it."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def record(self, signal: Any) -> None:
        self.calls.append("record")

    def returned_item_ids(self, **kwargs: Any) -> tuple[str, ...]:
        self.calls.append("returned_item_ids")
        return ()

    def session_used_ids(self, **kwargs: Any) -> tuple[str, ...]:
        self.calls.append("session_used_ids")
        return ()

    def record_context_assembly(self, **kwargs: Any) -> None:
        self.calls.append("record_context_assembly")

    def record_context_closing(self, **kwargs: Any) -> None:
        self.calls.append("record_context_closing")


# --- N7: task 200-item cap applies only when extended is enabled --------------


def test_r5_n7_task_without_extended_returns_all_201_items(tmp_path: Path) -> None:
    view_path = tmp_path / "tasks-201.json"
    _write_short_tasks(view_path, 201)
    repo = _make_vault(
        tmp_path,
        runtime_cfg={
            "context": {
                "extended": False,
                "task": {
                    "view_file": str(view_path),
                    "max_items": 201,
                    "privacy": "shared",
                },
            }
        },
    )
    rt = build_runtime(repo.root)
    payload = rt.memory_context(limit_tokens=10_000, v=2, slots=[TASK_SLOT], now=NOW)
    slot = payload["slots"][0]
    assert slot["name"] == "task"
    assert "degraded" not in slot
    assert len(slot["entries"]) == 201
    assert slot["overflow"] == 0
    assert slot["truncated_ids"] == []
    assert slot["entries"][0]["id"] == "task:t-000"
    assert slot["entries"][-1]["id"] == "task:t-200"


def test_r5_n7_task_with_extended_caps_at_200_items(tmp_path: Path) -> None:
    view_path = tmp_path / "tasks-201.json"
    _write_short_tasks(view_path, 201)
    repo = _make_vault(
        tmp_path,
        runtime_cfg={
            "context": {
                "extended": True,
                "task": {
                    "view_file": str(view_path),
                    "max_items": 201,
                    "privacy": "shared",
                },
            }
        },
    )
    rt = build_runtime(repo.root)
    payload = rt.memory_context(limit_tokens=10_000, v=2, slots=[TASK_SLOT], now=NOW)
    slot = payload["slots"][0]
    assert slot["name"] == "task"
    assert "degraded" not in slot
    assert len(slot["entries"]) == MAX_METERING_SLOT_IDS
    assert slot["overflow"] == 1
    assert slot["truncated_ids"] == ["task:t-200"]
    assert slot["entries"][0]["id"] == "task:t-000"
    assert slot["entries"][-1]["id"] == "task:t-199"


def test_r5_n7_task_provider_direct_default_cap_stays_200(tmp_path: Path) -> None:
    view_path = tmp_path / "tasks-201.json"
    _write_short_tasks(view_path, 201)
    provider = TaskSlotProvider(view_file=view_path, max_items=201, privacy="shared")
    slot = provider.build(SlotRequest(limit_tokens=10_000, policy="compat_fts", now=NOW))
    assert len(slot.entries) == MAX_METERING_SLOT_IDS
    assert slot.overflow == 1
    assert slot.truncated_ids == ("task:t-200",)


# --- N8: phase="closing" rejects if_version="" --------------------------------


def test_r5_n8_closing_rejects_empty_if_version_before_vault_or_metering(tmp_path: Path) -> None:
    repo = _make_vault(
        tmp_path,
        runtime_cfg={
            "usage": {"enabled": True},
            "context": {"extended": True, "metering": True},
        },
    )
    spy_sink = _SpyUsageSink()
    rt = build_runtime(repo.root, usage_sink=spy_sink)
    repo_factory_calls = 0

    def spy_repo_factory() -> Repository:
        nonlocal repo_factory_calls
        repo_factory_calls += 1
        return Repository(repo.root)

    with pytest.raises(ValueError) as exc:
        rt.memory_context(
            v=2,
            phase="closing",
            if_version="",
            session_ref="sess-n8-1",
            app="alpha",
            now=NOW,
            repository_factory=spy_repo_factory,
        )
    assert str(exc.value) == "invalid_argument:if_version:not_allowed"
    assert repo_factory_calls == 0
    assert spy_sink.calls == []
    assert not projection_path(repo.root).exists()


@pytest.mark.parametrize("fleet_compat", [False, True])
def test_r5_n8_mcp_closing_rejects_empty_if_version_native_and_fleet_compat(
    tmp_path: Path, fleet_compat: bool
) -> None:
    repo = _make_vault(
        tmp_path,
        runtime_cfg={
            "usage": {"enabled": True},
            "context": {"extended": True, "metering": True},
        },
    )
    gw = Gateway(repo.root, app="alpha", fleet_compat=fleet_compat)
    resp = _rpc(
        gw,
        "tools/call",
        {
            "name": "memory_context",
            "arguments": {
                "v": 2,
                "phase": "closing",
                "if_version": "",
                "session_ref": "sess-n8-mcp",
            },
        },
    )
    assert resp["result"]["isError"] is True
    assert resp["result"]["content"][0]["text"] == "invalid_argument:if_version:not_allowed"
    assert not projection_path(repo.root).exists()


@pytest.mark.parametrize("fleet_compat", [False, True])
def test_r5_n8_mcp_closing_without_if_version_succeeds_native_and_fleet_compat(
    tmp_path: Path, fleet_compat: bool
) -> None:
    repo = _make_vault(
        tmp_path,
        runtime_cfg={
            "usage": {"enabled": True},
            "context": {"extended": True, "metering": True},
        },
    )
    gw = Gateway(repo.root, app="alpha", fleet_compat=fleet_compat)
    resp = _rpc(
        gw,
        "tools/call",
        {
            "name": "memory_context",
            "arguments": {
                "v": 2,
                "phase": "closing",
                "session_ref": "sess-n8-ok",
            },
        },
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["v"] == 2
    assert payload["phase"] == "closing"
    assert "writeback" in payload

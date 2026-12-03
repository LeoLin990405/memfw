"""Canon TDD tests for extend-memory-context rev5 D18: N7, N8, N9, and N2 foundation.

N7: ``task`` 200-item cap applies whether ``runtime.context.extended`` is off or on.
N8: ``phase="closing"`` rejects ``if_version=""`` with
    ``invalid_argument:if_version:not_allowed`` before reading vault or writing metering.
N9: ``summarize_context_usage`` counts closing calls without ``session_ref`` in ``no_session_ref``.
N2: ``summarize_context_usage(..., item_visible=...)`` and ``Runtime.context_usage_item_visible``
    re-verify item visibility via minimal frontmatter metadata only (never reading body/title).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from memfw.context import TASK_SLOT
from memfw.context.task import TaskSlotProvider
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.ports.context import MAX_METERING_SLOT_IDS, SlotRequest
from memfw.ports.privacy import REMOTE_CLEARANCE
from memfw.ports.usage import UsageSignal
from memfw.runtime import build_runtime
from memfw.usage import SqliteUsageSink, projection_path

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
    gateway.respond = sent.append  # type: ignore[method-assign,assignment]
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        msg["params"] = params
    gateway.handle(msg)
    assert len(sent) == 1
    return sent[0]


class _SpyUsageSink:
    """Usage sink spy that records every call made to it."""

    name = "spy"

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


# --- N7: task 200-item cap applies regardless of extended ---------------------


@pytest.mark.parametrize("extended", [False, True])
def test_r5_n7_task_caps_at_200_items_regardless_of_extended(
    tmp_path: Path, extended: bool
) -> None:
    view_path = tmp_path / "tasks-201.json"
    _write_short_tasks(view_path, 201)
    repo = _make_vault(
        tmp_path,
        runtime_cfg={
            "context": {
                "extended": extended,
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


# --- N9: closing without session_ref counts toward no_session_ref -------------


def test_r5_n9_summarize_counts_closing_without_session_ref(tmp_path: Path) -> None:
    sink = SqliteUsageSink(tmp_path / "usage.sqlite3")
    session_ids = tuple(f"m-{i:02d}" for i in range(10))
    sink.record_context_assembly(
        at=NOW,
        app="alpha",
        session_ref="sess-a",
        phase="start",
        pack_version="1" * 64,
        call_id="c-a-1",
        slots=[("core", 100, 0, "", 2000, session_ids)],
    )
    sink.record(
        UsageSignal(memory_ids=session_ids[:4], session_ref="sess-a", app="alpha", at=NOW)
    )
    # Two start calls without session_ref (6 items total) + one closing call without session_ref.
    sink.record_context_assembly(
        at=NOW + timedelta(seconds=1),
        app="alpha",
        session_ref="",
        phase="start",
        pack_version="2" * 64,
        call_id="c-nosess-1",
        slots=[("core", 50, 0, "", 2000, ("m-20", "m-21", "m-22"))],
    )
    sink.record_context_assembly(
        at=NOW + timedelta(seconds=2),
        app="alpha",
        session_ref="",
        phase="start",
        pack_version="3" * 64,
        call_id="c-nosess-2",
        slots=[("core", 50, 0, "", 2000, ("m-23", "m-24", "m-25"))],
    )
    sink.record_context_closing(
        at=NOW + timedelta(seconds=3),
        app="alpha",
        session_ref="",
        call_id="c-nosess-close",
        cited_count=0,
        suggestion_count=3,
    )

    summary = sink.summarize_context_usage(days=7, now=NOW + timedelta(seconds=10))
    assert summary["returned_items"] == 10
    assert summary["reported_items"] == 4
    assert summary["use_rate"] == 0.4
    assert summary["no_session_ref"] == 3
    assert summary["closing"] == {"calls": 1, "suggestions": 3}


# --- N2: minimal-metadata visibility filtering for context-usage --------------


def test_r5_n2_context_usage_item_visible_filters_without_reading_body(tmp_path: Path) -> None:
    repo = _make_vault(
        tmp_path,
        runtime_cfg={
            "usage": {"enabled": True},
            "context": {"extended": True, "metering": True},
        },
    )
    repo.add("Shared Mem", "Body shared.", memory_id="m-shared", privacy="shared")
    repo.add("Private Mem", "Body private.", memory_id="m-priv", privacy="local-private")
    repo.add("Deleted Mem", "Body deleted.", memory_id="m-del", privacy="shared")
    repo.add("Other Tenant", "Body tenant.", memory_id="m-tenant", tenant="other", privacy="shared")
    repo.add(
        "Change Event",
        "Body event.",
        memory_id="m-event",
        privacy="shared",
        tags=["fleet_path:feedback-change-event-1"],
    )
    repo.add("Body Binary", "Placeholder body.", memory_id="m-binbody", privacy="shared")
    # Corrupt the Markdown body after the closing --- with invalid UTF-8 bytes to prove
    # context_usage_item_visible stops at frontmatter and never reads/decodes the body.
    bin_path = repo.memories_dir / "m-binbody.md"
    raw_bytes = bin_path.read_bytes()
    marker = b"\n---\n"
    idx = raw_bytes.index(marker)
    bin_path.write_bytes(raw_bytes[: idx + len(marker)] + b"\xff\xfe\xfd invalid utf8 body")

    # Delete m-del from the vault.
    (repo.memories_dir / "m-del.md").unlink()

    sink = SqliteUsageSink(tmp_path / "usage.sqlite3")
    returned = (
        "m-shared",
        "m-priv",
        "m-del",
        "m-tenant",
        "m-event",
        "m-binbody",
        "task:t-1",
        "kh:notes/a.md#top",
    )
    sink.record_context_assembly(
        at=NOW,
        app="alpha",
        session_ref="sess-n2",
        phase="start",
        pack_version="4" * 64,
        call_id="c-n2-1",
        slots=[("core", 120, 0, "", 2000, returned)],
    )
    sink.record(
        UsageSignal(
            memory_ids=("m-shared", "m-priv", "m-del", "m-binbody"),
            session_ref="sess-n2",
            app="alpha",
            at=NOW,
        )
    )
    sink.record_used_items(("task:t-1",), session_ref="sess-n2", app="alpha", at=NOW)
    sink.record_context_closing(
        at=NOW + timedelta(seconds=5),
        app="alpha",
        session_ref="sess-n2",
        call_id="c-n2-close",
        cited_count=2,
        suggestion_count=3,
    )

    # Local operator (clearance=None): sees m-shared, m-priv, m-binbody + external kh: ref (4);
    # excludes deleted, other tenant, change event, and unconfigured task:t-1.
    rt_local = build_runtime(repo.root)
    vis_local = rt_local.context_usage_item_visible()
    assert vis_local("m-shared") is True
    assert vis_local("m-priv") is True
    assert vis_local("m-binbody") is True
    assert vis_local("m-del") is False
    assert vis_local("m-tenant") is False
    assert vis_local("m-event") is False
    assert vis_local("task:t-1") is False
    assert vis_local("kh:notes/a.md#top") is True

    summary_local = sink.summarize_context_usage(days=7, now=NOW, item_visible=vis_local)
    assert summary_local["returned_items"] == 4
    assert summary_local["reported_items"] == 3
    assert summary_local["use_rate"] == pytest.approx(0.75)
    assert summary_local["calls_by_phase"] == {"closing": 1, "start": 1}
    assert summary_local["closing"] == {"calls": 1, "suggestions": 3}

    # Remote clearance (public, shared): also excludes m-priv -> 3 visible (2 mem + 1 external).
    rt_remote = build_runtime(repo.root, clearance=REMOTE_CLEARANCE)
    vis_remote = rt_remote.context_usage_item_visible()
    assert vis_remote("m-priv") is False
    assert vis_remote("m-shared") is True
    assert vis_remote("m-binbody") is True

    summary_remote = sink.summarize_context_usage(days=7, now=NOW, item_visible=vis_remote)
    assert summary_remote["returned_items"] == 3
    assert summary_remote["reported_items"] == 2
    assert summary_remote["use_rate"] == pytest.approx(2 / 3)
    assert summary_remote["calls_by_phase"] == {"closing": 1, "start": 1}

"""TDD unit tests for extend-memory-context D5 (task), D6 (recall), D7 (slot_budgets & specs)."""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.context import (
    OPTIONAL_SLOT_SPECS,
    RECALL_SLOT,
    TASK_SLOT,
    OptionalSlotSpec,
)
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.ports.context import ContextSlot, SlotRequest, pack_version_payload
from memfw.runtime import build_runtime

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _write_task_view(
    path: Path, tasks: list[dict[str, Any]], *, schema: str = "memfw-task-view/1"
) -> None:
    payload = {
        "schema": schema,
        "generated_at": "2026-11-20T12:00:00+00:00",
        "tasks": tasks,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _make_vault(
    tmp_path: Path,
    *,
    extended: bool = True,
    recall: bool = False,
    task_cfg: Any = None,
) -> Repository:
    vault = tmp_path / "vault"
    repo = Repository(vault, clock=lambda: NOW)
    repo.init()
    repo.add("Anchor One", "Synthetic anchor rule A. " * 20, memory_id="a-1", layer=Layer.ANCHOR)
    repo.add("Anchor Two", "Synthetic anchor rule B. " * 20, memory_id="a-2", layer=Layer.ANCHOR)
    repo.add("Anchor Three", "Synthetic anchor rule C. " * 20, memory_id="a-3", layer=Layer.ANCHOR)
    repo.add(
        "Proc One", "Synthetic procedure steps. " * 20, memory_id="p-1", memory_type="procedural"
    )
    repo.add(
        "Current Task Memory",
        "当前任务：合成任务甲，不应从记忆推断",
        memory_id="m-fake-task",
    )
    cfg = repo.read_config()
    ctx: dict[str, Any] = {}
    if extended:
        ctx["extended"] = True
    if recall:
        ctx["recall"] = True
    if task_cfg is not None:
        ctx["task"] = task_cfg
    if ctx:
        cfg["runtime"] = {"context": ctx}
    repo.configure(cfg)
    return repo


# --- D5: task slot ------------------------------------------------------------


def test_d5_task_slot_filters_sorts_truncates_and_never_writes_view(tmp_path: Path) -> None:
    view_path = tmp_path / "synthetic-tasks.json"
    tasks = [
        {
            "id": "t-done-1",
            "title": "Done A",
            "status": "done",
            "next_step": "n",
            "updated_at": "2026-11-20T11:59:00+00:00",
        },
        {
            "id": "t-done-2",
            "title": "Done B",
            "status": "done",
            "next_step": "n",
            "updated_at": "2026-11-20T11:58:00+00:00",
        },
        {
            "id": "t-1",
            "title": "Task 1",
            "status": "open",
            "next_step": "step 1",
            "updated_at": "2026-11-20T08:00:00+00:00",
        },
        {
            "id": "t-2",
            "title": "Task 2",
            "status": "in_progress",
            "next_step": "step 2",
            "updated_at": "2026-11-20T10:00:00+00:00",
            "branch": "feat/synth",
        },
        {
            "id": "t-3",
            "title": "X" * 250,
            "status": "blocked",
            "next_step": "Y" * 1200,
            "updated_at": "2026-11-20T11:00:00+00:00",
        },
        {
            "id": "t-4",
            "title": "Task 4",
            "status": "open",
            "next_step": "step 4",
            "updated_at": "2026-11-20T09:00:00+00:00",
        },
        {
            "id": "t-5",
            "title": "Task 5",
            "status": "open",
            "next_step": "step 5",
            "updated_at": "2026-11-20T07:00:00+00:00",
        },
        {
            "id": "t-6",
            "title": "Task 6 oldest",
            "status": "open",
            "next_step": "step 6",
            "updated_at": "2026-11-20T06:00:00+00:00",
        },
    ]
    _write_task_view(view_path, tasks)
    before_bytes = view_path.read_bytes()
    before_mtime = os.stat(view_path).st_mtime_ns

    repo = _make_vault(tmp_path, task_cfg={"view_file": str(view_path), "privacy": "shared"})
    rt = build_runtime(repo.root)
    payload = rt.memory_context(v=2, slots=[TASK_SLOT], now=NOW)
    slot = payload["slots"][0]
    assert slot["name"] == "task"
    assert "degraded" not in slot
    ids = [e["id"] for e in slot["entries"]]
    assert ids == ["task:t-3", "task:t-2", "task:t-4", "task:t-1", "task:t-5"]
    first = slot["entries"][0]
    assert first["kind"] == "task"
    assert len(first["label"]) == 200 and first["label"] == "X" * 200
    assert len(first["text"]) == 1000 and first["text"] == "Y" * 1000
    assert first["count"] is None
    assert first["refs"] == []
    assert first["attrs"] == {
        "status": "blocked",
        "updated_at": "2026-11-20T11:00:00+00:00",
        "branch": None,
    }
    second = slot["entries"][1]
    assert second["attrs"]["branch"] == "feat/synth"
    assert view_path.read_bytes() == before_bytes
    assert os.stat(view_path).st_mtime_ns == before_mtime


def test_d5_task_slot_does_not_infer_from_memories(tmp_path: Path) -> None:
    view_path = tmp_path / "empty-tasks.json"
    _write_task_view(view_path, [])
    repo = _make_vault(tmp_path, task_cfg={"view_file": str(view_path), "privacy": "shared"})
    rt = build_runtime(repo.root)
    payload = rt.memory_context(v=2, slots=[TASK_SLOT], now=NOW)
    slot = payload["slots"][0]
    assert slot["entries"] == []
    assert "degraded" not in slot


def test_d5_task_slot_missing_or_corrupt_degrades_without_leaking_path(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    missing_path = tmp_path / "secret-missing-dir" / "tasks-xyz.json"
    repo = _make_vault(tmp_path, task_cfg={"view_file": str(missing_path), "privacy": "shared"})
    rt = build_runtime(repo.root)
    with caplog.at_level(logging.WARNING):
        p1 = rt.memory_context(v=2, slots=["core", TASK_SLOT], now=NOW)
    assert p1["slots"][0]["name"] == "core" and p1["slots"][0]["entries"]
    assert p1["slots"][1]["name"] == "task" and p1["slots"][1]["degraded"] == "unavailable"
    assert str(missing_path) not in json.dumps(p1)
    assert str(missing_path) not in caplog.text

    bad_path = tmp_path / "secret-bad-file.json"
    bad_path.write_text(json.dumps({"schema": "other/1"}), encoding="utf-8")
    repo2 = _make_vault(tmp_path / "v2", task_cfg={"view_file": str(bad_path), "privacy": "shared"})
    rt2 = build_runtime(repo2.root)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        p2 = rt2.memory_context(v=2, slots=["core", TASK_SLOT], now=NOW)
    assert p2["slots"][0]["name"] == "core" and p2["slots"][0]["entries"]
    assert p2["slots"][1]["name"] == "task" and p2["slots"][1]["degraded"] == "error"
    assert str(bad_path) not in json.dumps(p2)
    assert str(bad_path) not in caplog.text


@pytest.mark.parametrize("privacy", [None, "", "  ", 5, "weird", "local-private"])
def test_d5_task_privacy_default_and_invalid_hidden_under_default_clearance(
    tmp_path: Path, privacy: Any
) -> None:
    view_path = tmp_path / "tasks.json"
    _write_task_view(
        view_path,
        [
            {
                "id": "t-1",
                "title": "T1",
                "status": "open",
                "next_step": "do",
                "updated_at": "2026-11-20T10:00:00+00:00",
            }
        ],
    )
    cfg: dict[str, Any] = {"view_file": str(view_path)}
    if privacy is not None:
        cfg["privacy"] = privacy
    repo = _make_vault(tmp_path, task_cfg=cfg)
    # Default clearance (None -> public,shared) hides local-private task entries.
    rt = build_runtime(repo.root)
    payload = rt.memory_context(v=2, slots=[TASK_SLOT], now=NOW)
    slot = payload["slots"][0]
    assert slot["entries"] == []
    assert "degraded" not in slot

    # Explicit local-private clearance sees them.
    rt_priv = build_runtime(repo.root, clearance=frozenset({"public", "shared", "local-private"}))
    payload_priv = rt_priv.memory_context(v=2, slots=[TASK_SLOT], now=NOW)
    assert len(payload_priv["slots"][0]["entries"]) == 1


def test_d5_task_change_updates_pack_version_and_if_version(tmp_path: Path) -> None:
    view_path = tmp_path / "tasks.json"
    _write_task_view(
        view_path,
        [
            {
                "id": "t-1",
                "title": "T1",
                "status": "open",
                "next_step": "first step",
                "updated_at": "2026-11-20T10:00:00+00:00",
            }
        ],
    )
    repo = _make_vault(tmp_path, task_cfg={"view_file": str(view_path), "privacy": "shared"})
    rt = build_runtime(repo.root)
    p1 = rt.memory_context(v=2, slots=[TASK_SLOT], now=NOW)
    pv1 = p1["pack_version"]
    p_same = rt.memory_context(v=2, slots=[TASK_SLOT], if_version=pv1, now=NOW)
    assert p_same["unchanged"] is True

    _write_task_view(
        view_path,
        [
            {
                "id": "t-1",
                "title": "T1",
                "status": "open",
                "next_step": "changed step",
                "updated_at": "2026-11-20T10:00:00+00:00",
            }
        ],
    )
    p2 = rt.memory_context(v=2, slots=[TASK_SLOT], if_version=pv1, now=NOW)
    assert p2["unchanged"] is False
    assert p2["pack_version"] != pv1


# --- D6: recall slot ----------------------------------------------------------


def test_d6_recall_slot_returns_verbatim_prefix_cards_and_attrs(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path, extended=True, recall=True)
    long_body = "synthetic-orchid " + ("L" * 1500)
    short_body = "synthetic-orchid short body text"
    repo.add("Long Orchid Memory", long_body, memory_id="m-long", privacy="shared")
    repo.add("Short Orchid Memory", short_body, memory_id="m-short", privacy="shared")
    repo.add(
        "Private Orchid Memory",
        "synthetic-orchid private secret",
        memory_id="m-priv",
        privacy="local-private",
    )

    rt = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    rt.ensure_index()
    payload = rt.memory_context(v=2, phase="query", query="synthetic-orchid", now=NOW)
    assert payload["phase"] == "query"
    assert [s["name"] for s in payload["slots"]] == ["recall"]
    entries = payload["slots"][0]["entries"]
    by_id = {e["id"]: e for e in entries}
    assert set(by_id) == {"m-long", "m-short"}
    assert "m-priv" not in by_id
    assert "m-priv" not in payload["slots"][0]["truncated_ids"]
    assert by_id["m-long"]["kind"] == "card"
    assert by_id["m-long"]["text"] == repo.get("m-long").body[:1000]
    assert len(by_id["m-long"]["text"]) == 1000
    assert by_id["m-short"]["text"] == repo.get("m-short").body
    for card in by_id.values():
        assert card["count"] is None
        assert card["refs"] == [f"mem:{card['id']}"]
        assert set(card["attrs"].keys()) == {
            "source",
            "at",
            "epistemic",
            "stale",
            "disputed",
            "score",
        }


def test_d6_recall_error_and_timeout_degrade_only_recall_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path, extended=True, recall=True)
    rt = build_runtime(repo.root)

    def boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("synthetic recall failure")

    monkeypatch.setattr(rt, "recall_query", boom)
    p_err = rt.memory_context(v=2, slots=["core", RECALL_SLOT], query="x", now=NOW)
    assert p_err["slots"][0]["name"] == "core" and p_err["slots"][0]["entries"]
    assert p_err["slots"][1]["name"] == "recall" and p_err["slots"][1]["degraded"] == "error"

    release = threading.Event()

    def slow(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        release.wait(2.0)
        return {"results": []}

    rt.context_slot_timeouts[RECALL_SLOT] = 0.05
    monkeypatch.setattr(rt, "recall_query", slow)
    try:
        p_to = rt.memory_context(v=2, slots=["core", RECALL_SLOT], query="x", now=NOW)
    finally:
        release.set()
    assert p_to["slots"][1]["degraded"] == "timeout"
    assert "source_timeout:recall" in p_to["retrieval_health"]["reasons"]


def test_d6_query_does_not_enter_pack_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path, extended=True, recall=True)
    repo.add("Fixed Card", "Fixed body text", memory_id="m-fixed", privacy="shared")
    rt = build_runtime(repo.root)

    def fixed_recall(query: str, **_kw: Any) -> dict[str, Any]:
        del query
        return {
            "results": [
                {
                    "id": "m-fixed",
                    "title": "Fixed Card",
                    "source": "manual",
                    "recorded_at": "2026-11-20T12:00:00+00:00",
                    "epistemic": "fact",
                    "stale": False,
                    "score": 1.0,
                    "recall_labels": [],
                }
            ]
        }

    monkeypatch.setattr(rt, "recall_query", fixed_recall)
    q1 = "alpha-unique-query-string"
    q2 = "beta-different-query-string"
    p1 = rt.memory_context(v=2, phase="query", query=q1, now=NOW)
    p2 = rt.memory_context(v=2, phase="query", query=q2, now=NOW)
    assert p1["pack_version"] == p2["pack_version"]
    assert q1 not in json.dumps(p1)
    assert q2 not in json.dumps(p2)

    pack = rt.context_pack(
        repo, policy_name="compat_fts", limit_tokens=2000, now=NOW, slots=[RECALL_SLOT], query=q1
    )
    raw = pack_version_payload(pack.slots, pack.policy)
    assert q1.encode() not in raw


# --- D7: slot_budgets, concurrency limit, OPTIONAL_SLOT_SPECS -----------------


def test_d7_slot_budgets_tightens_one_slot_without_affecting_others(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path, extended=True)
    repo.add("Topic Mem", "Body", memory_id="m-top", about=["concept:synth-c"])
    cpath = repo.root / "concepts" / "Concept" / "synth-c.md"
    cpath.parent.mkdir(parents=True, exist_ok=True)
    cpath.write_text(
        "---\noid: concept:synth-c\nclass: Concept\n"
        "pref_label: Synth Concept\nstatus: active\n---\n",
        encoding="utf-8",
    )
    rt = build_runtime(repo.root)
    base = rt.memory_context(v=2, slots=["core", "topics"], limit_tokens=2000, now=NOW)
    tight = rt.memory_context(
        v=2,
        slots=["core", "topics"],
        limit_tokens=2000,
        slot_budgets={"core": 50},
        now=NOW,
    )
    assert tight["slot_budgets"] == {"core": 50}
    assert "slot_budgets" not in base
    assert tight["slots"][0]["used_tokens_est"] <= 50
    assert len(tight["slots"][0]["truncated_ids"]) > len(base["slots"][0]["truncated_ids"])
    assert tight["slots"][1] == base["slots"][1]


def test_d7_task_concurrency_limit_reports_busy(tmp_path: Path) -> None:
    view_path = tmp_path / "tasks.json"
    _write_task_view(view_path, [])
    repo = _make_vault(tmp_path, task_cfg={"view_file": str(view_path), "privacy": "shared"})

    release = threading.Event()
    started = threading.Barrier(3)

    class BlockingTaskProvider:
        name = TASK_SLOT

        def build(self, request: SlotRequest) -> ContextSlot:
            del request
            started.wait(timeout=2.0)
            release.wait(timeout=2.0)
            return ContextSlot(name=TASK_SLOT, entries=(), used_tokens_est=0)

    rt = build_runtime(repo.root, slot_providers={TASK_SLOT: BlockingTaskProvider()})
    rt.context_slot_timeouts[TASK_SLOT] = 0.05

    def call_blocking() -> None:
        rt.memory_context(v=2, slots=[TASK_SLOT], now=NOW)

    t1 = threading.Thread(target=call_blocking)
    t2 = threading.Thread(target=call_blocking)
    t1.start()
    t2.start()
    try:
        started.wait(timeout=2.0)
        p_busy = rt.memory_context(v=2, slots=[TASK_SLOT], now=NOW)
        assert p_busy["slots"][0]["degraded"] == "busy"
    finally:
        release.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)


def test_d7_optional_slot_specs_extensibility_probe_slot(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path, extended=True, recall=True)
    specs_copy = dict(OPTIONAL_SLOT_SPECS)
    specs_copy["probe"] = OptionalSlotSpec(
        name="probe", phases=("start",), timeout_s=1.0, enabled=lambda _o: True
    )

    class ProbeProvider:
        name = "probe"

        def build(self, request: SlotRequest) -> ContextSlot:
            del request
            return ContextSlot(name="probe", entries=(), used_tokens_est=0)

    rt = build_runtime(
        repo.root,
        optional_slot_specs=specs_copy,
        slot_providers={"probe": ProbeProvider()},
    )
    ok = rt.memory_context(v=2, phase="start", slots=["probe"], now=NOW)
    assert ok["phase"] == "start"
    assert [s["name"] for s in ok["slots"]] == ["probe"]
    assert rt.context_slot_timeouts["probe"] == 1.0

    with pytest.raises(ValueError) as exc:
        rt.memory_context(v=2, phase="query", slots=["probe"], query="x", now=NOW)
    assert str(exc.value).startswith("invalid_argument:slots:phase_mismatch")

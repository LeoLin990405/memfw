"""Regression tests for adversarial review findings (C1, I1, I2, M1-M4)."""

from __future__ import annotations

import math
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.context import OPTIONAL_SLOT_SPECS, OptionalSlotSpec, TaskSlotProvider
from memfw.context.writeback import to_evidence_ref
from memfw.core.repository import Repository
from memfw.ports.context import ContextSlot, SlotRequest
from memfw.runtime import build_runtime
from memfw.usage import projection_path

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))


def _vault(tmp_path: Path, *, recall: bool = True, metering: bool = True) -> Repository:
    repo = Repository(tmp_path / "vault", clock=lambda: NOW)
    repo.init()
    cfg = repo.read_config()
    cfg["runtime"] = {
        "usage": {"enabled": True},
        "context": {"extended": True, "recall": recall, "metering": metering},
    }
    repo.configure(cfg)
    return repo


# --- C1: unreadable/failing usage store never crashes or leaks path -----------


def test_c1_unreadable_usage_store_degrades_closing_and_swallows_errors(tmp_path: Path) -> None:
    repo = _vault(tmp_path)
    store_path = projection_path(repo.root)
    store_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    store_path.write_bytes(b"not a valid sqlite file")
    os.chmod(store_path, 0o000)
    try:
        rt = build_runtime(repo.root)
        rt.usage_clock = lambda: NOW

        # closing degrades cited_basis to unavailable rather than crashing
        closing = rt.memory_context(
            v=2, phase="closing", session_ref="sess-1", app="alpha", now=NOW
        )
        assert closing["writeback"]["cited_basis"] == "unavailable"
        assert closing["writeback"]["cited_ids"] == []

        # memory_used still returns ok=True
        assert rt.memory_used(["task:t-1"], "sess-1", app="alpha") == {"ok": True}

        # CLI reports clean error without leaking resolved file path
        runner = CliRunner()
        res = runner.invoke(cli_app, ["eval", "context-usage", "--vault", str(repo.root), "--json"])
        assert res.exit_code == 2
        assert str(store_path) not in res.output
    finally:
        os.chmod(store_path, 0o600)


def test_c1_injected_sink_runtime_error_swallowed(tmp_path: Path) -> None:
    repo = _vault(tmp_path)

    class BrokenSink:
        name = "broken"

        def record(self, signal: Any) -> None:
            del signal
            raise RuntimeError("boom")

        def record_context_assembly(self, **_kw: Any) -> None:
            raise RuntimeError("boom")

        def record_context_closing(self, **_kw: Any) -> None:
            raise RuntimeError("boom")

        def returned_item_ids(self, **_kw: Any) -> tuple[str, ...]:
            raise RuntimeError("boom")

        def session_used_ids(self, **_kw: Any) -> tuple[str, ...]:
            raise RuntimeError("boom")

        def record_used_items(self, *_a: Any, **_kw: Any) -> None:
            raise RuntimeError("boom")

    rt = build_runtime(repo.root, usage_sink=BrokenSink())  # type: ignore[arg-type]
    out = rt.memory_context(v=2, slots=["core"], session_ref="s1", app="alpha", now=NOW)
    assert out["v"] == 2
    closing = rt.memory_context(v=2, phase="closing", session_ref="s1", app="alpha", now=NOW)
    assert closing["writeback"]["cited_basis"] == "unavailable"
    assert rt.memory_used(["task:t-1"], "s1", app="alpha") == {"ok": True}


# --- I1: strict REF-TABLE validation in to_evidence_ref -----------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("m-0001", "mem:m-0001"),
        ("mem:m-0001", "mem:m-0001"),
        ("mem:m-0001@v2", "mem:m-0001@v2"),
        ("kh:notes/a.md", "kh:notes/a.md"),
        ("kh:notes/a.md#Sec", "kh:notes/a.md#Sec"),
        (
            "att:prx-0195c1e0-0000-7000-8000-000000000001:1",
            "att:prx-0195c1e0-0000-7000-8000-000000000001:1",
        ),
        ("alpha:sess-1@42", "alpha:sess-1@42"),
        ("conv:alpha:sess-1@42", "conv:alpha:sess-1@42"),
        ("conv:alpha:sess-1#turn3", "conv:alpha:sess-1#turn3"),
        ("exp:exp-1", "exp:exp-1"),
        ("conversation:alpha/sess-1#t0", "conversation:alpha/sess-1#t0"),
        ("file:src/app.py#L10-20", "file:src/app.py#L10-20"),
        ("wg:sess-1/node-1", "wg:sess-1/node-1"),
    ],
)
def test_i1_to_evidence_ref_accepts_valid_ref_table_forms(raw: str, expected: str) -> None:
    assert to_evidence_ref(raw) == expected


@pytest.mark.parametrize(
    "invalid",
    [
        "task:t-1",
        "wiki:wiki-0123456789abcdef",
        "wiki-0123456789abcdef",
        "mem:wiki-0123456789abcdef",
        "mem:",
        "kh:",
        "kh:/etc/passwd",
        "kh:../escape.md",
        "kh:notes/a.md#",
        "att:bad",
        "file:/etc/passwd",
        "file:~/secret",
        "file:a/../b.py",
        "file:a.py#L20-10",
        "exp:",
        "wg:bad",
        "conversation:alpha/sess-1",
        "conversation:bad#tabc",
        "http://user@host",
        "foo:bar@baz",
        "concept:abc",
    ],
)
def test_i1_to_evidence_ref_rejects_malformed_or_forbidden_refs(invalid: str) -> None:
    assert to_evidence_ref(invalid) is None


# --- I2 & M3: phase=query slots shape & spec-derived query slots & v1 phase ---


@pytest.mark.parametrize("bad_slots", [[], "recall", ["recall", "recall"], ["core"]])
def test_i2_query_phase_rejects_invalid_slots_with_phase_mismatch(
    tmp_path: Path, bad_slots: Any
) -> None:
    repo = _vault(tmp_path)
    rt = build_runtime(repo.root)
    with pytest.raises(ValueError) as exc:
        rt.memory_context(v=2, phase="query", slots=bad_slots, query="x", now=NOW)
    assert str(exc.value).startswith("invalid_argument:slots:phase_mismatch")


def test_i2_custom_query_phase_slot_derived_from_optional_slot_specs(tmp_path: Path) -> None:
    repo = _vault(tmp_path)
    specs = dict(OPTIONAL_SLOT_SPECS)
    specs["qprobe"] = OptionalSlotSpec(
        name="qprobe", phases=("query",), timeout_s=1.0, enabled=lambda _o: True
    )

    class QProbe:
        name = "qprobe"

        def build(self, request: SlotRequest) -> ContextSlot:
            del request
            return ContextSlot(name="qprobe", entries=(), used_tokens_est=0)

    rt = build_runtime(repo.root, optional_slot_specs=specs, slot_providers={"qprobe": QProbe()})
    res = rt.memory_context(v=2, phase="query", slots=["qprobe"], query="x", now=NOW)
    assert [s["name"] for s in res["slots"]] == ["qprobe"]


def test_m3_v1_with_any_non_empty_phase_reports_v2_only(tmp_path: Path) -> None:
    repo = _vault(tmp_path)
    rt = build_runtime(repo.root)
    with pytest.raises(ValueError) as exc:
        rt.memory_context(v=1, phase="bogus")
    assert str(exc.value).startswith("invalid_argument:phase:v2_only")


# --- M1: non-finite recall score becomes None instead of degrading slot -------


def test_m1_non_finite_recall_score_becomes_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _vault(tmp_path)
    repo.add("Card", "Body text", memory_id="m-nan", privacy="shared")
    rt = build_runtime(repo.root)
    monkeypatch.setattr(
        rt,
        "recall_query",
        lambda *_a, **_kw: {"results": [{"id": "m-nan", "title": "Card", "score": math.nan}]},
    )
    res = rt.memory_context(v=2, phase="query", query="card", now=NOW)
    slot = res["slots"][0]
    assert "degraded" not in slot
    assert slot["entries"][0]["attrs"]["score"] is None


# --- M4: TaskSlotProvider normalizes invalid privacy directly -----------------


def test_m4_task_slot_provider_normalizes_invalid_privacy_directly(tmp_path: Path) -> None:
    view = tmp_path / "tasks.json"
    view.write_text(
        '{"schema":"memfw-task-view/1","generated_at":"2026-11-20T12:00:00+00:00","tasks":'
        '[{"id":"t-1","title":"T","status":"open","next_step":"S",'
        '"updated_at":"2026-11-20T11:00:00+00:00"}]}',
        encoding="utf-8",
    )
    req = SlotRequest(limit_tokens=2000, policy="compat_fts", now=NOW)
    hidden = TaskSlotProvider(
        view_file=view, privacy="", clearance=frozenset({"public", "shared"})
    ).build(req)
    assert hidden.entries == ()
    shown = TaskSlotProvider(
        view_file=view,
        privacy="",
        clearance=frozenset({"public", "shared", "local-private"}),
    ).build(req)
    assert len(shown.entries) == 1

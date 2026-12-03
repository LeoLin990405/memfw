"""TDD tests for rev6 D19-N1: closing default clearance, outer-layer reverify, and task privacy."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.context import TASK_SLOT
from memfw.context.writeback import WRITEBACK_GENERATORS, WritebackContext
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.runtime import build_runtime
from memfw.usage import SqliteUsageSink, projection_path

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    for var in (
        "MEMFW_MCP_CLEARANCE",
        "MEMFW_TENANT",
        "MEMFW_ALLOWED_SOURCES",
        "MEMFW_APP",
        "MEMFW_MCP_FLEET_COMPAT",
    ):
        monkeypatch.delenv(var, raising=False)


def _write_tasks(path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "schema": "memfw-task-view/1",
                "generated_at": NOW.isoformat(),
                "tasks": [
                    {
                        "id": "t-1",
                        "title": "Synthetic Task One",
                        "status": "in_progress",
                        "next_step": "Verify closing filter",
                        "updated_at": NOW.isoformat(),
                        "branch": "main",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


def _make_vault(
    tmp_path: Path,
    *,
    task_file: Path | None = None,
    task_privacy: str = "shared",
) -> Repository:
    repo = Repository(tmp_path / "vault", clock=lambda: NOW)
    repo.init()
    cfg = repo.read_config()
    ctx: dict[str, Any] = {"extended": True, "metering": True}
    if task_file is not None:
        ctx["task"] = {"view_file": str(task_file), "privacy": task_privacy}
    cfg["runtime"] = {
        "record_access": False,
        "usage": {"enabled": True},
        "context": ctx,
    }
    repo.configure(cfg)
    return repo


def test_n1_t6_repro_native_gateway_default_clearance_drops_local_private_on_closing(
    tmp_path: Path,
) -> None:
    """Exact T6 N1 repro: unset MEMFW_MCP_CLEARANCE on native Gateway defaults to public,shared."""

    repo = _make_vault(tmp_path)
    repo.add(
        "Private 1", "secret p1", memory_id="m-p1", privacy="local-private", layer=Layer.ANCHOR
    )
    repo.add(
        "Private 2", "secret p2", memory_id="m-p2", privacy="local-private", layer=Layer.ANCHOR
    )
    repo.add("Shared 1", "shared s1", memory_id="m-s1", privacy="shared", layer=Layer.ANCHOR)

    # Step 1: start + memory_used with public,shared,local-private clearance.
    gw_high = Gateway(repo.root, app="alpha", clearance="public,shared,local-private")
    gw_high.runtime.usage_clock = lambda: NOW
    start = gw_high.context(v=2, phase="start", slots=["core"], session_ref="synthetic-session-4")
    returned = [e["id"] for s in start["slots"] for e in s["entries"]]
    assert set(returned) == {"m-p1", "m-p2", "m-s1"}
    gw_high.memory_used(["m-p1", "m-p2", "m-s1"], "synthetic-session-4")

    # Step 2a: same app, same session_ref, native Gateway with default (unset) clearance.
    gw_default = Gateway(repo.root, app="alpha")
    gw_default.runtime.usage_clock = lambda: NOW + timedelta(minutes=1)
    closing = gw_default.context(v=2, phase="closing", session_ref="synthetic-session-4")
    wb = closing["writeback"]
    assert wb["generator"] == "free"
    assert wb["cited_basis"] == "metering"
    assert wb["cited_ids"] == ["m-s1"]
    assert len(wb["suggestions"]) == 3
    for s in wb["suggestions"]:
        assert s["evidence"] == ["mem:m-s1"]
    serialized = json.dumps(closing, ensure_ascii=False)
    assert "m-p1" not in serialized
    assert "m-p2" not in serialized

    # Step 2b: explicit clearance public,shared produces identical filtering.
    gw_explicit = Gateway(repo.root, app="alpha", clearance="public,shared")
    gw_explicit.runtime.usage_clock = lambda: NOW + timedelta(minutes=2)
    closing_exp = gw_explicit.context(v=2, phase="closing", session_ref="synthetic-session-4")
    assert closing_exp["writeback"]["cited_ids"] == ["m-s1"]
    for s in closing_exp["writeback"]["suggestions"]:
        assert s["evidence"] == ["mem:m-s1"]

    # Step 2c: explicit public,shared,local-private still sees all 3.
    gw_local = Gateway(repo.root, app="alpha", clearance="public,shared,local-private")
    gw_local.runtime.usage_clock = lambda: NOW + timedelta(minutes=3)
    closing_local = gw_local.context(v=2, phase="closing", session_ref="synthetic-session-4")
    assert set(closing_local["writeback"]["cited_ids"]) == {"m-p1", "m-p2", "m-s1"}


def test_n1_outer_layer_strips_invisible_evidence_from_custom_generator(tmp_path: Path) -> None:
    """Spec scenario: 生成器引用的不可见记忆被外层去掉 (spec.md:640-643)."""

    repo = _make_vault(tmp_path)
    repo.add("Shared One", "body 1", memory_id="m-0001", privacy="shared", layer=Layer.ANCHOR)
    repo.add(
        "Priv One", "secret", memory_id="m-priv-1", privacy="local-private", layer=Layer.ANCHOR
    )

    class ProbeEvidenceGenerator:
        def applicable(self, ctx: WritebackContext) -> bool:
            return ctx.session_ref == "probe-2"

        def generate(self, ctx: WritebackContext) -> Sequence[Mapping[str, Any]]:
            del ctx
            return [
                {
                    "kind": "fact",
                    "text": "Keep shared evidence only",
                    "evidence": ["mem:m-0001", "mem:m-priv-1"],
                    "tool": "memory_remember",
                },
                {
                    "kind": "decision",
                    "text": "Suggestion kept with empty evidence after stripping",
                    "evidence": ["mem:m-priv-1", "mem:m-missing"],
                    "tool": "memory_remember",
                },
            ]

    generators = {"probe": ProbeEvidenceGenerator(), **WRITEBACK_GENERATORS}
    for clearance in (None, frozenset({"public", "shared"})):
        rt = build_runtime(
            repo.root,
            clearance=clearance,
            writeback_generators=generators,
            record_access=False,
        )
        rt.usage_clock = lambda: NOW
        res = rt.memory_context(
            v=2, phase="closing", session_ref="probe-2", app="alpha", now=NOW
        )
        wb = res["writeback"]
        assert wb["generator"] == "probe"
        assert len(wb["suggestions"]) == 2
        assert wb["suggestions"][0]["evidence"] == ["mem:m-0001"]
        assert wb["suggestions"][1]["evidence"] == []
        assert "m-priv-1" not in wb["cited_ids"]
        serialized = json.dumps(res, ensure_ascii=False)
        assert "m-priv-1" not in serialized
        assert "m-missing" not in serialized


def test_n1_outer_layer_drops_whole_suggestion_mentioning_invisible_memory_in_text_or_hint(
    tmp_path: Path,
) -> None:
    """Spec scenario: 建议正文提到不可见记忆时整条丢掉 (spec.md:645-648)."""

    repo = _make_vault(tmp_path)
    repo.add("Shared One", "body 1", memory_id="m-0001", privacy="shared", layer=Layer.ANCHOR)
    repo.add(
        "Priv One", "secret", memory_id="m-priv-1", privacy="local-private", layer=Layer.ANCHOR
    )

    class ProbeMentionGenerator:
        def applicable(self, ctx: WritebackContext) -> bool:
            return ctx.session_ref == "probe-3"

        def generate(self, ctx: WritebackContext) -> Sequence[Mapping[str, Any]]:
            del ctx
            return [
                {
                    "kind": "fact",
                    "text": "结论依赖 m-priv-1 的细节",
                    "evidence": ["mem:m-0001"],
                    "tool": "memory_remember",
                },
                {
                    "kind": "experience",
                    "hint": "Review m-priv-1 before saving",
                    "evidence": ["mem:m-0001"],
                    "tool": "memory_remember",
                },
                {
                    "kind": "decision",
                    "hint": "Stage clean architectural decision",
                    "evidence": ["mem:m-0001", "kh:synthetic/ref-a.md#Steps"],
                    "tool": "memory_remember",
                },
            ]

    generators = {"probe": ProbeMentionGenerator(), **WRITEBACK_GENERATORS}
    rt = build_runtime(
        repo.root,
        clearance=None,
        writeback_generators=generators,
        record_access=False,
    )
    rt.usage_clock = lambda: NOW
    res = rt.memory_context(v=2, phase="closing", session_ref="probe-3", app="alpha", now=NOW)
    wb = res["writeback"]
    assert wb["generator"] == "probe"
    assert len(wb["suggestions"]) == 1
    assert wb["suggestions"][0]["kind"] == "decision"
    assert wb["suggestions"][0]["evidence"] == ["mem:m-0001", "kh:synthetic/ref-a.md#Steps"]
    assert "m-priv-1" not in json.dumps(res, ensure_ascii=False)

    # Metering must record the post-filtered suggestion count (1, not 3).
    store = projection_path(repo.root)
    with sqlite3.connect(store) as conn:
        row = conn.execute(
            "SELECT suggestion_count FROM context_assemblies WHERE slot = 'closing'"
        ).fetchone()
    assert row is not None and row[0] == 1


def test_n1_revoked_task_item_across_closing_suggestions_and_cli_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenario: 撤权后的 task 条目 (spec.md:440-445) + CLI summary."""

    task_file = tmp_path / "tasks.json"
    _write_tasks(task_file)
    repo = _make_vault(tmp_path, task_file=task_file, task_privacy="shared")
    repo.add("Shared One", "body 1", memory_id="m-0001", privacy="shared", layer=Layer.ANCHOR)

    recent = datetime.now(UTC) - timedelta(minutes=5)
    rt1 = build_runtime(repo.root, clearance=None, record_access=False)
    rt1.usage_clock = lambda: recent

    start = rt1.memory_context(
        v=2,
        phase="start",
        slots=["core", TASK_SLOT],
        session_ref="synthetic-session-6",
        app="alpha",
        now=recent,
    )
    returned = [e["id"] for s in start["slots"] for e in s["entries"]]
    assert returned == ["m-0001", "task:t-1"]
    rt1.memory_used(["m-0001", "task:t-1"], "synthetic-session-6", app="alpha")

    # Narrow task.privacy to local-private.
    cfg = repo.read_config()
    cfg["runtime"]["context"]["task"]["privacy"] = "local-private"
    repo.configure(cfg)

    class ProbeTaskGenerator:
        def applicable(self, ctx: WritebackContext) -> bool:
            return ctx.session_ref == "synthetic-session-6"

        def generate(self, ctx: WritebackContext) -> Sequence[Mapping[str, Any]]:
            del ctx
            return [
                {
                    "kind": "fact",
                    "hint": "Follow up on task:t-1 soon",
                    "evidence": ["mem:m-0001"],
                    "tool": "memory_remember",
                },
                {
                    "kind": "decision",
                    "hint": "Stage general decision",
                    "evidence": ["mem:m-0001"],
                    "tool": "memory_remember",
                },
            ]

    generators = {"probe": ProbeTaskGenerator(), **WRITEBACK_GENERATORS}
    rt2 = build_runtime(
        repo.root,
        clearance=None,
        writeback_generators=generators,
        record_access=False,
    )
    rt2.usage_clock = lambda: recent + timedelta(seconds=30)
    closing_revoked = rt2.memory_context(
        v=2,
        phase="closing",
        session_ref="synthetic-session-6",
        app="alpha",
        now=recent + timedelta(seconds=30),
    )
    wb = closing_revoked["writeback"]
    assert wb["cited_ids"] == ["m-0001"]
    assert len(wb["suggestions"]) == 1
    assert wb["suggestions"][0]["kind"] == "decision"
    assert "task:t-1" not in json.dumps(closing_revoked, ensure_ascii=False)

    # CLI eval context-usage with public,shared drops local-private task:t-1.
    runner = CliRunner()
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    cli_remote = runner.invoke(
        cli_app, ["eval", "context-usage", "--vault", str(repo.root), "--days", "7", "--json"]
    )
    assert cli_remote.exit_code == 0, cli_remote.output
    data_remote = json.loads(cli_remote.stdout)
    assert data_remote["returned_items"] == 1
    assert data_remote["reported_items"] == 1

    # CLI eval context-usage as local operator (unset clearance) still sees local-private task.
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    cli_local = runner.invoke(
        cli_app, ["eval", "context-usage", "--vault", str(repo.root), "--days", "7", "--json"]
    )
    assert cli_local.exit_code == 0, cli_local.output
    data_local = json.loads(cli_local.stdout)
    assert data_local["returned_items"] == 2
    assert data_local["reported_items"] == 2

    # Restore task.privacy back to shared -> closing includes task:t-1 in cited_ids (not evidence).
    cfg = repo.read_config()
    cfg["runtime"]["context"]["task"]["privacy"] = "shared"
    repo.configure(cfg)
    rt3 = build_runtime(repo.root, clearance=None, record_access=False)
    rt3.usage_clock = lambda: recent + timedelta(minutes=1)
    closing_restored = rt3.memory_context(
        v=2,
        phase="closing",
        session_ref="synthetic-session-6",
        app="alpha",
        now=recent + timedelta(minutes=1),
    )
    wb3 = closing_restored["writeback"]
    assert wb3["cited_ids"] == ["m-0001", "task:t-1"]
    for s in wb3["suggestions"]:
        assert s["evidence"] == ["mem:m-0001"]


def test_n1_external_non_mem_non_task_refs_preserved_in_closing_and_cli(tmp_path: Path) -> None:
    """External refs like kh:... are preserved untouched across closing and CLI summary."""

    repo = _make_vault(tmp_path)
    repo.add("Shared One", "body 1", memory_id="m-0001", privacy="shared", layer=Layer.ANCHOR)
    recent = datetime.now(UTC) - timedelta(minutes=5)
    store_path = projection_path(repo.root)
    sink = SqliteUsageSink(store_path)
    sink.record_context_assembly(
        at=recent,
        app="alpha",
        session_ref="sess-ext",
        phase="start",
        pack_version="e" * 64,
        call_id="c-ext-1",
        slots=[("core", 50, 0, "", 2000, ("m-0001", "kh:synthetic/ref-a.md#Steps"))],
    )
    sink.record_used_items(
        ("kh:synthetic/ref-a.md#Steps",), session_ref="sess-ext", app="alpha", at=recent
    )

    rt = build_runtime(repo.root, clearance=None, record_access=False)
    rt.usage_clock = lambda: recent + timedelta(seconds=10)
    closing = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-ext",
        app="alpha",
        now=recent + timedelta(seconds=10),
    )
    wb = closing["writeback"]
    assert wb["cited_ids"] == ["m-0001", "kh:synthetic/ref-a.md#Steps"]
    for s in wb["suggestions"]:
        assert s["evidence"] == ["kh:synthetic/ref-a.md#Steps"]

    runner = CliRunner()
    res = runner.invoke(
        cli_app, ["eval", "context-usage", "--vault", str(repo.root), "--days", "7", "--json"]
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["returned_items"] == 2
    assert data["reported_items"] == 1


def test_n1_reused_runtime_sees_live_task_privacy_revocation_and_restoration(
    tmp_path: Path,
) -> None:
    """Adversarial review fix #1: a single long-lived Runtime honors live vault.yaml edits."""

    task_file = tmp_path / "tasks.json"
    _write_tasks(task_file)
    repo = _make_vault(tmp_path, task_file=task_file, task_privacy="shared")
    repo.add("Shared One", "body 1", memory_id="m-0001", privacy="shared", layer=Layer.ANCHOR)

    class ProbeLiveTaskGenerator:
        def applicable(self, ctx: WritebackContext) -> bool:
            return ctx.session_ref == "sess-live-task"

        def generate(self, ctx: WritebackContext) -> Sequence[Mapping[str, Any]]:
            del ctx
            return [
                {
                    "kind": "fact",
                    "hint": "Check task:t-1 status",
                    "evidence": ["mem:m-0001"],
                    "tool": "memory_remember",
                },
                {
                    "kind": "decision",
                    "hint": "General decision",
                    "evidence": ["mem:m-0001"],
                    "tool": "memory_remember",
                },
            ]

    generators = {"probe": ProbeLiveTaskGenerator(), **WRITEBACK_GENERATORS}
    # Single reused Runtime across start -> revoke task.privacy -> closing -> restore -> closing!
    rt = build_runtime(
        repo.root, clearance=None, writeback_generators=generators, record_access=False
    )
    rt.usage_clock = lambda: NOW
    start = rt.memory_context(
        v=2,
        phase="start",
        slots=["core", TASK_SLOT],
        session_ref="sess-live-task",
        app="alpha",
        now=NOW,
    )
    assert [e["id"] for s in start["slots"] for e in s["entries"]] == ["m-0001", "task:t-1"]
    rt.memory_used(["m-0001", "task:t-1"], "sess-live-task", app="alpha")

    # Revoke task.privacy on disk without rebuilding Runtime.
    cfg = repo.read_config()
    cfg["runtime"]["context"]["task"]["privacy"] = "local-private"
    repo.configure(cfg)

    closing_revoked = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-live-task",
        app="alpha",
        now=NOW + timedelta(seconds=10),
    )
    assert closing_revoked["writeback"]["cited_ids"] == ["m-0001"]
    assert len(closing_revoked["writeback"]["suggestions"]) == 1
    assert "task:t-1" not in json.dumps(closing_revoked, ensure_ascii=False)

    # Restore task.privacy back to shared on disk without rebuilding Runtime.
    cfg = repo.read_config()
    cfg["runtime"]["context"]["task"]["privacy"] = "shared"
    repo.configure(cfg)

    closing_restored = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-live-task",
        app="alpha",
        now=NOW + timedelta(seconds=20),
    )
    assert closing_restored["writeback"]["cited_ids"] == ["m-0001", "task:t-1"]
    assert len(closing_restored["writeback"]["suggestions"]) == 2


def test_n1_outer_layer_rejects_case_variant_prefixes_non_str_fields_and_order_sensitivity(
    tmp_path: Path,
) -> None:
    """Adversarial review fixes #3 & #4: MEM:/Task: case variants, non-str text, 2-pass order."""

    repo = _make_vault(tmp_path)
    repo.add("Shared One", "body 1", memory_id="m-0001", privacy="shared", layer=Layer.ANCHOR)
    repo.add(
        "Priv One", "secret", memory_id="m-priv-1", privacy="local-private", layer=Layer.ANCHOR
    )

    class AdversarialProbeGenerator:
        def applicable(self, ctx: WritebackContext) -> bool:
            return ctx.session_ref == "probe-adv"

        def generate(self, ctx: WritebackContext) -> Sequence[Mapping[str, Any]]:
            del ctx
            return [
                # Suggestion 0 mentions deleted bare id BEFORE suggestion 1 puts it in evidence.
                {
                    "kind": "fact",
                    "text": "Refer to m-deleted-99 here",
                    "evidence": ["mem:m-0001"],
                    "tool": "memory_remember",
                },
                # Suggestion 1 carries mem:m-deleted-99 plus case-variant MEM: / Task: prefixes.
                {
                    "kind": "decision",
                    "hint": "Clean hint",
                    "evidence": ["mem:m-0001", "mem:m-deleted-99", "MEM:m-priv-1", "Task:t-1"],
                    "tool": "memory_remember",
                },
                # Suggestion 2 hides private id inside a malformed non-str text list.
                {
                    "kind": "experience",
                    "text": ["m-priv-1"],
                    "evidence": ["mem:m-0001"],
                    "tool": "memory_remember",
                },
            ]

    generators = {"probe": AdversarialProbeGenerator(), **WRITEBACK_GENERATORS}
    rt = build_runtime(
        repo.root, clearance=None, writeback_generators=generators, record_access=False
    )
    rt.usage_clock = lambda: NOW
    res = rt.memory_context(v=2, phase="closing", session_ref="probe-adv", app="alpha", now=NOW)
    wb = res["writeback"]
    # Suggestion 0 dropped (2-pass caught m-deleted-99), Suggestion 2 dropped (non-str text),
    # Suggestion 1 kept with ONLY ["mem:m-0001"] (MEM:/Task:/mem:m-deleted-99 all stripped).
    assert len(wb["suggestions"]) == 1
    assert wb["suggestions"][0]["kind"] == "decision"
    assert wb["suggestions"][0]["evidence"] == ["mem:m-0001"]
    serialized = json.dumps(res, ensure_ascii=False)
    for forbidden in ("m-priv-1", "m-deleted-99", "Task:t-1"):
        assert forbidden not in serialized

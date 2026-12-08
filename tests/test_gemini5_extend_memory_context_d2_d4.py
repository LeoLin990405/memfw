"""TDD unit tests for extend-memory-context D2 (ports), D3 (switches), D4 (validation)."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.ports import context as ports_ctx
from memfw.ports.context import ContextItem, SlotRequest, item_content_hash
from memfw.runtime import build_runtime
from memfw.runtime.usage import options_from_config

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)

# Recorded verbatim on v0.8.0 baseline commit 9f8ecc9397ae4bfaffed42f408a195ccf5f75eff.
GOLDEN_HANDOFF_HASH = "sha256:daff0b1fc12fae7a27b01cb0b0c967705cf995f4d2c38cb6b33ab2f5840a7884"
GOLDEN_HANDOFF_DICT: dict[str, Any] = {
    "kind": "session",
    "id": "conversation:alpha/sess-1",
    "label": "alpha 2026-11-20T12:00:00+00:00",
    "text": "Synthetic goal",
    "count": 3,
    "refs": ["alpha:sess-1@0"],
    "content_hash": GOLDEN_HANDOFF_HASH,
}
GOLDEN_TOPIC_HASH = "sha256:7bebd42e86d0a115042f920987c2dde0049832622e81076f1984c037a74edc89"
GOLDEN_TOPIC_DICT: dict[str, Any] = {
    "kind": "topic",
    "id": "concept:synthetic-port",
    "label": "Synthetic Port",
    "text": "",
    "count": 1,
    "refs": [],
    "content_hash": GOLDEN_TOPIC_HASH,
}


# --- D2: centralized constants, ContextItem.attrs, SlotRequest.query ----------


def test_d2_centralized_initial_constants() -> None:
    assert ports_ctx.TASK_SLOT_TIMEOUT_S == 3.0
    assert ports_ctx.RECALL_SLOT_TIMEOUT_S == 5.0
    assert ports_ctx.DEFAULT_TASK_MAX_ITEMS == 5
    assert ports_ctx.MAX_QUERY_CHARS == 512
    assert ports_ctx.MIN_SLOT_BUDGET_TOKENS == 1
    assert ports_ctx.MAX_SLOT_BUDGET_TOKENS == 100_000
    assert ports_ctx.MAX_CLOSING_CITED_IDS == 100
    assert ports_ctx.MAX_METERING_SLOT_IDS == 200


def test_d2_context_item_empty_attrs_matches_080_golden() -> None:
    handoff = ContextItem.build(
        "session",
        "conversation:alpha/sess-1",
        label="alpha 2026-11-20T12:00:00+00:00",
        text="Synthetic goal",
        count=3,
        refs=("alpha:sess-1@0",),
    )
    assert handoff.content_hash == GOLDEN_HANDOFF_HASH
    assert handoff.as_dict() == GOLDEN_HANDOFF_DICT
    assert "attrs" not in handoff.as_dict()
    assert dict(handoff.attrs) == {}
    assert isinstance(hash(handoff), int)

    topic = ContextItem.build(
        "topic",
        "concept:synthetic-port",
        label="Synthetic Port",
        count=1,
        attrs={},
    )
    assert topic.content_hash == GOLDEN_TOPIC_HASH
    assert topic.as_dict() == GOLDEN_TOPIC_DICT
    assert "attrs" not in topic.as_dict()

    # Positional 7-argument constructor remains backward-compatible.
    positional = ContextItem(
        "topic",
        "concept:synthetic-port",
        "Synthetic Port",
        "",
        1,
        (),
        GOLDEN_TOPIC_HASH,
    )
    assert positional == topic


def test_d2_context_item_non_empty_attrs_serialized_and_hashed() -> None:
    a = ContextItem.build(
        "card",
        "m-001",
        label="Synthetic Card",
        text="Prefix body",
        refs=("mem:m-001",),
        attrs={
            "source": "manual",
            "at": "2026-11-20T12:00:00+00:00",
            "epistemic": "fact",
            "stale": False,
            "disputed": None,
            "score": 0.91,
        },
    )
    b = ContextItem.build(
        "card",
        "m-001",
        label="Synthetic Card",
        text="Prefix body",
        refs=("mem:m-001",),
        attrs={
            "source": "manual",
            "at": "2026-11-20T12:00:00+00:00",
            "epistemic": "fact",
            "stale": True,
            "disputed": None,
            "score": 0.91,
        },
    )
    assert a.content_hash != b.content_hash
    assert a.as_dict()["attrs"]["stale"] is False
    assert b.as_dict()["attrs"]["stale"] is True
    assert isinstance(hash(a), int)
    with pytest.raises(TypeError):
        a.attrs["stale"] = True  # type: ignore[index]


@pytest.mark.parametrize(
    "bad_attrs",
    [
        "not-a-mapping",
        {1: "bad-key"},
        {"nested": ["list"]},
        {"nested": {"k": "v"}},
        {"nan": math.nan},
        {"inf": math.inf},
    ],
)
def test_d2_context_item_rejects_invalid_attrs(bad_attrs: Any) -> None:
    with pytest.raises(ValueError):
        ContextItem.build("card", "m-001", label="L", text="T", attrs=bad_attrs)


def test_d2_item_content_hash_key_order_independent() -> None:
    h1 = item_content_hash("task", "task:t-1", "L", "T", None, (), {"b": 2, "a": 1})
    h2 = item_content_hash("task", "task:t-1", "L", "T", None, (), {"a": 1, "b": 2})
    assert h1 == h2


def test_d2_slot_request_optional_query() -> None:
    r1 = SlotRequest(2000, "compat_fts", NOW)
    assert r1.query is None
    r2 = SlotRequest(2000, "compat_fts", NOW, query="synthetic-orchid")
    assert r2.query == "synthetic-orchid"
    with pytest.raises(ValueError):
        SlotRequest(2000, "compat_fts", NOW, query=123)  # type: ignore[arg-type]


# --- D3: switches & RuntimeOptions --------------------------------------------


@pytest.mark.parametrize("bad_bool", ["true", 1, None, [], {}])
def test_d3_non_bool_switches_fail_closed(bad_bool: Any) -> None:
    opts = options_from_config(
        {
            "runtime": {
                "usage": {"enabled": True},
                "context": {
                    "extended": bad_bool,
                    "recall": bad_bool,
                    "metering": bad_bool,
                },
            }
        }
    )
    assert opts.context_extended is False
    assert opts.context_recall is False
    assert opts.context_metering is False


def test_d3_recall_requires_extended_and_metering_requires_usage() -> None:
    o1 = options_from_config({"runtime": {"context": {"recall": True, "metering": True}}})
    assert o1.context_extended is False
    assert o1.context_recall is False
    assert o1.context_metering is False

    o2 = options_from_config(
        {
            "runtime": {
                "usage": {"enabled": True},
                "context": {"extended": True, "recall": True, "metering": True},
            }
        }
    )
    assert o2.context_extended is True
    assert o2.context_recall is True
    assert o2.context_metering is True


@pytest.mark.parametrize(
    "bad_task",
    [
        True,
        {},
        {"view_file": ""},
        {"view_file": "   "},
        {"view_file": 5},
    ],
)
def test_d3_invalid_task_config_disables_task_slot(bad_task: Any) -> None:
    opts = options_from_config({"runtime": {"context": {"task": bad_task}}})
    assert opts.context_task is None


def test_d3_nul_view_file_keeps_task_slot_configured_for_runtime_degradation() -> None:
    # NUL path is a non-empty string; task slot stays configured so runtime
    # path resolution degrades it to ``unavailable`` instead of ``unknown slot``.
    opts = options_from_config({"runtime": {"context": {"task": {"view_file": "a\x00b"}}}})
    assert opts.context_task is not None
    assert opts.context_task.view_file == "a\x00b"


@pytest.mark.parametrize("bad_privacy", ["", "  ", None, 5, "weird", True])
def test_d3_task_privacy_invalid_falls_back_to_local_private(bad_privacy: Any) -> None:
    opts = options_from_config(
        {"runtime": {"context": {"task": {"view_file": "/tmp/t.json", "privacy": bad_privacy}}}}
    )
    assert opts.context_task is not None
    assert opts.context_task.privacy == "local-private"


@pytest.mark.parametrize("bad_max", [0, -2, True, "5", 2.5, None])
def test_d3_task_max_items_invalid_falls_back_to_5(bad_max: Any) -> None:
    opts = options_from_config(
        {"runtime": {"context": {"task": {"view_file": "/tmp/t.json", "max_items": bad_max}}}}
    )
    assert opts.context_task is not None
    assert opts.context_task.max_items == 5


def test_d3_missing_vault_closes_all_switches(tmp_path: Path) -> None:
    rt = build_runtime(tmp_path / "missing-vault")
    opts = rt.options()
    assert opts.context_extended is False
    assert opts.context_task is None
    assert opts.context_recall is False
    assert opts.context_metering is False


# --- D4: strict validation before vault read ----------------------------------


def _extended_vault(tmp_path: Path, *, recall: bool = True, task: bool = False) -> Path:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    cfg = repo.read_config()
    ctx: dict[str, Any] = {"extended": True, "recall": recall}
    if task:
        ctx["task"] = {"view_file": str(tmp_path / "tasks.json"), "privacy": "shared"}
    cfg["runtime"] = {"context": ctx}
    repo.configure(cfg)
    return vault


@pytest.mark.parametrize(
    ("bad_budgets", "expected_prefix", "forbidden_echo"),
    [
        ([], "invalid_argument:slot_budgets:not_object", None),
        ("core=200", "invalid_argument:slot_budgets:not_object", "core=200"),
        (123, "invalid_argument:slot_budgets:not_object", "123"),
        (True, "invalid_argument:slot_budgets:not_object", None),
        ({}, "invalid_argument:slot_budgets:empty", None),
        ({"nope": 10}, "invalid_argument:slot_budgets:unknown_slot", "nope"),
        ({"core": None}, "invalid_argument:slot_budgets.core:null", None),
        ({"core": True}, "invalid_argument:slot_budgets.core:bool", None),
        ({"core": False}, "invalid_argument:slot_budgets.core:bool", None),
        ({"core": 200.0}, "invalid_argument:slot_budgets.core:not_integer", "200.0"),
        ({"core": "200"}, "invalid_argument:slot_budgets.core:not_integer", "200"),
        ({"core": 0}, "invalid_argument:slot_budgets.core:not_positive", None),
        ({"core": -5}, "invalid_argument:slot_budgets.core:not_positive", "-5"),
        ({"core": 100001}, "invalid_argument:slot_budgets.core:too_large", "100001"),
        ({"core": 2**63}, "invalid_argument:slot_budgets.core:too_large", str(2**63)),
        ({"topics": 0, "core": -5}, "invalid_argument:slot_budgets.core:not_positive", "-5"),
    ],
)
def test_d4_slot_budgets_errors_before_vault_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_budgets: Any,
    expected_prefix: str,
    forbidden_echo: str | None,
) -> None:
    vault = _extended_vault(tmp_path)
    rt = build_runtime(vault)
    reads = 0

    def spy_open() -> Repository:
        nonlocal reads
        reads += 1
        return Repository(vault)

    monkeypatch.setattr(rt, "open_repository", spy_open)
    with pytest.raises(ValueError) as exc:
        rt.memory_context(v=2, slots=["core"], slot_budgets=bad_budgets)
    msg = str(exc.value)
    assert msg.startswith(expected_prefix), msg
    if forbidden_echo is not None:
        assert forbidden_echo not in msg
    assert reads == 0


def test_d4_slot_budgets_v1_rejected_and_bounds_accepted(tmp_path: Path) -> None:
    vault = _extended_vault(tmp_path)
    rt = build_runtime(vault)
    with pytest.raises(ValueError) as exc:
        rt.memory_context(v=1, slot_budgets={"core": 10})
    assert str(exc.value).startswith("invalid_argument:slot_budgets:v2_only")

    r1 = rt.memory_context(v=2, slots=["core"], slot_budgets={"core": 1})
    assert r1["slot_budgets"] == {"core": 1}
    r2 = rt.memory_context(v=2, slots=["core"], slot_budgets={"core": 100000})
    assert r2["slot_budgets"] == {"core": 100000}


@pytest.mark.parametrize(
    ("kwargs", "expected_prefix"),
    [
        ({"v": 2, "phase": 1}, "invalid_argument:phase:not_string"),
        ({"v": 2, "phase": True}, "invalid_argument:phase:not_string"),
        ({"v": 2, "phase": ["start"]}, "invalid_argument:phase:not_string"),
        ({"v": 2, "phase": "  "}, "invalid_argument:phase:unknown"),
        ({"v": 2, "phase": "START"}, "invalid_argument:phase:unknown"),
        ({"v": 2, "phase": "open"}, "invalid_argument:phase:unknown"),
        ({"v": 1, "phase": "start"}, "invalid_argument:phase:v2_only"),
        (
            {"v": 2, "phase": "start", "slots": ["recall"], "query": "x"},
            "invalid_argument:slots:phase_mismatch",
        ),
        (
            {"v": 2, "phase": "query", "slots": ["core"], "query": "x"},
            "invalid_argument:slots:phase_mismatch",
        ),
        ({"v": 2, "phase": "closing", "slots": ["core"]}, "invalid_argument:slots:phase_mismatch"),
        ({"v": 2, "phase": "query"}, "invalid_argument:query:required"),
        ({"v": 2, "phase": "query", "query": None}, "invalid_argument:query:required"),
        ({"v": 2, "phase": "query", "query": ""}, "invalid_argument:query:required"),
        ({"v": 2, "phase": "query", "query": "   "}, "invalid_argument:query:required"),
        ({"v": 2, "phase": "query", "query": 5}, "invalid_argument:query:not_string"),
        ({"v": 2, "phase": "query", "query": "a" * 513}, "invalid_argument:query:too_long"),
        ({"v": 2, "phase": "start", "query": "x"}, "invalid_argument:query:not_allowed"),
        ({"v": 2, "phase": "closing", "query": "x"}, "invalid_argument:query:not_allowed"),
        ({"v": 2, "slots": ["core"], "query": "x"}, "invalid_argument:query:not_allowed"),
        (
            {"v": 2, "phase": "closing", "slot_budgets": {"core": 100}},
            "invalid_argument:slot_budgets:not_allowed",
        ),
        (
            {"v": 2, "phase": "closing", "if_version": "0" * 64},
            "invalid_argument:if_version:not_allowed",
        ),
        ({"v": 2, "slots": ["core"], "session_ref": ""}, "invalid_argument:session_ref:invalid"),
        ({"v": 2, "slots": ["core"], "session_ref": "  "}, "invalid_argument:session_ref:invalid"),
        (
            {"v": 2, "slots": ["core"], "session_ref": "bad ref"},
            "invalid_argument:session_ref:invalid",
        ),
        ({"v": 2, "slots": ["core"], "session_ref": 5}, "invalid_argument:session_ref:invalid"),
    ],
)
def test_d4_phase_query_session_ref_errors_before_vault_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kwargs: dict[str, Any],
    expected_prefix: str,
) -> None:
    vault = _extended_vault(tmp_path, recall=True)
    rt = build_runtime(vault)
    reads = 0

    def spy_open() -> Repository:
        nonlocal reads
        reads += 1
        return Repository(vault)

    monkeypatch.setattr(rt, "open_repository", spy_open)
    with pytest.raises(ValueError) as exc:
        rt.memory_context(**kwargs)
    assert str(exc.value).startswith(expected_prefix), str(exc.value)
    assert reads == 0


def test_d4_query_phase_when_recall_disabled(tmp_path: Path) -> None:
    vault = _extended_vault(tmp_path, recall=False)
    rt = build_runtime(vault)
    with pytest.raises(ValueError) as exc:
        rt.memory_context(v=2, phase="query", query="x")
    assert str(exc.value).startswith("invalid_argument:phase:recall_disabled")

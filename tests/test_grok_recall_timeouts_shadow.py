"""runtime.recall timeouts, fan-out cap, adapter_mode and zero-body shadow log."""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.ports import RecallBudget
from memfw.recall import Coordinator, ProviderConfig
from memfw.runtime import (
    TWO_STAGE_PROVIDER_TIMEOUT,
    TWO_STAGE_TOTAL_TIMEOUT,
    build_runtime,
)
from memfw.runtime.recall_adapters import RecallAdapterError
from memfw.runtime.recall_shadow import append_recall_shadow, run_bounded_fanout
from memfw.runtime.recall_wiring import RecallWiring, parse_wiring

QUERY = "synthetic-query-token"
BODY = "synthetic-body-token"
TITLE = "synthetic-title-token"


def _positive_rejects(value: object) -> None:
    with pytest.raises(RecallAdapterError):
        parse_wiring(
            {"runtime": {"recall": {"provider_timeout_seconds": value}}},
            root=Path("vault-root"),
        )


def test_unset_recall_keeps_baseline_defaults(tmp_path: Path) -> None:
    wiring = parse_wiring({}, root=tmp_path)
    assert wiring == RecallWiring()
    assert wiring.provider_timeout_seconds == TWO_STAGE_PROVIDER_TIMEOUT == 3.0
    assert wiring.total_timeout_seconds == TWO_STAGE_TOTAL_TIMEOUT == 4.0
    assert wiring.source_timeouts == ()
    assert wiring.max_inflight == 1
    assert wiring.adapter_mode == "off"
    assert wiring.shadow_log is None
    assert wiring.provider_timeout_set is False
    assert wiring.total_timeout_set is False
    assert wiring.max_inflight_set is False
    empty = parse_wiring({"runtime": {"recall": {}}}, root=tmp_path)
    assert empty == RecallWiring()


def test_configured_limits_parse(tmp_path: Path) -> None:
    log = tmp_path / "outside" / "recall.jsonl"
    wiring = parse_wiring(
        {
            "runtime": {
                "recall": {
                    "provider_timeout_seconds": 1,
                    "total_timeout_seconds": 2.5,
                    "source_timeouts": {"memory": 0.4, "notes": 0.8, "conversations": 1.2},
                    "max_inflight": 2,
                    "adapter_mode": "shadow",
                    "shadow_log": str(log),
                }
            }
        },
        root=tmp_path / "vault",
    )
    assert wiring.provider_timeout_seconds == 1.0
    assert wiring.total_timeout_seconds == 2.5
    assert dict(wiring.source_timeouts) == {"memory": 0.4, "notes": 0.8, "conversations": 1.2}
    assert wiring.max_inflight == 2 and wiring.max_inflight_set is True
    assert wiring.adapter_mode == "shadow"
    assert wiring.shadow_log == log
    assert wiring.timeout_for("fts", 3.0) == 0.4
    assert wiring.timeout_for("hybrid", 3.0) == 0.4
    assert wiring.timeout_for("notes", 3.0) == 0.8
    assert wiring.timeout_for("other", 3.0) == 3.0


@pytest.mark.parametrize("value", [True, False, "1", 0, -1, math.nan, math.inf, -math.inf, None])
def test_timeout_rejects_bool_nan_and_non_positive(value: object) -> None:
    _positive_rejects(value)
    with pytest.raises(RecallAdapterError):
        parse_wiring(
            {"runtime": {"recall": {"total_timeout_seconds": value}}},
            root=Path("vault-root"),
        )


@pytest.mark.parametrize(
    "raw",
    [
        True,
        1.5,
        0,
        -3,
        "2",
        {"memory": True},
        {"memory": math.nan},
        {"memory": 0},
        {"memory": "0.2"},
        [],
        {1: 1.0},
        {"": 1.0},
    ],
)
def test_inflight_and_source_timeouts_fail_closed(raw: object) -> None:
    mapping = isinstance(raw, dict) or isinstance(raw, list)
    key = "source_timeouts" if mapping else "max_inflight"
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        key = "source_timeouts"
    with pytest.raises(RecallAdapterError):
        parse_wiring({"runtime": {"recall": {key: raw}}}, root=Path("vault-root"))


@pytest.mark.parametrize("mode", ["", "OFF", "Shadow", "yes", True, 1, None])
def test_adapter_mode_is_a_strict_enum(mode: object) -> None:
    with pytest.raises(RecallAdapterError):
        parse_wiring({"runtime": {"recall": {"adapter_mode": mode}}}, root=Path("vault-root"))


def test_shadow_log_inside_vault_is_rejected(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    inside = vault / "nested" / "recall.jsonl"
    with pytest.raises(RecallAdapterError):
        parse_wiring(
            {"runtime": {"recall": {"shadow_log": str(inside)}}},
            root=vault,
        )


def test_shadow_log_permissions_nofollow_and_zero_body(tmp_path: Path) -> None:
    tmp_path = tmp_path.resolve()
    vault = tmp_path / "vault"
    vault.mkdir()
    parent = tmp_path / "outside"
    path = parent / "recall.jsonl"
    digest = hashlib.sha256(QUERY.encode("utf-8")).hexdigest()
    append_recall_shadow(
        path,
        vault=vault,
        query_sha256=digest,
        mode="shadow",
        adapter="demo",
        source="memory",
        ids=("m-hold",),
        elapsed_ms=12,
        degraded=False,
        reason="",
        ts="2026-01-02T03:04:05Z",
    )
    info = path.stat()
    assert stat.S_IMODE(info.st_mode) == 0o600
    parent_mode = stat.S_IMODE(parent.stat().st_mode)
    assert parent_mode in (0o700, 0o750)
    text = path.read_text(encoding="utf-8")
    assert QUERY not in text
    assert BODY not in text
    assert TITLE not in text
    assert str(vault) not in text
    row = json.loads(text)
    assert row["query_sha256"] == digest
    assert row["ids"] == ["m-hold"]
    assert row["count"] == 1
    assert set(row) <= {
        "ts",
        "query_sha256",
        "mode",
        "adapter",
        "source",
        "ids",
        "count",
        "elapsed_ms",
        "degraded",
        "reason",
    }
    linked = tmp_path / "linked.jsonl"
    linked.symlink_to(path)
    with pytest.raises(RecallAdapterError):
        append_recall_shadow(
            linked,
            vault=vault,
            query_sha256=digest,
            mode="on",
            adapter="",
            source="notes",
            ids=(),
            elapsed_ms=1,
            degraded=True,
            reason="timeout",
        )
    with pytest.raises(RecallAdapterError):
        append_recall_shadow(
            vault / "inside.jsonl",
            vault=vault,
            query_sha256=digest,
            mode="on",
            adapter="",
            source="memory",
            ids=(),
            elapsed_ms=1,
            degraded=False,
            reason="",
        )


def test_bounded_fanout_timeout_does_not_drop_the_healthy_source() -> None:
    def slow() -> str:
        time.sleep(0.4)
        return "slow-secret"

    def fast() -> str:
        return "ok"

    started = time.monotonic()
    out = run_bounded_fanout(
        {"notes": slow, "memory": fast},
        max_inflight=2,
        timeouts={"notes": 0.05},
        default_timeout=1.0,
    )
    assert time.monotonic() - started < 0.35
    assert out["memory"].value == "ok" and out["memory"].degraded is False
    assert out["notes"].degraded is True and out["notes"].reason == "timeout"
    assert out["notes"].value is None


def test_max_inflight_bounds_overlap() -> None:
    state = {"current": 0, "max": 0}
    lock = threading.Lock()

    def work() -> str:
        with lock:
            state["current"] += 1
            state["max"] = max(state["max"], state["current"])
        time.sleep(0.08)
        with lock:
            state["current"] -= 1
        return "ok"

    jobs = {f"source-{index}": work for index in range(4)}
    out = run_bounded_fanout(jobs, max_inflight=1, timeouts={}, default_timeout=2.0)
    assert state["max"] == 1
    assert all(item.degraded is False and item.value == "ok" for item in out.values())


def _vault(tmp_path: Path, recall: dict[str, Any] | None) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add(TITLE, f"{BODY} {QUERY}", memory_id="m-hold")
    MemoryIndex(repository.index_path).rebuild(repository)
    if recall is not None:
        path = repository.root / "vault.yaml"
        path.write_text(
            path.read_text(encoding="utf-8") + "runtime:\n  recall: " + json.dumps(recall) + "\n",
            encoding="utf-8",
        )
    return repository


def test_unconfigured_runtime_keeps_coordinator_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    original = Coordinator.__init__

    def wrap(self: Coordinator, providers: Any, **kwargs: Any) -> None:
        seen["configs"] = kwargs.get("configs")
        seen["total_timeout"] = kwargs.get("total_timeout")
        seen["fanout_limit"] = kwargs.get("fanout_limit")
        original(self, providers, **kwargs)

    monkeypatch.setattr(Coordinator, "__init__", wrap)
    repository = _vault(tmp_path, None)
    runtime = build_runtime(repository.root)
    runtime.recall(
        repository,
        QUERY,
        limit=5,
        policy_name="compat_fts",
        source="",
        include_history=False,
        as_of=None,
        scope="",
    )
    assert seen["total_timeout"] == 4.0
    assert seen["fanout_limit"] is None
    fts = seen["configs"]["fts"]
    assert isinstance(fts, ProviderConfig)
    assert fts.budget == RecallBudget(timeout_seconds=3.0)
    assert fts.max_inflight == 1


def test_vault_recall_config_reaches_the_coordinator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path.resolve() / "outside" / "recall.jsonl"
    seen: dict[str, Any] = {}
    original = Coordinator.__init__

    def wrap(self: Coordinator, providers: Any, **kwargs: Any) -> None:
        seen["configs"] = kwargs.get("configs")
        seen["total_timeout"] = kwargs.get("total_timeout")
        seen["fanout_limit"] = kwargs.get("fanout_limit")
        original(self, providers, **kwargs)

    monkeypatch.setattr(Coordinator, "__init__", wrap)
    repository = _vault(
        tmp_path,
        {
            "provider_timeout_seconds": 1.5,
            "total_timeout_seconds": 2.5,
            "source_timeouts": {"memory": 0.7, "notes": 0.3},
            "max_inflight": 2,
            "adapter_mode": "on",
            "shadow_log": str(log),
        },
    )
    runtime = build_runtime(repository.root)
    outcome = runtime.recall(
        repository,
        QUERY,
        limit=5,
        policy_name="compat_fts",
        source="",
        include_history=False,
        as_of=None,
        scope="",
    )
    assert seen["total_timeout"] == 2.5
    assert seen["fanout_limit"] == 2
    fts = seen["configs"]["fts"]
    assert fts.budget.timeout_seconds == 0.7
    assert fts.max_inflight == 2
    assert log.is_file()
    text = log.read_text(encoding="utf-8")
    assert QUERY not in text and BODY not in text and TITLE not in text
    assert str(repository.root) not in text
    row = json.loads(text)
    assert row["query_sha256"] == hashlib.sha256(QUERY.encode("utf-8")).hexdigest()
    assert row["mode"] == "on"
    assert row["source"] == ""
    assert "m-hold" in row["ids"]
    assert outcome.result.ids == ["m-hold"] or "m-hold" in outcome.result.ids
    assert stat.S_IMODE(os.stat(log).st_mode) == 0o600

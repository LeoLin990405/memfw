"""Requirement: 标签失败不丢行 (MODIFIED).

The label worker and the caller share one deadline; after a timeout the caller
waits at most 0.1 s for the worker, so an immediate retry is not busy because
of the previous label worker; a read that fails because of a pending write
transaction is a `source_error:memory_labels` decided by the failure itself.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from _g5f_support import (
    HEAVY_QUESTION_COUNT,
    RETRIES,
    TOKEN,
    beta_question,
    configure,
    contradiction_library,
    degraded,
    describe,
    heavy_questions,
    is_busy,
    load1,
    memory_rows,
    payload,
    reasons,
    row_labels,
    tool_text,
)

#: The label deadline the scenarios configure.
LABEL_DEADLINE = 0.3

#: The caller's bounded grace wait and the spec's process/serialisation margin.
GRACE = 0.1
MARGIN = 0.2

LABEL_TIMEOUT = "source_timeout:memory_labels"


def _label_timeout_vault(make_vault: Any) -> Path:
    """Enough open questions about the queried concept to run the label scan past 0.3 s.

    See ``heavy_questions``: Fleet row admission withholds them, so the memory
    metadata scan passes them cheaply and only the label step runs long.
    """
    documents = contradiction_library()
    documents.update(heavy_questions(HEAVY_QUESTION_COUNT))
    vault = make_vault(documents)
    configure(
        vault,
        labels=True,
        recall={"max_inflight": 1, "source_timeouts": {"memory_labels": LABEL_DEADLINE}},
    )
    return vault


def _assert_rows_unlabelled(value: dict[str, Any]) -> None:
    rows = memory_rows(value)
    assert {"m-row1", "m-row2", "m-row3"} <= set(rows), sorted(rows)
    for mid, row in rows.items():
        assert row_labels(row) == [], (mid, row.get("recall_labels"))


@pytest.mark.load_sensitive
def test_s2_1_immediate_retry_after_a_label_timeout_is_not_busy(make_vault: Any, mcp: Any) -> None:
    """Requirement: 标签失败不丢行
    Scenario: 标签超时后立即重试不 busy

    The spec's red/green contrast (v0.8.2 busy >= 1) is not reproducible in a
    stable way at load1 15-30 on the reference host (README, gap G-2): this
    case checks the delivered behaviour and is expected to pass on v0.8.2 most
    of the time.
    """
    vault = _label_timeout_vault(make_vault)
    with mcp(vault) as session:
        session.call("recall", {"query": "zzzwarmupnohit", "limit": 20})
        answers = session.immediate_series("recall", {"query": TOKEN, "limit": 20}, RETRIES)

    context = describe(answers)
    values = [payload(answer.raw) for answer in answers]
    assert sum(1 for value in values if is_busy(value)) == 0, context
    for value in values:
        # Every call ran its label step into the deadline (the GIVEN holds).
        assert degraded(value).get("memory_labels") == LABEL_TIMEOUT, context
        assert LABEL_TIMEOUT in reasons(value), context
        _assert_rows_unlabelled(value)


@pytest.mark.load_sensitive
def test_s2_2_a_timed_out_call_returns_within_deadline_grace_and_margin(
    make_vault: Any, mcp: Any
) -> None:
    """Requirement: 标签失败不丢行
    Scenario: 超时请求的返回时刻有界
    """
    vault = _label_timeout_vault(make_vault)
    with mcp(vault) as session:
        session.call("recall", {"query": "zzzwarmupnohit", "limit": 20})
        answer = session.timed_call("recall", {"query": TOKEN, "limit": 20})

    value = payload(answer.raw)
    assert degraded(value).get("memory_labels") == LABEL_TIMEOUT, degraded(value)
    _assert_rows_unlabelled(value)
    bound = LABEL_DEADLINE + GRACE + MARGIN
    assert answer.seconds <= bound, {"seconds": answer.seconds, "bound": bound, "load1": load1()}


def test_s2_3_pending_write_that_ends_right_after_the_failed_read_is_an_error(
    make_vault: Any, mcp: Any, tmp_path: Path
) -> None:
    """Requirement: 标签失败不丢行
    Scenario: 写事务在读失败后立即结束也报错
    """
    vault = make_vault(contradiction_library())
    configure(vault, labels=True)
    log = tmp_path / "repository-get.log"
    env = {
        "G5F_PATCH_TARGET": "q-alpha",
        "G5F_PATCH_VAULT": str(vault),
        "G5F_PATCH_LOG": str(log),
    }
    with mcp(vault, patched=True, env=env) as session:
        raw = session.call("recall", {"query": TOKEN, "limit": 20})

    # The replacement did what the scenario describes: it fired once for
    # q-alpha, the original failed under the pending transaction, and the
    # manifest is gone again.
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert entries == [{"fired": True, "raised": True}], entries
    assert not (vault / ".pending.json").exists()

    value = payload(raw)
    assert degraded(value) == {"memory_labels": "source_error:memory_labels"}, degraded(value)
    assert (value.get("retrieval_health") or {}).get("mode") == "degraded", value.get(
        "retrieval_health"
    )
    _assert_rows_unlabelled(value)
    assert memory_rows(value)["m-row1"].get("recall_labels") == [], memory_rows(value)["m-row1"]
    text = tool_text(raw)
    for forbidden in ("pending", "Traceback", str(vault)):
        assert forbidden not in text, forbidden


def test_s2_4_unreadable_question_without_pending_write_is_skipped_silently(
    make_vault: Any, mcp: Any
) -> None:
    """Requirement: 标签失败不丢行
    Scenario: 读不了但没有写事务时静默跳过
    """
    documents = contradiction_library()
    documents["q-beta"] = beta_question()
    vault = make_vault(documents)
    configure(vault, labels=True)
    locked = vault / "memories" / "q-alpha.md"
    locked.chmod(0)
    try:
        try:
            locked.read_bytes()
        except PermissionError:
            pass
        else:  # pragma: no cover - only when running with root privileges
            pytest.skip("file permissions are not enforced for this user")
        assert not (vault / ".pending.json").exists()
        with mcp(vault) as session:
            raw = session.call("recall", {"query": TOKEN, "limit": 20})
    finally:
        locked.chmod(stat.S_IRUSR | stat.S_IWUSR)

    value = payload(raw)
    assert "memory_labels" not in degraded(value), degraded(value)
    rows = memory_rows(value)
    for mid in ("m-row1", "m-row2", "m-row3"):
        assert "open_question:q-beta" in row_labels(rows[mid]), (mid, rows[mid])
    text = tool_text(raw)
    for forbidden in (str(vault), "q-alpha.md", os.sep + "memories" + os.sep, "Permission"):
        assert forbidden not in text, forbidden

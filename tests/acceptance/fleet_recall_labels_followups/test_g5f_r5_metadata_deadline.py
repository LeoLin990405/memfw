"""Requirement: metadata worker 受截止约束（默认开的修复例外）(ADDED).

The Fleet memory metadata worker (`possibly_stale` / `newer_ref`) uses the
caller's deadline and stops at it; after a timeout the caller waits at most
0.1 s for it, so an immediate retry on a large vault is not busy.  Neither
switch is written in these scenarios (both defaults).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from _g5f_support import (
    LARGE_RECALL,
    MEMORY_DEADLINE,
    RETRIES,
    TOKEN,
    configure,
    degraded,
    describe,
    digest,
    is_busy,
    load1,
    memory_rows,
    normalize_elapsed,
    payload,
    small_library,
    tool_text,
)

GRACE = 0.1
MARGIN = 0.2

METADATA_TIMEOUT = "source_timeout:memory_metadata"


@pytest.mark.load_sensitive
def test_s5_1_immediate_retry_on_a_large_vault_is_not_busy(large_vault: Any, mcp: Any) -> None:
    """Requirement: metadata worker 受截止约束（默认开的修复例外）
    Scenario: 大 vault 上立即重试不 busy
    """
    configure(large_vault, recall=LARGE_RECALL)
    with mcp(large_vault) as session:
        session.call("recall", {"query": "zzzwarmupnohit", "limit": 20})
        answers = session.immediate_series("recall", {"query": TOKEN, "limit": 20}, RETRIES)

    context = describe(answers)
    values = [payload(answer.raw) for answer in answers]
    assert sum(1 for value in values if is_busy(value)) == 0, context
    for value in values:
        assert memory_rows(value), context
        # Without this the scenario would not exercise the deadline at all.
        assert degraded(value).get("memory_metadata") == METADATA_TIMEOUT, context


@pytest.mark.load_sensitive
def test_s5_2_the_timed_out_response_is_the_v082_response(
    large_vault: Any, mcp: Any, golden: Any
) -> None:
    """Requirement: metadata worker 受截止约束（默认开的修复例外）
    Scenario: 超时那次的响应与 v0.8.2 相同
    """
    configure(large_vault, recall=LARGE_RECALL)
    with mcp(large_vault) as session:
        session.call("recall", {"query": "zzzwarmupnohit", "limit": 20})
        answer = session.timed_call("recall", {"query": TOKEN, "limit": 20})

    text = tool_text(answer.raw)
    value = payload(answer.raw)
    assert degraded(value).get("memory_metadata") == METADATA_TIMEOUT, degraded(value)
    golden("s5_2/recall/normalized_sha256", digest(normalize_elapsed(text)))
    bound = MEMORY_DEADLINE + GRACE + MARGIN
    assert answer.seconds <= bound, {"seconds": answer.seconds, "bound": bound, "load1": load1()}


def test_s5_3_a_scan_that_finishes_in_time_answers_as_v082(
    make_vault: Any, mcp: Any, golden: Any
) -> None:
    """Requirement: metadata worker 受截止约束（默认开的修复例外）
    Scenario: 截止前完成时与 v0.8.2 一致
    """
    vault = make_vault(small_library())
    configure(vault)
    with mcp(vault) as session:
        texts = {
            (intent, limit): tool_text(
                session.call("recall", {"query": TOKEN, "intent": intent, "limit": limit})
            )
            for intent in ("any", "progress")
            for limit in (1, 20)
        }

    # The comparison covers the staleness fields: the scan did finish and
    # marked rows (not an empty comparison).
    widest = json.loads(texts[("any", 20)])
    stale = [row for row in widest["results"] if row.get("possibly_stale")]
    assert stale and all(row.get("newer_ref") for row in stale), widest["results"]
    assert "memory_metadata" not in degraded(widest), degraded(widest)
    for (intent, limit), text in texts.items():
        golden(
            "s5_3/recall/" + intent + "/" + str(limit) + "/normalized_sha256",
            digest(normalize_elapsed(text)),
        )

"""Requirement: 标签 worker 不读超过 2 MB 的文件 (ADDED).

With labels on, the label worker checks a file's metadata before reading it
and skips files over 2 MB, so a huge question written straight into the vault
cannot keep the worker past its deadline.
"""

from __future__ import annotations

from typing import Any

import pytest
from _g5f_support import (
    EDGE_MARKER,
    TOKEN,
    TWO_MB,
    configure,
    contradiction_library,
    describe,
    is_busy,
    memory_rows,
    padded_question,
    payload,
    row_labels,
)

#: The size of the huge question the spec names.
HUGE_BYTES = 60 * 1024 * 1024

#: Immediate retries the scenario makes.
RETRIES = 5

#: The label deadline of the 60 MB scenario.  The spec names 0.3 s; measured on
#: v0.8.2 at load1 14-25 the pre-fix worker gets through the 60 MB file in about
#: 0.25 s, so a 0.3 s deadline does not tell red from green there (the case
#: passed on v0.8.2).  Following the spec's rule for timing scenarios (tune the
#: limit so red and green separate, G5 audit M3) it is lowered to 0.1 s; the
#: label step of the delivered worker, which skips the file, takes a few
#: milliseconds on the same vault.
HUGE_LABEL_DEADLINE = 0.1


@pytest.mark.load_sensitive
def test_s3_1_a_60_mb_question_does_not_hold_the_worker_past_the_deadline(
    make_vault: Any, mcp: Any
) -> None:
    """Requirement: 标签 worker 不读超过 2 MB 的文件
    Scenario: 60 MB 问题文件不拖过截止
    """
    documents = contradiction_library()
    # Written straight into memories/ (the write gate caps files far lower).
    documents["q-huge"] = padded_question("q-huge", HUGE_BYTES)
    vault = make_vault(documents)
    assert (vault / "memories" / "q-huge.md").stat().st_size == HUGE_BYTES
    configure(
        vault,
        labels=True,
        recall={"max_inflight": 1, "source_timeouts": {"memory_labels": HUGE_LABEL_DEADLINE}},
    )
    with mcp(vault) as session:
        session.call("recall", {"query": "zzzwarmupnohit", "limit": 20})
        answers = session.immediate_series("recall", {"query": TOKEN, "limit": 20}, RETRIES)

    context = describe(answers)
    values = [payload(answer.raw) for answer in answers]
    assert sum(1 for value in values if is_busy(value)) == 0, context
    for value in values:
        labels = row_labels(memory_rows(value)["m-row1"])
        assert "open_question:q-huge" not in labels, (labels, context)
        assert "open_question:q-alpha" in labels, (labels, context)


def test_s3_2_a_question_of_exactly_2_mb_still_takes_part(
    make_vault: Any, mcp: Any, golden: Any
) -> None:
    """Requirement: 标签 worker 不读超过 2 MB 的文件
    Scenario: 恰好 2 MB 的问题仍参与
    """
    documents = contradiction_library()
    documents["q-edge"] = padded_question("q-edge", TWO_MB, marker=EDGE_MARKER)
    vault = make_vault(documents)
    assert (vault / "memories" / "q-edge.md").stat().st_size == 2_097_152

    # GIVEN: q-edge is a question Fleet returns as a row.
    configure(vault, labels=False)
    with mcp(vault) as session:
        visible = memory_rows(payload(session.call("recall", {"query": EDGE_MARKER, "limit": 20})))
    assert "q-edge" in visible, sorted(visible)

    configure(vault, labels=True)
    with mcp(vault) as session:
        value = payload(session.call("recall", {"query": TOKEN, "limit": 20}))

    # THEN: m-row1's labels are what v0.8.2 gives for the same request.
    golden("s3_2/m-row1/recall_labels", list(memory_rows(value)["m-row1"]["recall_labels"]))

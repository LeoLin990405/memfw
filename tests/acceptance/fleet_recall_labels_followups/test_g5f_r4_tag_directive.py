"""Requirement: 含 %TAG 指令的问题文件交给完整解析 (ADDED).

With labels on, the byte prefilter does not decide "no open question" for a
file that contains `%TAG`; such a file is decided by the full parse.
"""

from __future__ import annotations

from typing import Any

from _g5f_support import (
    TAG_MARKER,
    TOKEN,
    bad_tag_question,
    beta_question,
    configure,
    contradiction_library,
    degraded,
    memory_rows,
    native_rows,
    payload,
    row_labels,
    tag_question,
)


def test_s4_1_a_question_that_redefines_a_tag_prefix_is_labelled(make_vault: Any, mcp: Any) -> None:
    """Requirement: 含 %TAG 指令的问题文件交给完整解析
    Scenario: %TAG 重定义前缀的问题被标出
    """
    documents = contradiction_library()
    documents["q-tag"] = tag_question("q-tag", marker=TAG_MARKER)
    vault = make_vault(documents)
    raw_file = (vault / "memories" / "q-tag.md").read_text(encoding="utf-8")
    assert raw_file.startswith("---\n%TAG !e! "), raw_file[:80]
    assert "type: !e!str open-question" in raw_file

    # GIVEN: Fleet returns q-tag as a memory row (checked with labels off).
    configure(vault, labels=False)
    with mcp(vault) as session:
        visible = memory_rows(payload(session.call("recall", {"query": TAG_MARKER, "limit": 20})))
    assert "q-tag" in visible, sorted(visible)

    configure(vault, labels=True)
    with mcp(vault, compat=False) as session:
        native = native_rows(
            payload(
                session.call(
                    "memory_search", {"query": TOKEN, "mode": "fts", "labels": True, "limit": 50}
                )
            )
        )
    with mcp(vault) as session:
        fleet = payload(session.call("recall", {"query": TOKEN, "limit": 20}))

    assert "open_question:q-tag" in row_labels(native["m-row1"]), native["m-row1"]
    fleet_row1 = row_labels(memory_rows(fleet)["m-row1"])
    assert "open_question:q-tag" in fleet_row1, (fleet_row1, degraded(fleet))


def test_s4_2_a_tag_file_that_does_not_parse_is_skipped_silently(make_vault: Any, mcp: Any) -> None:
    """Requirement: 含 %TAG 指令的问题文件交给完整解析
    Scenario: %TAG 文件解析失败时静默跳过
    """
    documents = contradiction_library()
    documents["q-beta"] = beta_question()
    documents["q-badtag"] = bad_tag_question("q-badtag")
    vault = make_vault(documents)
    broken = (vault / "memories" / "q-badtag.md").read_text(encoding="utf-8")
    assert "%TAG" in broken

    configure(vault, labels=True)
    with mcp(vault) as session:
        raw = session.call("recall", {"query": TOKEN, "limit": 20})
    value = payload(raw)

    assert "memory_labels" not in degraded(value), degraded(value)
    rows = memory_rows(value)
    assert row_labels(rows["m-row1"]) == [
        "open_question:q-alpha",
        "open_question:q-beta",
        "conflicted",
    ], rows["m-row1"]
    assert row_labels(rows["m-row3"]) == ["open_question:q-alpha", "open_question:q-beta"]
    assert "q-badtag" not in raw

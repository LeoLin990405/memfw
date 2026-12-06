"""Session summaries are reported as retained, never as residue.

Requirement: residue 检查范围
Scenario: 会话摘要只报保留

The spec marks this scenario as developer-unit-test territory, but the
parameter and the report shape are public, so the acceptance suite drives
them with a synthetic worker state database.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from delete_cascade_support import TARGET_ID, Sandbox, checks_by_store


def _write_worker_state(path: Path, rows: list[tuple[str, str, str]]) -> None:
    """A synthetic conversation worker state database.

    The residue command reads the summaries table and searches its summary,
    intent and outcome columns for the complete token of the memory id.
    """

    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE summaries (summary TEXT, intent TEXT, outcome TEXT)")
        connection.executemany("INSERT INTO summaries VALUES (?, ?, ?)", rows)
        connection.commit()
    finally:
        connection.close()


def test_a_session_summary_naming_the_memory_is_only_retained(vault: Sandbox) -> None:
    """Requirement: residue 检查范围
    Scenario: 会话摘要只报保留

    GIVEN a synthetic worker state database with one summary naming the
    target, and the target deleted.
    WHEN residue runs with --worker-state.
    THEN the summaries check reports retained true and residue false, and the
    exit code stays 0: a session summary is the session record, not a copy of
    the memory.

    New behaviour: the baseline has no --worker-state parameter at all.
    """

    state = vault.root / "worker-state.sqlite3"
    _write_worker_state(
        state,
        [("Discussed mem:" + TARGET_ID + " widgets topic", "intent about widgets", "resolved")],
    )

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    run = vault.residue(TARGET_ID, "--worker-state", str(state))

    assert run.rc == 0, (
        f"会话摘要不算残留，退出码应保持 0，实际 {run.rc}：{run}"
    )
    report = run.json()
    assert report["clean"] is True, f"clean 应为真：{report}"
    assert "summaries" not in report["residue"], (
        f"summaries 不得进入 residue 列表：{report['residue']}"
    )
    grouped = checks_by_store(report)
    assert "summaries" in grouped, f"residue 应当报告 summaries 被检查过：{sorted(grouped)}"
    check = grouped["summaries"][0]
    assert check["retained"] is True, f"summaries 应报 retained: true：{check}"
    assert check["residue"] is False, f"summaries 不得报残留：{check}"
    assert check["rows"]["summaries"] == 1, (
        f"应当恰好数到 1 条提到目标的摘要：{check}"
    )


def test_the_worker_state_token_matching_is_whole_token_only(vault: Sandbox) -> None:
    """Requirement: residue 检查范围
    Scenario: 会话摘要只报保留

    A complete token means the id is not preceded or followed by a letter, a
    digit, an underscore or a hyphen.  This pins that rule on the summaries
    store, because a prefix match would report summaries that never named the
    memory.  New behaviour: the baseline has no --worker-state parameter.
    """

    matching = vault.root / "matching.sqlite3"
    _write_worker_state(
        matching,
        [
            ("see mem:" + TARGET_ID + " for details", "intent", "done"),
            ("look at " + TARGET_ID + ".", "intent", "done"),
            ("plain " + TARGET_ID, "intent", "done"),
        ],
    )
    non_matching = vault.root / "non-matching.sqlite3"
    _write_worker_state(
        non_matching,
        [
            ("see " + TARGET_ID + "X", "intent", "done"),
            ("see X" + TARGET_ID, "intent", "done"),
            ("see " + TARGET_ID + "_extra", "intent", "done"),
            ("see " + TARGET_ID + "-extra", "intent", "done"),
        ],
    )

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    match_run = vault.residue(TARGET_ID, "--worker-state", str(matching))
    plain_run = vault.residue(TARGET_ID, "--worker-state", str(non_matching))

    assert match_run.rc == 0 and plain_run.rc == 0, (
        f"两种情况都不算残留：{match_run.rc} / {plain_run.rc}；{match_run} / {plain_run}"
    )
    report_match = match_run.json()
    report_plain = plain_run.json()
    matched = checks_by_store(report_match)["summaries"][0]["rows"]["summaries"]
    plain = checks_by_store(report_plain)["summaries"][0]["rows"]["summaries"]
    assert matched == 3, f"三种完整记号写法都应被数到：{matched}"
    assert plain == 0, (
        f"前后紧邻字母/数字/下划线/连字符的写法都不应被数到：{plain}"
    )


def test_an_unreadable_worker_state_fails_closed(vault: Sandbox) -> None:
    """Requirement: residue 检查范围
    Scenario: 会话摘要只报保留

    A worker state file that cannot be read as a summaries table must count as
    residue (fail closed) rather than as a silent clean.  New behaviour: the
    baseline has no --worker-state parameter.
    """

    broken = vault.root / "broken.sqlite3"
    broken.write_bytes(b"this is not a sqlite database at all")

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    run = vault.residue(TARGET_ID, "--worker-state", str(broken))

    assert run.rc == 1, (
        f"读不出的 worker state 应按残留处理（退出码 1），实际 {run.rc}：{run}"
    )
    report = run.json()
    assert "summaries" in report["residue"], (
        f"residue 列表应含 summaries：{report['residue']}"
    )
    check = checks_by_store(report)["summaries"][0]
    assert check["residue"] is True, f"读不出时应报残留：{check}"
    assert check.get("error") == "unreadable", (
        f"应带 error: unreadable：{check}"
    )


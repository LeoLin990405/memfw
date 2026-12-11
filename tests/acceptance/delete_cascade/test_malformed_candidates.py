"""A malformed candidate file must not take the delete or residue down with it.

Requirement: 删除级联清理派生存储 / residue 检查范围
Audit finding I-5: _candidates/ is treated as a directory an agent or a sync
tool may write, so its files are untrusted input.  On r1 a Markdown candidate
whose frontmatter aliases itself made the reference walk loop forever, so
memfw delete --apply hung after the DELETE had already committed, holding the
vault lock and leaving a pending marker; and a JSON candidate nested 200,000
levels deep made forget residue exit with a Rich traceback that printed host
paths, so residue became unusable for the whole vault.

The ruling requires: deduplicate by object id with a node limit, count an
unreadable file as unreadable residue, catch Exception (including
RecursionError) per file, and never let an exception escape to the CLI.
"""

from __future__ import annotations

from delete_cascade_support import (
    TARGET_ID,
    Sandbox,
    checks_by_store,
    host_paths_in,
    write_cyclic_alias_candidate,
    write_ultra_deep_json_candidate,
)

#: How long a delete or a residue call may take before the suite calls it hung.
#: A normal delete of this synthetic vault takes about two seconds, so this is
#: a generous bound that still separates "slow" from "never comes back".
BOUND = 60


def _assert_bounded_delete(vault: Sandbox):
    deleted = vault.delete(TARGET_ID, timeout=BOUND)
    assert not deleted.timed_out, (
        f"delete 在 {BOUND} 秒内没有返回（已提交删除后挂起）：{deleted}"
    )
    assert deleted.rc == 0, f"畸形候选不得阻止已提交的删除：{deleted}"
    lines = [line for line in deleted.err.splitlines() if line.strip()]
    assert len(lines) == 1, (
        f"候选处理失败应当恰好打一行 stderr 提示，实际 {len(lines)} 行：{deleted.err!r}"
    )
    assert "candidates" in lines[0], f"这一行应当点名 candidates：{lines[0]!r}"
    assert host_paths_in(deleted.err, vault) == [], (
        f"提示不得含主机路径：{deleted.err!r}"
    )
    return deleted


def _assert_residue_reports_unreadable(vault: Sandbox, expected: int) -> None:
    run = vault.residue(TARGET_ID, timeout=BOUND)
    assert not run.timed_out, f"residue 在 {BOUND} 秒内没有返回：{run}"
    assert run.rc == 1, f"读不出的候选按残留处理，退出码应为 1，实际 {run.rc}：{run}"
    report = run.json()  # asserts stdout is JSON
    assert report["clean"] is False, f"clean 应为假：{report}"
    assert "candidates" in report["residue"], (
        f"residue 列表应含 candidates：{report['residue']}"
    )
    check = checks_by_store(report)["candidates"][0]
    assert check.get("error") == "unreadable", f"应带 error: unreadable：{check}"
    assert check["residue"] is True, f"candidates 应报残留：{check}"
    rows = check["rows"]
    assert "unreadable" in rows, f"residue 必须计入读不出的候选：{check}"
    assert rows["unreadable"] == expected, (
        f"应当恰好数到 {expected} 个读不出的候选：{check}"
    )
    assert check.get("remedy"), f"残留的 store 应给 remedy：{check}"
    assert "Traceback" not in run.err, f"异常不得逃到 CLI：{run.err!r}"
    assert host_paths_in(run.err, vault) == [], (
        f"residue 的 stderr 不得含主机路径：{run.err!r}"
    )
    assert host_paths_in(run.out, vault) == [], (
        f"residue 的 stdout 不得含主机路径：{run.out!r}"
    )


def test_a_cyclic_alias_candidate_cannot_hang_the_delete(vault: Sandbox) -> None:
    """Audit I-5 (new behaviour).

    GIVEN a Markdown candidate under _candidates/ whose frontmatter aliases
    itself, so a YAML load builds a cyclic list.
    WHEN the target is deleted and residue runs.
    THEN the delete returns within the bound, commits, and prints one stderr
    line; residue exits 1 with JSON on stdout, no host path and no traceback,
    and counts the file as unreadable.

    New behaviour: on r1 the delete never returns, and after it is killed the
    vault needs an explicit memfw recover.
    """

    write_cyclic_alias_candidate(vault.vault / "_candidates" / "probe" / "cyclic.md")
    _assert_bounded_delete(vault)
    _assert_residue_reports_unreadable(vault, expected=1)


def test_an_ultra_deep_json_candidate_does_not_crash_residue(vault: Sandbox) -> None:
    """Audit I-5 (new behaviour).

    GIVEN a JSON candidate under _candidates/ nested 200,000 levels deep, which
    makes json.loads raise RecursionError.
    WHEN the target is deleted and residue runs.
    THEN the delete returns within the bound and residue answers rc 1 with JSON
    on stdout, no host path and no traceback, counting the file as unreadable.

    New behaviour: on r1 residue prints a Rich traceback that names host paths
    and its stdout is not JSON at all.
    """

    write_ultra_deep_json_candidate(vault.vault / "_candidates" / "probe" / "deep.json")
    _assert_bounded_delete(vault)
    _assert_residue_reports_unreadable(vault, expected=1)


def test_two_malformed_candidates_are_both_counted_as_unreadable(vault: Sandbox) -> None:
    """Audit I-5 (new behaviour).

    One malformed file must not hide the other: the unreadable counter has to
    count files, not just report that something went wrong.
    """

    base = vault.vault / "_candidates" / "probe"
    write_cyclic_alias_candidate(base / "cyclic.md")
    write_ultra_deep_json_candidate(base / "deep.json")
    _assert_bounded_delete(vault)
    _assert_residue_reports_unreadable(vault, expected=2)

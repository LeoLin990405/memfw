"""One failing cascade step must not block or roll back the delete.

Requirement: 删除级联清理派生存储
Scenario: 一步失败不影响删除

The spec marks this scenario as developer-unit-test territory (it names a test
hook that makes the catalog step raise).  A black-box acceptance test cannot
use that hook, so it makes exactly one step fail from the outside: the catalog
database file is overwritten with bytes that are not a SQLite database.  The
other approaches were measured and rejected: truncating the file to zero bytes
still parses as an empty database, replacing it with a directory makes both the
cascade and residue skip it silently, and chmod 000 aborts the delete before it
starts (the transaction fingerprint reads every vault file).
"""

from __future__ import annotations

from delete_cascade_support import (
    TARGET_BODY,
    TARGET_ID,
    Sandbox,
    checks_by_store,
)

#: Bytes that are certainly not a SQLite database header.
GARBAGE = b"this is not a sqlite database at all, not even close" * 8


def test_a_failing_catalog_step_does_not_block_the_delete(built_vault: Sandbox) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: 一步失败不影响删除

    GIVEN a vault with the three derived stores built, and the catalog
    database replaced by bytes that cannot be read as SQLite.
    WHEN the target is deleted.
    THEN the delete is committed (file gone, show refuses it, the event log
    verifies), stdout and the exit code keep their baseline shape, stderr
    carries exactly one line that names no path and no body text and points
    at forget residue, the other cascade steps still ran, and residue reports
    the catalog store as residue with a remedy.

    New behaviour: on the baseline there is no cascade, so the same corruption
    produces an empty stderr and no catalog check at all.
    """

    built_vault.catalog_db().write_bytes(GARBAGE)

    deleted = built_vault.delete(TARGET_ID)

    # The delete itself is committed and unchanged.
    assert deleted.rc == 0, f"删除不应被级联失败阻止：{deleted}"
    assert deleted.out.strip() == f"Deleted {TARGET_ID}; rollback is unavailable", (
        f"delete 的 stdout 应保持基线形态：{deleted.out!r}"
    )
    assert not built_vault.memory_file(TARGET_ID).exists(), (
        "删除已提交：目标文件不应还在"
    )
    shown = built_vault.memfw("show", TARGET_ID, "-r", str(built_vault.vault))
    assert shown.rc != 0, f"删除后 show 应当拒绝：{shown}"
    verified = built_vault.memfw("log", "verify", "-r", str(built_vault.vault))
    assert verified.rc == 0, f"事件日志应当仍然可验证：{verified}"
    assert verified.json()["valid"] is True, f"事件日志应有效：{verified.out}"

    # Exactly one stderr line, no path, no body text, pointing at residue.
    lines = [line for line in deleted.err.splitlines() if line.strip()]
    assert len(lines) == 1, (
        f"stderr 应当恰好一行提示，实际 {len(lines)} 行：{deleted.err!r}"
    )
    hint = lines[0]
    assert "forget residue" in hint, f"提示应当指向 memfw forget residue：{hint!r}"
    assert "/" not in hint and "\\" not in hint, (
        f"提示不得含路径：{hint!r}"
    )
    assert TARGET_BODY not in hint, f"提示不得含正文：{hint!r}"

    # The other steps still ran, and the failed one is reported honestly.
    rc, report = built_vault.residue_json(TARGET_ID)
    assert rc == 1, f"应当以 1 退出：{rc}；报告：{report}"
    assert "catalog" in report["residue"], (
        f"residue 列表应含 catalog：{report['residue']}"
    )
    grouped = checks_by_store(report)
    catalog = grouped["catalog"][0]
    assert catalog["residue"] is True, f"catalog 应报残留：{catalog}"
    assert catalog.get("error") == "unreadable", (
        f"读不出的库应带 error: unreadable：{catalog}"
    )
    assert catalog.get("remedy") == "memfw catalog build", (
        f"catalog 的 remedy 应指向重建：{catalog}"
    )

    # related and bm25s were still cleaned by the same delete.
    assert all(check["residue"] is False for check in grouped["related"]), (
        f"related 步骤应当照常完成：{grouped['related']}"
    )
    assert all(check["residue"] is False for check in grouped["bm25s"]), (
        f"bm25s 步骤应当照常完成：{grouped['bm25s']}"
    )
    assert built_vault.bm25s_build_dirs() == [], (
        "bm25s 构建目录应当照常被删除"
    )

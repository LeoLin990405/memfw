"""The cascade on the two cache-root projections the requirement sentence names.

Requirement: 删除级联清理派生存储
Scenario: 默认路径的三个派生投影删后无残留
Scenario: 删除前的检出正对照

The requirement sentence of 删除级联清理派生存储 lists six stores that
memfw forget residue must report clean after a delete: related, catalog,
bm25s, corroboration, usage and candidates.  The scenario under it names
only the first three in its THEN clause.  corroboration and usage live at
default paths too (the cache root derived from the vault), so they are
pinned here under the same scenario, and the detection that makes the
assertion meaningful is pinned as its positive control.

corroboration is built by its public rebuild command; usage has no public
builder, so the file the residue check reads is created here with the
schema that check counts.
"""

from __future__ import annotations

import os

from delete_cascade_support import (
    CONTROL_ID,
    TARGET_ID,
    Sandbox,
    checks_by_store,
    create_usage_db,
    seed_rows,
)

#: The two projections this module pins, each with the table it counts.
PROJECTIONS = (("corroboration", "mentions"), ("usage", "used"))

#: A fixed synthetic timestamp; nothing here depends on the clock.
SEEN = "2026-03-01T00:00:00Z"

MENTION_COLUMNS = ("memory_id", "app", "session_id", "first_seen", "last_seen")
USED_COLUMNS = ("memory_id", "app", "session_id", "used_at")


def _seed(vault: Sandbox) -> None:
    """Give both projections one row for the target and one for the control."""

    corroboration = vault.corroboration_path()
    usage = vault.usage_path(corroboration)
    create_usage_db(usage)
    seed_rows(
        corroboration,
        "mentions",
        MENTION_COLUMNS,
        [
            (TARGET_ID, "acceptance", "s-1", SEEN, SEEN),
            (CONTROL_ID, "acceptance", "s-2", SEEN, SEEN),
        ],
    )
    seed_rows(
        usage,
        "used",
        USED_COLUMNS,
        [
            (TARGET_ID, "acceptance", "s-1", SEEN),
            (CONTROL_ID, "acceptance", "s-2", SEEN),
        ],
    )


def test_the_two_cache_root_projections_have_no_residue_after_delete(vault: Sandbox) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: 默认路径的三个派生投影删后无残留

    GIVEN a synthetic vault with two public memories, and the corroboration
    and usage projections at their default cache-root paths carrying one row
    for the target and one row for the control.
    WHEN the target is deleted and residue is run with no path arguments.
    THEN residue exits 0, reports state deleted and clean, and both
    projections report zero rows while their files stay in place; the control
    memory keeps its row in both.

    New behaviour: on the baseline the cascade does not exist, so both
    projections still carry the row of the deleted memory and residue exits 1.
    """

    _seed(vault)

    before = vault.residue(TARGET_ID)
    assert before.rc == 3, f"删除前目标仍存活，residue 应以 3 退出：{before.rc}"
    before_report = before.json()
    before_checks = checks_by_store(before_report)
    for store, table in PROJECTIONS:
        assert store in before_checks, (
            f"删除前 residue 没有检查 {store}：{sorted(before_checks)}"
        )
        assert any(check["rows"] == {table: 1} for check in before_checks[store]), (
            f"删除前 {store} 应带一行 {table}（证明后面的「无残留」不是空跑）："
            f"{before_checks[store]}"
        )

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    assert deleted.out.strip() == f"Deleted {TARGET_ID}; rollback is unavailable", (
        f"delete 的 stdout 应保持基线形态：{deleted.out!r}"
    )
    assert deleted.err.strip() == "", (
        "没有级联步骤失败时 delete 不应在 stderr 打提示；实际："
        f"{deleted.err!r}"
    )

    after = vault.residue(TARGET_ID)
    assert after.rc == 0, (
        f"级联应当清掉 corroboration 与 usage 的行，residue 应干净退出（0），实际 {after.rc}；"
        f"报告：{after.out.strip()[:2000]}"
    )
    report = after.json()
    assert report["state"] == "deleted", f"state 应为 deleted：{report}"
    assert report["clean"] is True, f"clean 应为真：{report}"
    assert report["residue"] == [], f"residue 列表应为空：{report}"
    grouped = checks_by_store(report)
    for store, table in PROJECTIONS:
        assert store in grouped, f"residue 没有检查 {store}：{sorted(grouped)}"
        for check in grouped[store]:
            assert check["present"] is True, (
                f"级联只删 {store} 的行，投影文件本身应当还在：{check}"
            )
            assert check["residue"] is False, f"{store} 仍有残留：{check}"
            assert check["rows"] == {table: 0}, (
                f"{store} 的 {table} 行应当被删干净：{check}"
            )

    control = vault.residue(CONTROL_ID)
    assert control.rc == 3, f"对照记忆仍存活，residue 应以 3 退出：{control.rc}"
    control_report = control.json()
    assert control_report["state"] == "live", f"对照记忆应为 live：{control_report}"
    control_checks = checks_by_store(control_report)
    for store, table in PROJECTIONS:
        assert any(check["rows"] == {table: 1} for check in control_checks.get(store, [])), (
            f"对照记忆在 {store} 里应仍有 {table} 行（证明级联只删了目标的行）："
            f"{control_checks.get(store)}"
        )


def test_the_two_cache_root_projections_are_detected_before_any_delete(vault: Sandbox) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: 删除前的检出正对照

    GIVEN the same two projections carrying one row for the target.
    WHEN the Markdown file of the target is removed behind memfw back, so no
    delete event and no cascade ever ran.
    THEN residue exits 1 and reports both projections as residue, with their
    row counts and a remedy that names no host path.

    Guard: the cascade table marks both of these 默认检查（基线）, so this
    holds on the baseline as well; it is what makes the assertion above
    meaningful.
    """

    _seed(vault)
    bypassed = vault.memory_file(TARGET_ID)
    assert bypassed.is_file(), "目标记忆文件应当存在"
    bypassed.unlink()

    run = vault.residue(TARGET_ID)
    assert run.rc == 1, (
        f"绕过 memfw 删除后 residue 应以 1 退出：{run.rc}；输出：{run.out[:2000]}"
    )
    report = run.json()
    assert report["state"] == "absent", f"绕过删除后 state 应为 absent：{report}"
    assert report["clean"] is False, f"clean 应为假：{report}"
    grouped = checks_by_store(report)
    for store, table in PROJECTIONS:
        assert store in report["residue"], (
            f"residue 列表应含 {store}：{report['residue']}"
        )
        assert store in grouped, f"residue 没有检查 {store}：{sorted(grouped)}"
        for check in grouped[store]:
            assert check["residue"] is True, f"{store} 应当报告残留：{check}"
            assert check["rows"] == {table: 1}, f"{store} 的残留应带行数：{check}"
            remedy = check.get("remedy")
            assert isinstance(remedy, str) and remedy.strip(), (
                f"{store} 的残留应带 remedy：{check}"
            )
            assert str(vault.root) not in remedy, (
                f"{store} 的 remedy 不应含沙箱路径：{remedy!r}"
            )
            assert os.path.realpath(str(vault.root)) not in remedy, (
                f"{store} 的 remedy 不应含解析后的沙箱路径：{remedy!r}"
            )

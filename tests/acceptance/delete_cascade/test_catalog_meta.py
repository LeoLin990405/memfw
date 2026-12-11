"""The catalog meta row of a deleted memory is part of the deletion.

Requirement: 删除级联清理派生存储 / residue 检查范围
Audit finding I-4: memfw catalog build writes one meta row per memory, keyed
input:mem:<id>.  r1 cleaned objects, links and legacy_ids but left that row, and
residue never counted meta or legacy_ids, so the answer was clean: true while
the catalog still carried the deleted memory's tenant, privacy, evidence, tags
and timestamps.

The ruling adds the meta row to the deletion obligation and adds meta and
legacy_ids to the residue counters.
"""

from __future__ import annotations

from delete_cascade_support import (
    TARGET_ID,
    Sandbox,
    checks_by_store,
    count_rows,
)

#: The catalog meta key that carries one memory's metadata.
META_KEY = "input:mem:" + TARGET_ID


def test_the_catalog_meta_row_of_the_deleted_memory_is_gone(vault: Sandbox) -> None:
    """Audit I-4 (new behaviour).

    GIVEN a catalog built over the target and the control.
    WHEN the target is deleted and residue runs.
    THEN residue reports the catalog store clean and counts both meta and
    legacy_ids for the deleted memory as zero, and no input:mem:<id> row is left
    in the catalog.

    New behaviour: on r1 the meta row survives the delete and residue reports
    neither a meta nor a legacy_ids counter.
    """

    built = vault.build_catalog()
    assert built.rc == 0, f"catalog build 失败：{built}"
    catalog = vault.catalog_db()
    assert count_rows(catalog, "SELECT COUNT(*) FROM meta WHERE key = ?", (META_KEY,)) == 1, (
        "前置条件：建库后 catalog 应当有一条目标的 meta 行"
    )

    deleted = vault.delete(TARGET_ID)
    assert not deleted.timed_out, f"delete 没有在限时内返回：{deleted}"
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    rc, report = vault.residue_json(TARGET_ID)
    assert rc == 0, f"级联清干净后 residue 应干净退出，实际 {rc}：{report}"
    assert report["clean"] is True, f"clean 应为真：{report}"
    assert "catalog" not in report["residue"], (
        f"catalog 不应报残留：{report['residue']}"
    )

    check = checks_by_store(report)["catalog"][0]
    rows = check["rows"]
    assert "meta" in rows, f"residue 必须计入 catalog 的 meta 行：{check}"
    assert "legacy_ids" in rows, f"residue 必须计入 catalog 的 legacy_ids 行：{check}"
    assert rows["meta"] == 0, f"被删记忆的 meta 残留应为 0：{check}"
    assert rows["legacy_ids"] == 0, f"被删记忆的 legacy_ids 残留应为 0：{check}"

    assert count_rows(catalog, "SELECT COUNT(*) FROM meta WHERE key = ?", (META_KEY,)) == 0, (
        "级联后 catalog 里不应当再有目标的 input:mem:<id> 行"
    )


def test_a_catalog_meta_row_left_behind_is_reported_as_residue(vault: Sandbox) -> None:
    """Audit I-4 positive control (new behaviour).

    The counter has to be able to report something, otherwise "0" proves
    nothing.  With the memory file gone behind memfw's back, the catalog still
    carries the meta row and residue must count it.

    New behaviour: on r1 residue reports no meta counter at all.
    """

    built = vault.build_catalog()
    assert built.rc == 0, f"catalog build 失败：{built}"

    vault.memory_file(TARGET_ID).unlink()
    reindexed = vault.build_index()
    assert reindexed.rc == 0, f"index rebuild 失败：{reindexed}"

    rc, report = vault.residue_json(TARGET_ID)
    assert rc == 1, f"catalog 仍带着目标时退出码应为 1，实际 {rc}：{report}"
    assert "catalog" in report["residue"], f"residue 列表应含 catalog：{report['residue']}"
    check = checks_by_store(report)["catalog"][0]
    rows = check["rows"]
    assert "meta" in rows, f"residue 必须计入 catalog 的 meta 行：{check}"
    assert "legacy_ids" in rows, f"residue 必须计入 catalog 的 legacy_ids 行：{check}"
    assert rows["meta"] >= 1, f"留下的 meta 行应当被数到：{check}"
    assert check["residue"] is True, f"catalog 应报残留：{check}"
    assert check.get("remedy"), f"残留的 store 应给 remedy：{check}"

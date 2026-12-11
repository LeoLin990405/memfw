"""The cascade on the three default derived-store paths, and its control.

Requirement: 删除级联清理派生存储
Scenario: 默认路径的三个派生投影删后无残留
Scenario: 删除前的检出正对照
"""

from __future__ import annotations

from typing import Any

from delete_cascade_support import (
    CONTROL_ID,
    TARGET_ID,
    Sandbox,
    checks_by_store,
)

#: The three stores this scenario names. On the baseline only ``related`` is
#: checked without an explicit path, so every one of them is a new-behaviour
#: assertion.
THREE_STORES = ("related", "catalog", "bm25s")

#: The origins the spec allows on a related/catalog/bm25s check.
ALLOWED_ORIGINS = {"flag", "default", "registered"}


def _assert_three_stores_clean(report: Any) -> None:
    """related, catalog and bm25s each appear at least once and are clean."""

    grouped = checks_by_store(report)
    for store in THREE_STORES:
        assert store in grouped, (
            f"forget residue 没有检查 {store}；实际检查集合 "
            f"{sorted(grouped)}。不带路径参数时 catalog 与 bm25s 应当被自动检查。"
        )
        assert len(grouped[store]) >= 1
        for check in grouped[store]:
            assert check["residue"] is False, (
                f"{store} 仍有残留：{check}"
            )
            origin = check.get("origin")
            assert origin in ALLOWED_ORIGINS, (
                f"{store} 的检查缺少合法的 origin（flag/default/registered）：{check}"
            )


def test_the_three_default_projections_have_no_residue_after_delete(built_vault: Sandbox) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: 默认路径的三个派生投影删后无残留

    GIVEN a synthetic vault with two public memories and the related,
    catalog and bm25s projections built by their public commands.
    WHEN the target is deleted and residue is run with no path arguments.
    THEN residue exits 0, reports the memory deleted and clean, and its
    related, catalog and bm25s checks all report no residue; the control
    memory is still present in all three stores.

    New behaviour: on the baseline the cascade does not exist, so residue
    still reports the related projection and never checks catalog or bm25s.
    """

    deleted = built_vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    assert deleted.out.strip() == f"Deleted {TARGET_ID}; rollback is unavailable", (
        f"delete 的 stdout 应保持基线形态：{deleted.out!r}"
    )
    assert deleted.err.strip() == "", (
        "没有级联步骤失败时 delete 不应在 stderr 打提示；实际："
        f"{deleted.err!r}"
    )

    rc, report = built_vault.residue_json(TARGET_ID)

    assert rc == 0, (
        f"forget residue 应干净退出（0），实际 {rc}；报告："
        f"{report}"
    )
    assert report["state"] == "deleted", f"state 应为 deleted：{report}"
    assert report["clean"] is True, f"clean 应为真：{report}"
    assert report["residue"] == [], f"residue 列表应为空：{report}"
    _assert_three_stores_clean(report)

    # The control memory must still be in the row-level stores: a cascade that
    # wiped every row would also satisfy "no residue" for the target.
    #
    # bm25s is deliberately not asserted here.  The cascade table makes the
    # obligation "delete every build directory whose docs.json lists the id",
    # and one build indexes the whole vault, so the build that carried the
    # target is removed whole and takes the control with it.  The scenario AND
    # clause asks for the control to stay in all three stores; for bm25s that
    # cannot hold at the same time as the table.  The consequence is asserted
    # on its own below, and the conflict is reported as a spec question.
    control_rc, control = built_vault.residue_json(CONTROL_ID)
    assert control_rc == 3, f"对照记忆仍存活，residue 应以 3 退出：{control_rc}"
    assert control["state"] == "live", f"对照记忆应为 live：{control}"
    control_checks = checks_by_store(control)
    for store in ("related", "catalog"):
        assert store in control_checks, (
            f"对照记忆的 residue 没有检查 {store}：{sorted(control_checks)}"
        )
        assert any(check["rows"] for check in control_checks[store]), (
            f"对照记忆在 {store} 里应仍有行（证明级联只删了目标）：{control_checks[store]}"
        )


def test_the_bm25s_build_that_listed_the_target_is_removed_whole(built_vault: Sandbox) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: 默认路径的三个派生投影删后无残留

    The cascade table states the bm25s obligation as "delete every build
    directory whose docs.json lists the id, or whose docs.json cannot be read",
    with the note "the next search rebuilds it".  A build indexes the whole
    vault, so removing the build that carried the target also drops the control
    memory from bm25s.

    This test pins that consequence, because it is the reason the scenario AND
    clause ("the control memory is still in all three stores") cannot hold for
    bm25s.  New behaviour: on the baseline the build directory survives the
    delete untouched.
    """

    builds_before = built_vault.bm25s_build_dirs()
    assert builds_before, "删除前应当至少有一个 bm25s 构建目录"

    deleted = built_vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    builds_after = built_vault.bm25s_build_dirs()
    assert builds_after == [], (
        "列出过目标的 bm25s 构建目录应当整份删除（下次检索重建）；"
        f"实际仍存在：{builds_after}"
    )

    rc, report = built_vault.residue_json(TARGET_ID)
    assert rc == 0, f"residue 应干净退出：{rc}；报告：{report}"
    grouped = checks_by_store(report)
    assert "bm25s" in grouped, f"residue 应当仍报告 bm25s 被检查过：{sorted(grouped)}"
    assert all(check["residue"] is False for check in grouped["bm25s"])
    assert all(check["present"] is False for check in grouped["bm25s"]), (
        f"构建目录已删除，bm25s 检查应为 present: false：{grouped['bm25s']}"
    )

    # And the control memory is gone from bm25s for the same reason.
    control_rc, control = built_vault.residue_json(CONTROL_ID)
    assert control_rc == 3, f"对照记忆仍存活：{control_rc}"
    control_checks = checks_by_store(control)
    assert "bm25s" in control_checks
    assert all(check["present"] is False for check in control_checks["bm25s"]), (
        "对照记忆不再有 bm25s 构建可查（构建被整份删除）："
        f"{control_checks['bm25s']}"
    )


def test_residue_detects_every_store_before_any_delete(built_vault: Sandbox) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: 删除前的检出正对照

    GIVEN the same three stores, and one memory whose Markdown file is removed
    behind memfw back, so no delete event and no cascade ever ran.
    WHEN residue is run on it with the three explicit paths.
    THEN index, related, catalog and bm25s all report residue.

    Guard: this is what makes the "no residue" assertion above meaningful.  It
    holds on the baseline, where all four of these checks already exist.
    """

    built_vault.build_index()
    docs = built_vault.bm25s_docs()
    assert docs, "bm25s 构建应当写出 docs.json"

    bypassed = built_vault.memory_file(CONTROL_ID)
    assert bypassed.is_file()
    bypassed.unlink()

    rc, report = built_vault.residue_json(
        CONTROL_ID,
        "--related-db",
        str(built_vault.related_db()),
        "--catalog-db",
        str(built_vault.catalog_db()),
        "--bm25s-manifest",
        str(docs[0]),
    )

    assert rc == 1, f"绕过 memfw 删除后 residue 应以 1 退出：{rc}；报告：{report}"
    grouped = checks_by_store(report)
    for store in ("index", "related", "catalog", "bm25s"):
        assert store in grouped, f"residue 没有检查 {store}：{sorted(grouped)}"
        assert any(check["residue"] is True for check in grouped[store]), (
            f"{store} 应当报告残留（证明后面的「无残留」不是空跑）：{grouped[store]}"
        )
        assert any(check["rows"] for check in grouped[store]), (
            f"{store} 的残留应当带行数：{grouped[store]}"
        )
    for store in ("index", "related", "catalog", "bm25s"):
        assert store in report["residue"], (
            f"residue 列表应含 {store}：{report['residue']}"
        )

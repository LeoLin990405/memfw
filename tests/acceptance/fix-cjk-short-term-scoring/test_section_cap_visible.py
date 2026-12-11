# ruff: noqa: E501
"""Acceptance tests -- Requirement: 节数上限按可见节计数.

Spec (`specs/notes-fts-cjk-ranking/spec.md`, quoted):

    联合打分前，memfw SHALL 在过滤与准入**之后**数可见节；可见节数 ≤ 上限时照常联合
    打分，> 上限时 SHALL 跳过联合打分、返回原路径（off）的排序，并在响应 errors 中
    加入 cjk_short_scoring_skipped:size。不可见的节（被过滤或被准入拒绝）SHALL NOT
    影响是否跳过。

Scenarios: 上限等于可见节数时加入不可见记忆 / 可见节超过上限时跳过 / 默认上限边界.

The scenario says "加入一条不含任何查询词的 local-private 记忆，重建索引后再以相同
条件再调用".  `memfw index rebuild` does not refresh `.memory-hybrid.sqlite` (the same
on the 0.8.1 baseline), so the two states are built as two vaults from scratch and
the hidden note is asserted to be in the second vault's notes index -- otherwise the
comparison would be vacuous.

The visible rows are graded (1 / 2 / 3 repetitions of 备份 迁移, equal length), so
the joint ranking is observable: `CAP_VISIBLE_EXPECTED_ORDER` is the order the spec
formula gives and `CAP_VISIBLE_OFF_ORDER` the off-path order.  Without the grading
the three rows tie, the tie-break is the section id, and "the joint answer" would be
identical to the off answer -- the response carries no positive "joint scoring ran"
field and its scores are rank-based (`1/(60+rank)`), so only the order can tell.

What this module does *not* pin: a hidden row that were counted in the corpus
statistics could not reorder these rows (equal `dl`, equal `df` for both terms), so
the statistics scope is pinned by `test_admission.py` (the statistics fixture) and
not here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import _cjk_env as cjk_env
import _cjk_matrix as cjk_matrix
import _cjk_surface as surface
import _cjk_vault as cjk_vault
import pytest

QUERY = "备份 迁移"
CLEARANCE = "public,shared"
HIDDEN_ID = "hid-00000"
CAP = "3"


def _rows(call: surface.ToolCall) -> list[tuple[str, Any]]:
    return [(str(row.get("id")), row.get("score")) for row in call.json().get("results") or []]


def _build(root: Path, memories: list[cjk_vault.Memory], *, cap: str | None) -> Path:
    env = cjk_env.child_env(cjk_env.fake_home(root))
    vault = cjk_vault.build_vault(root, memories, env=env)
    if cap is None:
        cjk_vault.set_setting(vault, '"bm25"')
    else:
        cjk_vault.set_setting_and_cap(vault, '"bm25"', cap)
    return vault


def _search(vault: Path, *, clearance: str | None, fleet: bool, setting: str = "bm25") -> surface.ToolCall:
    return cjk_matrix.search_text(
        vault, QUERY, setting=setting, limit=10, clearance=clearance, fleet_compat=fleet
    )


def _assert_hidden_note_is_indexed(vault: Path, *, notes: int) -> None:
    assert surface.count_notes(vault) == notes, (
        f"notes 索引里的笔记数是 {surface.count_notes(vault)}，应为 {notes}"
    )
    with surface.sqlite_readonly(surface.notes_index(vault)) as connection:
        paths = [row[0] for row in connection.execute("SELECT path FROM notes ORDER BY path")]
    assert f"{HIDDEN_ID}.md" in paths, f"不可见记忆没有进 notes 索引: {paths}"


# --------------------------------------------------------------------------- #
# Scenario: 上限等于可见节数时加入不可见记忆
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("fleet", (False, True), ids=("native", "fleet"))
@pytest.mark.parametrize("hidden_terms", (False, True), ids=("no-query-term", "with-query-terms"))
def test_the_cap_counts_only_visible_sections(
    fleet: bool, hidden_terms: bool, tmp_path: Path
) -> None:
    """Requirement: 节数上限按可见节计数
    Scenario: 上限等于可见节数时加入不可见记忆

    GIVEN 合成 trigram vault 有 3 条单节 public 记忆，上限设为 3，设置为 bm25，
         原生模式 clearance=public,shared
    AND 记下一条 CJK 查询的可见顺序与 errors（errors 不含 skipped:size）
    WHEN 加入一条不含任何查询词的 local-private 记忆，重建索引后以相同条件再调用
    THEN 可见顺序与 errors 都与加入前相同
    AND 在 Fleet 兼容模式下重复本场景，结论相同
    """
    clearance = None if fleet else CLEARANCE
    three = _build(tmp_path / "three", cjk_vault.cap_memories_mixed(3, 1), cap=CAP)
    four = _build(
        tmp_path / "four",
        cjk_vault.cap_memories_mixed(3, 1, n_hidden=1, hidden_terms=hidden_terms),
        cap=CAP,
    )

    off = _search(three, clearance=clearance, fleet=fleet, setting="off")
    before = _search(three, clearance=clearance, fleet=fleet)
    after = _search(four, clearance=clearance, fleet=fleet)

    assert surface.count_sections(three) == 3, surface.count_sections(three)
    assert surface.count_sections(four) == 4, (
        f"第二个库的节数是 {surface.count_sections(four)}，应为 4（3 可见 + 1 不可见）"
    )
    _assert_hidden_note_is_indexed(four, notes=4)

    assert not before.is_error and not after.is_error, (
        f"检索报错: {before.text[:200]!r} / {after.text[:200]!r}"
    )
    assert cjk_env.CODE_SKIPPED_SIZE not in before.errors, (
        f"3 可见节、上限 3 就触发了跳过: {before.errors}"
    )
    assert cjk_env.CODE_SKIPPED_SIZE not in after.errors, (
        f"加入不可见记忆后触发了跳过（{surface.count_sections(four)} 节 > 上限 {CAP}）："
        f"不可见的节被计入了: {after.errors}"
    )
    assert after.errors == before.errors, f"errors 变了: {before.errors} -> {after.errors}"
    assert _rows(after) == _rows(before), (
        f"加入不可见记忆改变了可见结果: 前 {_rows(before)} 后 {_rows(after)}"
    )
    assert HIDDEN_ID not in after.ids, f"不可见记忆出现在结果里: {after.ids}"
    # 非空性：恰好等于上限时联合打分必须真的跑了，而它只能在顺序上被看见
    # （回应里没有「联合打分已运行」的正向字段，分数是排名融合分）。
    assert list(off.ids) == list(cjk_vault.CAP_VISIBLE_OFF_ORDER), (
        f"off 下的可见顺序不是节 id 升序: {off.ids}"
    )
    assert list(before.ids) == list(cjk_vault.CAP_VISIBLE_EXPECTED_ORDER), (
        f"上限等于可见节数时联合打分没有生效（顺序与 off 相同或与公式不符）: {before.ids}"
    )


# --------------------------------------------------------------------------- #
# Scenario: 可见节超过上限时跳过
# --------------------------------------------------------------------------- #
def test_a_visible_memory_over_the_cap_skips_joint_scoring(tmp_path: Path) -> None:
    """Requirement: 节数上限按可见节计数
    Scenario: 可见节超过上限时跳过

    GIVEN 同上 vault，上限设为 3，再加入一条 public 记忆（可见节 4）
    WHEN 用同一 CJK 查询调用 memory_search
    THEN errors 含 cjk_short_scoring_skipped:size
    AND 结果的 id、顺序、score 与 off 下相同
    """
    vault = _build(tmp_path / "over", cjk_vault.cap_memories_mixed(4, 1), cap=CAP)
    off = _search(vault, clearance=CLEARANCE, fleet=False, setting="off")
    call = _search(vault, clearance=CLEARANCE, fleet=False)

    assert surface.count_sections(vault) == 4, surface.count_sections(vault)
    assert not call.is_error, f"上限触发后报错: {call.text[:300]!r}"
    assert cjk_env.CODE_SKIPPED_SIZE in call.errors, (
        f"4 可见节、上限 {CAP} 没有触发跳过: {call.errors}"
    )
    assert _rows(call) == _rows(off), f"跳过后的结果与 off 不同: {_rows(call)} / {_rows(off)}"
    assert off.ids, "off 下探针查询没有命中，比较是空的"


# --------------------------------------------------------------------------- #
# Scenario: 默认上限边界
# --------------------------------------------------------------------------- #
def test_the_default_cap_does_not_count_hidden_sections(tmp_path: Path) -> None:
    """Requirement: 节数上限按可见节计数
    Scenario: 默认上限边界 (the hidden rows of the 10,000 boundary)

    GIVEN 未配置上限，设置为 bm25，可见节数 10,000，另有 500 个不可见节
    WHEN 用同一 CJK 查询调用 memory_search
    THEN errors 不含 cjk_short_scoring_skipped:size

    (The 10,001-visible-sections half of the scenario is
    `test_failure_modes.py::test_default_section_cap_is_ten_thousand`.)
    """
    vault = _build(
        tmp_path / "default", cjk_vault.cap_memories_mixed(20, 500, n_hidden=1), cap=None
    )
    call = _search(vault, clearance=CLEARANCE, fleet=False)

    assert surface.count_sections(vault) == 10500, surface.count_sections(vault)
    assert surface.count_notes(vault) == 21, surface.count_notes(vault)
    assert not call.is_error, f"检索报错: {call.text[:300]!r}"
    assert cjk_env.CODE_SKIPPED_SIZE not in call.errors, (
        f"10,000 可见节 + 500 不可见节在默认上限 10,000 下触发了跳过: {call.errors}"
    )
    assert HIDDEN_ID not in call.ids, f"不可见记忆出现在结果里: {call.ids}"

# ruff: noqa: E501
"""Acceptance tests -- Requirement: 不可见行不影响可见行的分数.

Spec (`specs/notes-fts-cjk-ranking/spec.md`, quoted):

    联合打分的语料统计（节数 N、平均长度、df）SHALL 只用当前过滤条件与准入
    （path_admit、变更事件范围、路径前缀、租户、来源、时间）之后留下的节。调用方
    看不到的节 SHALL NOT 改变可见节的分数和相对顺序。

Scenario: 加入受限记忆前后可见分数不变.

The scenario says "加入一条 local-private 记忆…重建索引后再以相同 clearance 调用".
On this ref (and on the 0.8.1 baseline) `memfw index rebuild` does **not** refresh
`.memory-hybrid.sqlite`, so the added memory would never enter the notes index and
the comparison would be vacuous.  The suite therefore builds the two vaults from
scratch and asserts that the private note really is in the second notes index.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import _cjk_env as cjk_env
import _cjk_matrix as cjk_matrix
import _cjk_surface as surface
import _cjk_vault as cjk_vault

QUERY = cjk_vault.ADMISSION_QUERY
PRIVATE_ID = cjk_vault.ADMISSION_PRIVATE.id
CLEARANCE = "public,shared"


def _rows(call: surface.ToolCall) -> list[tuple[str, Any]]:
    """`(id, score)` of every returned row, in order."""
    return [(str(row.get("id")), row.get("score")) for row in call.json().get("results") or []]


def _search(vault: Path, *, setting: str, clearance: str | None, fleet: bool) -> surface.ToolCall:
    return cjk_matrix.search_text(
        vault, QUERY, setting=setting, clearance=clearance, fleet_compat=fleet, limit=10
    )


def _assert_private_row_is_indexed(vault: Path, expected_notes: int) -> None:
    """Non-vacuity: the notes index of this vault really holds the private note."""
    cjk_matrix.assert_trigram_after_search(vault, QUERY, setting="off", clearance=CLEARANCE)
    assert surface.count_notes(vault) == expected_notes, (
        f"notes 索引里的笔记数是 {surface.count_notes(vault)}，应为 {expected_notes}"
    )
    with surface.sqlite_readonly(surface.notes_index(vault)) as connection:
        paths = [row[0] for row in connection.execute("SELECT path FROM notes ORDER BY path")]
    if expected_notes == len(cjk_vault.ADMISSION_VISIBLE) + 1:
        assert f"{PRIVATE_ID}.md" in paths, f"受限记忆没有进 notes 索引: {paths}"


def test_adding_a_private_memory_does_not_change_visible_results(
    admission_vaults: tuple[Path, Path],
) -> None:
    """Requirement: 不可见行不影响可见行的分数
    Scenario: 加入受限记忆前后可见分数不变

    GIVEN 合成 trigram vault，设置为 bm25，以只放行 public/shared 的 clearance 调用
    AND 记下一条 CJK 查询返回的可见记忆 id、顺序和 score
    WHEN 加入一条 local-private 记忆，正文含相同的短词，重建索引后再以相同 clearance 调用
    THEN 可见记忆的 id、顺序和 score 与加入前相同
    """
    visible_vault, private_vault = admission_vaults
    _assert_private_row_is_indexed(visible_vault, len(cjk_vault.ADMISSION_VISIBLE))
    _assert_private_row_is_indexed(private_vault, len(cjk_vault.ADMISSION_VISIBLE) + 1)

    off_visible = _search(visible_vault, setting="off", clearance=CLEARANCE, fleet=False)
    bm25_visible = _search(visible_vault, setting="bm25", clearance=CLEARANCE, fleet=False)
    bm25_private = _search(private_vault, setting="bm25", clearance=CLEARANCE, fleet=False)

    assert bm25_visible.errors == [], f"可见库里联合打分被跳过: {bm25_visible.errors}"
    assert bm25_private.errors == [], f"加入受限记忆后联合打分被跳过: {bm25_private.errors}"
    assert _rows(bm25_visible) != _rows(off_visible), (
        f"bm25 与 off 的可见结果相同，联合打分没有生效: {_rows(bm25_visible)}"
    )
    assert _rows(bm25_private) == _rows(bm25_visible), (
        f"加入不可见记忆改变了可见结果: 前 {_rows(bm25_visible)} 后 {_rows(bm25_private)}"
    )
    assert PRIVATE_ID not in bm25_private.ids, f"受限记忆出现在结果里: {bm25_private.ids}"


def test_fleet_mode_private_memory_does_not_change_visible_results(
    admission_vaults: tuple[Path, Path],
) -> None:
    """Requirement: 不可见行不影响可见行的分数
    Scenario: 加入受限记忆前后可见分数不变 (Fleet 兼容模式)

    r2 裁定: bm25 下每次联合打分都套准入（tenant、source、history/as_of、事件范围、
    clearance）.
    """
    visible_vault, private_vault = admission_vaults
    _assert_private_row_is_indexed(visible_vault, len(cjk_vault.ADMISSION_VISIBLE))
    _assert_private_row_is_indexed(private_vault, len(cjk_vault.ADMISSION_VISIBLE) + 1)

    off_visible = _search(visible_vault, setting="off", clearance=None, fleet=True)
    bm25_visible = _search(visible_vault, setting="bm25", clearance=None, fleet=True)
    bm25_private = _search(private_vault, setting="bm25", clearance=None, fleet=True)

    assert bm25_visible.errors == [], f"Fleet 可见库联合打分被跳过: {bm25_visible.errors}"
    assert bm25_private.errors == [], f"Fleet 加入受限记忆后联合打分被跳过: {bm25_private.errors}"
    assert _rows(bm25_visible) != _rows(off_visible), "Fleet 模式下 bm25 与 off 相同，开关没有生效"
    assert _rows(bm25_private) == _rows(bm25_visible), (
        f"Fleet 模式加入不可见记忆改变了可见结果: 前 {_rows(bm25_visible)} 后 {_rows(bm25_private)}"
    )
    assert PRIVATE_ID not in bm25_private.ids, f"受限记忆出现在 Fleet 结果里: {bm25_private.ids}"


def test_off_mode_visible_ids_survive_a_private_memory(
    admission_vaults: tuple[Path, Path],
) -> None:
    """Requirement: 不可见行不影响可见行的分数 (the off path, outside its scope)

    The requirement scopes "an invisible row SHALL NOT change the visible score"
    to the joint scoring (bm25).  On the off path the rank-based `score` of the
    visible rows shifts by one position when an invisible row is ranked above
    them, because the original path filters after ranking.  That shift was
    measured to be byte-identical on the 0.8.1 baseline, so it is pre-existing
    and not part of this change; it is reported as a Minor finding.

    This test therefore pins only what must hold on the off path: the visible
    ids and their order are unchanged, and the private memory never appears.
    """
    visible_vault, private_vault = admission_vaults
    off_visible = _search(visible_vault, setting="off", clearance=CLEARANCE, fleet=False)
    off_private = _search(private_vault, setting="off", clearance=CLEARANCE, fleet=False)
    before = [row[0] for row in _rows(off_visible)]
    after = [row[0] for row in _rows(off_private)]
    assert before, "off 下探针查询没有命中任何可见记忆"
    assert after == before, (
        f"off 下加入受限记忆改变了可见结果的 id 与顺序: 前 {before} 后 {after}"
    )
    assert PRIVATE_ID not in off_private.ids, f"受限记忆出现在结果里: {off_private.ids}"


def test_the_private_memory_is_visible_without_a_clearance(
    admission_vaults: tuple[Path, Path],
) -> None:
    """Requirement: 不可见行不影响可见行的分数 (fixture sanity)

    Without a clearance the private memory *is* returned, so the two tests above
    really do compare a filtered answer against an unfiltered one.
    """
    _, private_vault = admission_vaults
    call = _search(private_vault, setting="bm25", clearance=None, fleet=False)
    assert PRIVATE_ID in call.ids, f"没有 clearance 时受限记忆应当可见: {call.ids}"


def test_statistics_ignore_memories_the_caller_cannot_see(
    stats_vaults: tuple[Path, Path],
) -> None:
    """Requirement: 不可见行不影响可见行的分数
    Scenario: 加入受限记忆前后可见分数不变 (the corpus statistics themselves)

    The vault is built so that counting the invisible memory in N / avgdl would
    flip the visible order.  The admitted statistics give (rounded):
      N = 3, avgdl = (71 + 911 + 251) / 3 = 411
      df(备份) = 2, df(迁移) = 1
      idf(备份) = ln(1 + (3 - 2 + 0.5) / 2.5) = 0.470004
      idf(迁移) = ln(1 + (3 - 1 + 0.5) / 1.5) = 0.980829
      st-a: dl 71,  tf(备份) 2, norm 0.455474 -> 0.842206
      st-b: dl 911, tf(迁移) 2, norm 2.294891 -> 1.004833
      st-c: dl 251, tf(备份) 1, norm 0.849635 -> 0.559034
    so the order is st-b, st-a, st-c.  With the private memory counted
    (N = 4, avgdl = (71 + 911 + 251 + 74) / 4 = 326.75, df(备份) = 2,
    df(迁移) = 2, both idf = ln 2 = 0.693147) the same rows score
      st-a 1.222106, st-priv 1.014224, st-c 0.765695, st-b 0.634271,
    i.e. the visible order would flip to st-a, st-c, st-b.  The last assertion
    of this test pins that flip, so "the hidden row is not counted" cannot pass
    vacuously.
    """
    visible_vault, private_vault = stats_vaults
    query = cjk_vault.STATS_QUERY
    private_id = cjk_vault.STATS_PRIVATE_MEMORY.id
    cjk_matrix.assert_trigram_after_search(
        visible_vault, query, setting="off", clearance=CLEARANCE
    )
    cjk_matrix.assert_trigram_after_search(
        private_vault, query, setting="off", clearance=CLEARANCE
    )
    assert surface.count_notes(visible_vault) == len(cjk_vault.STATS_VISIBLE_MEMORIES)
    assert surface.count_notes(private_vault) == len(cjk_vault.STATS_VISIBLE_MEMORIES) + 1
    with surface.sqlite_readonly(surface.notes_index(private_vault)) as connection:
        paths = [row[0] for row in connection.execute("SELECT path FROM notes ORDER BY path")]
    assert f"{private_id}.md" in paths, f"受限记忆没有进 notes 索引: {paths}"

    off_visible = cjk_matrix.search_text(
        visible_vault, query, setting="off", limit=10, clearance=CLEARANCE
    )
    bm25_visible = cjk_matrix.search_text(
        visible_vault, query, setting="bm25", limit=10, clearance=CLEARANCE
    )
    bm25_private = cjk_matrix.search_text(
        private_vault, query, setting="bm25", limit=10, clearance=CLEARANCE
    )
    plain = cjk_matrix.search_text(
        private_vault, query, setting="bm25", limit=10, clearance=None
    )

    assert bm25_visible.errors == [], f"可见库里联合打分被跳过: {bm25_visible.errors}"
    assert bm25_private.errors == [], f"加入受限记忆后联合打分被跳过: {bm25_private.errors}"
    assert list(off_visible.ids) == list(cjk_vault.STATS_OFF_ORDER), (
        f"off 下的顺序变了: {off_visible.ids}"
    )
    assert list(bm25_visible.ids) == list(cjk_vault.STATS_EXPECTED_ORDER), (
        f"可见库的顺序与规格公式不符: 期望 {list(cjk_vault.STATS_EXPECTED_ORDER)} "
        f"实际 {bm25_visible.ids}"
    )
    assert _rows(bm25_private) == _rows(bm25_visible), (
        f"加入不可见记忆改变了可见结果: 前 {_rows(bm25_visible)} 后 {_rows(bm25_private)}"
    )
    assert private_id not in bm25_private.ids, f"受限记忆出现在结果里: {bm25_private.ids}"
    assert private_id in plain.ids, f"没有 clearance 时受限记忆应当可见: {plain.ids}"
    visible_in_plain = [memory_id for memory_id in plain.ids if memory_id != private_id]
    assert visible_in_plain != list(bm25_visible.ids), (
        f"受限记忆可见时可见顺序没有变化（{visible_in_plain}），"
        f"这条测试无法区分「没计入统计」与「计入也不影响」"
    )

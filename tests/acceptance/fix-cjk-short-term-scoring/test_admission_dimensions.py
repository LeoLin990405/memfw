# ruff: noqa: E501
"""Acceptance tests -- Requirement: 不可见行不影响可见行的分数
(the Scenario Outline's admission dimensions) + 「准入不改变不走联合打分的查询」.

Spec (`specs/notes-fts-cjk-ranking/spec.md`, quoted):

    设置为 bm25 时，每次联合打分 SHALL 对候选节套用准入，准入范围是：租户（tenant）、
    来源（allowed sources）、历史与时间点（history / as_of，含被取代记忆）、变更事件
    范围、clearance（原生模式下的隐私准入；Fleet 模式已有 path_admit 时沿用它，不重复
    套）。联合打分的候选、语料统计（节数 N、平均长度、df）SHALL 只用当前过滤条件与上述
    准入之后留下的可见节。调用方看不到的节 SHALL NOT 改变可见节的分数和相对顺序。

    该准入 SHALL 只作用于联合打分；不走联合打分的查询（off、非 CJK 查询、跳过联合打分
    的查询）SHALL NOT 因准入而改变结果。

Scenario Outline「每个准入维度都不影响可见分数」rows covered here: tenant, history,
as_of.  The `source` and `clearance` rows are covered by `test_admission.py` and
`test_admission_cache.py`; the `事件范围` row cannot be built from the public surface
(`scope` / `include_change_events` do not filter by event id and `search_scope` is an
enum) -- README "未决问题" and the report's QUESTION.

Every dimension reuses the statistics fixture of `_cjk_vault`: its hidden row (one
迁移 in a 60-character body) flips the visible order when it is counted in
N / avgdl / df, so "the hidden row is not counted" cannot pass vacuously.  Each test
has a control arm in which the very same row *is* admitted.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import _cjk_env as cjk_env
import _cjk_matrix as cjk_matrix
import _cjk_surface as surface
import _cjk_vault as cjk_vault
import pytest

QUERY = cjk_vault.STATS_QUERY
#: The order the spec formula gives for the three visible rows alone.
EXPECTED = cjk_vault.STATS_EXPECTED_ORDER
#: The hidden row of every dimension (a fresh id, the statistics fixture's shape).
HIDDEN_ID = "st-hid"
CLEARANCE_PUBLIC_SHARED = "public,shared"
#: A pure-English query: no CJK short term, so the joint path is never taken.
ENGLISH_QUERY = "scheduler"


def _hidden(
    *,
    extra_frontmatter: tuple[str, ...] = (),
    created_at: str = cjk_vault.NOW,
) -> cjk_vault.Memory:
    """The statistics fixture's hidden row, public, under a fresh id."""
    base = cjk_vault.STATS_PRIVATE_MEMORY
    memory = cjk_vault.Memory(
        HIDDEN_ID,
        f"合成记忆 {HIDDEN_ID}",
        base.body,
        privacy="public",
        source=base.source,
        created_at=created_at,
        recorded_at=created_at,
        extra_frontmatter=extra_frontmatter,
    )
    assert len(memory.body) == 60 and memory.body.count("迁移") == 1, (
        f"隐藏行的形状变了（正文 {len(memory.body)} 字、{memory.body.count('迁移')} 次迁移），"
        f"「计入统计会翻转可见顺序」的推导不再成立"
    )
    return memory


def _visible(*, extra_frontmatter: tuple[str, ...] = ()) -> list[cjk_vault.Memory]:
    return [
        replace(memory, extra_frontmatter=extra_frontmatter)
        for memory in cjk_vault.STATS_VISIBLE_MEMORIES
    ]


def _build(root: Path, name: str, memories: list[cjk_vault.Memory]) -> Path:
    """A vault with `cjk_short_scoring: "bm25"` and aged memory files."""
    env = cjk_env.child_env(cjk_env.fake_home(root))
    vault = cjk_vault.build_vault(root / name, memories, env=env)
    cjk_vault.age_memory_mtimes(vault)
    cjk_vault.set_setting(vault, '"bm25"')
    return vault


def _call(
    vault: Path,
    *,
    tenant: str | None = None,
    clearance: str | None = None,
    as_of: str | None = None,
) -> surface.ToolCall:
    """One `memory_search` on a vault whose vault.yaml already says bm25."""
    arguments: dict[str, Any] = {"query": QUERY, "limit": 10, "mode": "hybrid"}
    if as_of is not None:
        arguments["as_of"] = as_of
    instance = surface.gateway(vault, clearance=clearance, tenant=tenant)
    return surface.call_tool(instance, "memory_search", arguments)


def _rows(call: surface.ToolCall) -> list[tuple[str, Any]]:
    return [(str(row.get("id")), row.get("score")) for row in call.json().get("results") or []]


def _assert_joint_scoring_ran(call: surface.ToolCall, what: str) -> None:
    """The answer is a joint-scored one, not a degraded fallback."""
    codes = [code for code in call.errors if code.startswith("cjk_short_scoring")]
    assert not codes, f"{what}: 联合打分被跳过或失败: {codes}"
    unavailable = [item for item in call.errors if "unavailable" in item]
    assert not unavailable, f"{what}: 检索路径降级，联合打分没有真正运行: {unavailable}"
    source_errors = [reason for reason in call.reasons if reason.startswith("source_error")]
    assert not source_errors, f"{what}: retrieval_health 报了 {source_errors}"
    scores = call.scores
    assert scores and all(score > 0.0 for score in scores), (
        f"{what}: 分数不是联合打分的结果（{scores}），联合打分没有真正运行"
    )


def _assert_dimension(
    before: surface.ToolCall,
    after: surface.ToolCall,
    control: surface.ToolCall,
    *,
    what: str,
) -> None:
    """The visible rows are untouched by the hidden one, and the control bites."""
    for label, call in (("加入前", before), ("加入后", after), ("对照", control)):
        assert not call.is_error, f"{what} {label}: {call.text[:300]!r}"
    _assert_joint_scoring_ran(before, f"{what} 加入前")
    _assert_joint_scoring_ran(after, f"{what} 加入后")
    assert list(before.ids) == list(EXPECTED), (
        f"{what}: 加入前的可见顺序与规格公式不符: {before.ids}，期望 {list(EXPECTED)}"
    )
    assert _rows(after) == _rows(before), (
        f"{what}: 加入不可见记忆改变了可见结果: 前 {_rows(before)} 后 {_rows(after)}"
    )
    assert HIDDEN_ID not in after.ids, f"{what}: 不可见记忆出现在结果里: {after.ids}"

    _assert_joint_scoring_ran(control, f"{what} 对照")
    assert HIDDEN_ID in control.ids, f"{what} 对照: 同一条记忆应当可见: {control.ids}"
    visible_in_control = [memory_id for memory_id in control.ids if memory_id != HIDDEN_ID]
    assert visible_in_control != list(EXPECTED), (
        f"{what} 对照: 隐藏行可见时可见顺序没有变化（{visible_in_control}），"
        f"本测试无法区分「没计入统计」与「计入也不影响」"
    )
    assert control.ids.index("st-a") < control.ids.index("st-b"), (
        f"{what} 对照: 隐藏行可见时 st-a 应排在 st-b 之前（统计被它改变）: {control.ids}"
    )


def _indexed_paths(vault: Path) -> list[str]:
    with surface.sqlite_readonly(surface.notes_index(vault)) as connection:
        return [row[0] for row in connection.execute("SELECT path FROM notes ORDER BY path")]


# --------------------------------------------------------------------------- #
# Scenario Outline: 每个准入维度都不影响可见分数 -- tenant
# --------------------------------------------------------------------------- #
def test_a_memory_of_another_tenant_does_not_change_the_visible_scores(tmp_path: Path) -> None:
    """Requirement: 不可见行不影响可见行的分数
    Scenario Outline: 每个准入维度都不影响可见分数 (tenant)

    GIVEN 合成 trigram vault，设置为 bm25，以 tenant=t-alpha 调用，记下一条 CJK 查询的
         可见记忆 id、顺序和 score
    WHEN 加入一条 tenant=t-beta 的记忆，正文含相同的 CJK 短词，重建索引后以相同条件再调用
    THEN 可见记忆的 id、顺序和 score 与加入前相同，且新记忆不出现在结果中
    """
    visible = _visible(extra_frontmatter=("tenant: t-alpha",))
    plain_vault = _build(tmp_path, "tenant-plain", visible)
    hidden_vault = _build(
        tmp_path, "tenant-hidden", visible + [_hidden(extra_frontmatter=("tenant: t-beta",))]
    )
    control_vault = _build(
        tmp_path, "tenant-control", visible + [_hidden(extra_frontmatter=("tenant: t-alpha",))]
    )

    before = _call(plain_vault, tenant="t-alpha")
    after = _call(hidden_vault, tenant="t-alpha")
    control = _call(control_vault, tenant="t-alpha")
    _assert_dimension(before, after, control, what="tenant")

    # The tenant really is what hides the row: the other tenant sees only it.
    other = _call(hidden_vault, tenant="t-beta")
    assert list(other.ids) == [HIDDEN_ID], f"tenant=t-beta 应当只看到那一条记忆: {other.ids}"


# --------------------------------------------------------------------------- #
# Scenario Outline: 每个准入维度都不影响可见分数 -- history
# --------------------------------------------------------------------------- #
def test_a_superseded_memory_does_not_change_the_visible_scores(tmp_path: Path) -> None:
    """Requirement: 不可见行不影响可见行的分数
    Scenario Outline: 每个准入维度都不影响可见分数 (history)

    GIVEN 合成 trigram vault，设置为 bm25，以默认 history（不含被取代）调用，记下一条
         CJK 查询的可见记忆 id、顺序和 score
    WHEN 加入一条被新记忆取代（superseded）的旧记忆，正文含相同的 CJK 短词，重建索引后
         以相同条件再调用
    THEN 可见记忆的 id、顺序和 score 与加入前相同，且新记忆不出现在结果中
    """
    visible = _visible()
    plain_vault = _build(tmp_path, "history-plain", visible)
    hidden_vault = _build(
        tmp_path, "history-hidden", visible + [_hidden(extra_frontmatter=("superseded_by: st-a",))]
    )
    control_vault = _build(tmp_path, "history-control", visible + [_hidden()])

    before = _call(plain_vault)
    after = _call(hidden_vault)
    control = _call(control_vault)
    _assert_dimension(before, after, control, what="history")

    # Whether the superseded row reaches the notes index at all is a property of
    # the projection, not of this change; either way the visible rows must be
    # untouched, and the assertion above holds in both cases.
    indexed = f"{HIDDEN_ID}.md" in _indexed_paths(hidden_vault)
    assert surface.count_notes(hidden_vault) == len(visible) + (1 if indexed else 0), (
        f"notes 索引里的笔记数与预期不符: {surface.count_notes(hidden_vault)}"
        f"（被取代行是否进索引: {indexed}）"
    )


# --------------------------------------------------------------------------- #
# Scenario Outline: 每个准入维度都不影响可见分数 -- as_of
# --------------------------------------------------------------------------- #
def test_a_memory_created_after_as_of_does_not_change_the_visible_scores(tmp_path: Path) -> None:
    """Requirement: 不可见行不影响可见行的分数
    Scenario Outline: 每个准入维度都不影响可见分数 (as_of)

    GIVEN 合成 trigram vault，设置为 bm25，以 as_of 早于新记忆创建时间调用，记下一条
         CJK 查询的可见记忆 id、顺序和 score
    WHEN 加入一条 as_of 之后创建的记忆，正文含相同的 CJK 短词，重建索引后以相同条件再调用
    THEN 可见记忆的 id、顺序和 score 与加入前相同，且新记忆不出现在结果中

    `as_of` is not in the tool schema but the retriever honours it (the command line
    documents `--as-of`); ASSUMPTION A8, the same as `test_admission_cache.py`.
    """
    visible = _visible()
    late = _hidden(created_at="2026-06-01T00:00:00.000000Z")
    plain_vault = _build(tmp_path, "as-of-plain", visible)
    hidden_vault = _build(tmp_path, "as-of-hidden", visible + [late])

    before = _call(plain_vault, as_of="2026-03-01T00:00:00Z")
    after = _call(hidden_vault, as_of="2026-03-01T00:00:00Z")
    control = _call(hidden_vault, as_of="2026-12-01T00:00:00Z")
    _assert_dimension(before, after, control, what="as_of")


# --------------------------------------------------------------------------- #
# Scenario: 准入不改变不走联合打分的查询
# --------------------------------------------------------------------------- #
def test_admission_does_not_change_a_query_that_never_takes_the_joint_path(
    admission_vaults: tuple[Path, Path],
) -> None:
    """Requirement: 不可见行不影响可见行的分数
    Scenario: 准入不改变不走联合打分的查询

    GIVEN 原生模式、clearance=public,shared，合成 trigram vault 含 local-private 记忆
    WHEN 用纯英文查询分别在 off 与 bm25 下调用 memory_search
    THEN 两个响应逐字节相同
    """
    visible_vault, private_vault = admission_vaults
    cjk_matrix.assert_trigram_after_search(
        private_vault, cjk_vault.ADMISSION_QUERY, setting="off", clearance=CLEARANCE_PUBLIC_SHARED
    )
    cjk_matrix.assert_trigram_after_search(
        visible_vault, cjk_vault.ADMISSION_QUERY, setting="off", clearance=CLEARANCE_PUBLIC_SHARED
    )
    private_id = cjk_vault.ADMISSION_PRIVATE.id

    off = cjk_matrix.search_text(
        private_vault, ENGLISH_QUERY, setting="off", clearance=CLEARANCE_PUBLIC_SHARED
    )
    on = cjk_matrix.search_text(
        private_vault, ENGLISH_QUERY, setting="bm25", clearance=CLEARANCE_PUBLIC_SHARED
    )
    assert not off.is_error and not on.is_error, (
        f"英文查询报错: {off.text[:200]!r} / {on.text[:200]!r}"
    )
    assert off.text == on.text, (
        f"纯英文查询在 bm25 下与 off 不逐字节相同: off ids={off.ids} bm25 ids={on.ids}"
    )
    assert on.ids, "英文查询没有命中任何可见记忆，「不变」是空比较"
    assert private_id not in on.ids, f"受限记忆出现在结果里: {on.ids}"

    # The private memory really is in this vault and really is hidden by clearance.
    without_clearance = cjk_matrix.search_text(
        private_vault, cjk_vault.ADMISSION_QUERY, setting="bm25", clearance=None
    )
    assert private_id in without_clearance.ids, (
        f"没有 clearance 时受限记忆应当可见: {without_clearance.ids}"
    )

    # The admission did not change the answer of a query that never takes the
    # joint path: the same query on the vault without the private memory answers
    # with the same rows.
    on_visible = cjk_matrix.search_text(
        visible_vault, ENGLISH_QUERY, setting="bm25", clearance=CLEARANCE_PUBLIC_SHARED
    )
    assert _rows(on_visible) == _rows(on), (
        f"加入不可见记忆改变了不走联合打分的查询: 前 {_rows(on_visible)} 后 {_rows(on)}"
    )

    # 非空性：同一台 vault 上的 CJK 查询确实走联合打分（开关是活的）。
    cjk_off = cjk_matrix.search_text(
        private_vault, cjk_vault.ADMISSION_QUERY, setting="off", clearance=CLEARANCE_PUBLIC_SHARED
    )
    cjk_on = cjk_matrix.search_text(
        private_vault, cjk_vault.ADMISSION_QUERY, setting="bm25", clearance=CLEARANCE_PUBLIC_SHARED
    )
    assert cjk_off.text != cjk_on.text, (
        f"同一台 vault 上的 CJK 查询在 bm25 下没有变化（{cjk_on.ids}），开关可能没接上"
    )


# --------------------------------------------------------------------------- #
# Scenario Outline: 事件范围（公开入口构造不出，按裁定标注后跳过）
# --------------------------------------------------------------------------- #
@pytest.mark.skip(
    reason=(
        "Q16（design「minimax r3 验收 REJECT 的裁定」）：变更事件范围这一维无法从公开入口"
        "构造（scope / include_change_events 不按事件 id 过滤，search_scope 是枚举），"
        "由开发单测覆盖。"
    )
)
def test_a_memory_of_another_change_event_does_not_change_the_visible_scores(
    tmp_path: Path,
) -> None:
    """Requirement: 不可见行不影响可见行的分数
    Scenario Outline: 每个准入维度都不影响可见分数 (事件范围)

    GIVEN 合成 trigram vault，设置为 bm25，限定变更事件范围 E1 调用，记下一条 CJK
         查询的可见记忆 id、顺序和 score
    WHEN 加入一条只属于事件 E2 的记忆，正文含相同的 CJK 短词，刷新 notes 索引后以相同条件再调用
    THEN 可见记忆的 id、顺序和 score 与加入前相同，且新记忆不出现在结果中

    Skipped on purpose: measured on both refs, `memory_search` has no public way
    to limit the change-event range -- `scope` / `include_change_events` do not
    filter by event id and `search_scope` is an enum (an event id answers
    `invalid_scope`), and a `change_event:` frontmatter key does not change
    visibility.  The other five dimensions (tenant, source, history, as_of,
    clearance) each have a test with a control arm.
    """
    raise AssertionError("此测试按 Q16 标注跳过；若它被执行，说明 skip 标记被移除了")

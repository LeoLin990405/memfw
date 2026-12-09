# ruff: noqa: E501
"""Acceptance tests -- Requirement: 联合打分失败时退回原排序, and the r2 codes.

Spec (`specs/notes-fts-cjk-ranking/spec.md`, quoted):

    联合打分在 SQLite 层出错时，memfw SHALL 返回原路径（off）的结果，并在响应 errors
    中加入固定码 cjk_short_scoring_failed，SHALL NOT 把异常抛给调用方。

Scenario: 注入 SQL 错误.

Supplementary, from design "同源审计 #1 裁定" / "r2 交付裁定" and
`docs/cjk-short-term-scoring.md`: `cjk_short_scoring_skipped:size` (section cap,
default 10000, ceiling 50000) and `cjk_short_scoring_skipped:admission`.

Fault injection is limited to what tasks.md T1 allows: monkeypatching the
`sqlite3` connection (see `_cjk_surface.ASSUMPTION A1/A2`).  Every test asserts
that the injection really fired.

r4 revision (design「同源复审 #3 裁定」3) splits the two admission failures: a
single memory that cannot be read is **not** admitted, is **not** counted in the
statistics, is **not** reported with `cjk_short_scoring_skipped:admission` and
does **not** skip the joint scoring; only an admission evaluation that raises as
a whole falls back and records the code.  The single-memory case is built from
public entries only (file permissions / unparseable content), so it needs no hook.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import _cjk_env as cjk_env
import _cjk_matrix as cjk_matrix
import _cjk_surface as surface
import _cjk_vault as cjk_vault
import pytest

QUERY = cjk_vault.SPEC_QUERY
CLEARANCE = "public,shared"

#: A query whose terms are CJK short terms only: the candidate statement of the
#: joint scoring then has no `sections_fts` branch at all (README §5.2).
SHORT_ONLY_QUERY = "备份"

#: A query the note-keywords rewriter changes: 「如何」 is a stop word, so the
#: rewritten shadow text (「备份迁移」) has one short term fewer than the primary
#: text (「如何备份迁移?」): 2 short terms against 3, i.e. 6 `instr(` against 9 in
#: the joint candidate statement (three fields per term).  README §5.3.
SHADOW_QUERY = "如何备份迁移?"
SHADOW_INSTR_COUNT = 6


def _rows(call: surface.ToolCall) -> list[tuple[str, Any]]:
    return [(str(row.get("id")), row.get("score")) for row in call.json().get("results") or []]


def _bm25_call(
    vault: Path,
    *,
    clearance: str | None = None,
    limit: int = 10,
    query: str = QUERY,
) -> surface.ToolCall:
    with cjk_env.setting_env(**{cjk_env.SETTING_ENV: "bm25"}):
        instance = surface.gateway(vault, clearance=clearance)
        return surface.call_tool(
            instance, "memory_search", {"query": query, "limit": limit, "mode": "hybrid"}
        )


def _assert_documented_fallback(call: surface.ToolCall, off: surface.ToolCall, what: str) -> None:
    assert not call.is_error, f"{what}：异常被抛给了调用方: {call.text[:300]!r}"
    assert cjk_env.CODE_FAILED in call.errors, f"{what}：errors 里没有固定码: {call.errors}"
    assert _rows(call) == _rows(off), f"{what}：退回的结果与 off 不同: {_rows(call)} / {_rows(off)}"
    # Scenario「注入 SQL 错误」also requires the health half: 0.8.2 classifies
    # `cjk_short_scoring_failed` as `source_error:unknown` (spec + r3 裁定 2).
    assert "source_error:unknown" in call.reasons, (
        f"{what}：retrieval_health 没有把联合打分失败归为 source_error:unknown: {call.reasons}"
    )


# --------------------------------------------------------------------------- #
# Scenario: 注入 SQL 错误
# --------------------------------------------------------------------------- #
def test_sqlite_error_falls_back_to_the_original_order(golden_vault: Path) -> None:
    """Requirement: 联合打分失败时退回原排序
    Scenario: 注入 SQL 错误

    GIVEN 设置为 bm25，测试钩子让联合打分的查询抛出 sqlite3.OperationalError
    WHEN 用含 CJK 短词的查询调用 memory_search
    THEN 结果与 off 下相同
    AND errors 含 cjk_short_scoring_failed
    """
    off = cjk_matrix.search_text(golden_vault, QUERY, setting="off")
    with surface.sqlite_fault(surface.joint_candidate_predicate) as fired:
        call = _bm25_call(golden_vault)
    assert fired, "注入没有生效：没有拦截到联合打分的候选查询"
    assert not call.is_error, f"异常被抛给了调用方: {call.text[:300]!r}"
    assert cjk_env.CODE_FAILED in call.errors, f"errors 里没有固定码: {call.errors}"
    assert _rows(call) == _rows(off), f"退回的结果与 off 不同: {_rows(call)} / {_rows(off)}"
    assert "source_error:unknown" in call.reasons, (
        f"retrieval_health 没有把联合打分失败归为 source_error:unknown: {call.reasons}"
    )


def test_off_is_unaffected_by_the_joint_sql_fault(golden_vault: Path) -> None:
    """Requirement: 联合打分失败时退回原排序 (guard: the injection only hits the joint path)

    With the setting off the joint candidate query is never executed, so the
    same injection must not fire and must not change the answer.
    """
    plain = cjk_matrix.search_text(golden_vault, QUERY, setting="off")
    with surface.sqlite_fault(surface.joint_candidate_predicate) as fired:
        off = cjk_matrix.search_text(golden_vault, QUERY, setting="off")
    assert fired == [], f"off 状态下也执行了联合打分语句: {fired[:2]}"
    assert cjk_env.CODE_FAILED not in off.errors
    assert off.text == plain.text


def test_sqlite_error_on_a_short_only_query_falls_back_to_the_original_order(
    golden_vault: Path,
) -> None:
    """Requirement: 联合打分失败时退回原排序
    Scenario: 注入 SQL 错误 (the short-terms-only shape of the candidate query)

    GIVEN 设置为 bm25，测试钩子让联合打分的查询抛出 sqlite3.OperationalError
    WHEN 用**只含 CJK 短词**的查询调用 memory_search
    THEN 结果与 off 下相同
    AND errors 含 cjk_short_scoring_failed

    The candidate statement has two shapes: with long terms it also asks
    sections_fts for them, with short terms only it does not.  The
    short-terms-only shape is the case this change exists for, so the fallback
    is pinned on it as well (README §5.2).
    """
    off = cjk_matrix.search_text(golden_vault, SHORT_ONLY_QUERY, setting="off")
    assert off.ids, f"短词查询在 off 下没有命中，无法比较: {off.ids}"
    with surface.sqlite_fault(surface.joint_candidate_predicate) as fired:
        call = _bm25_call(golden_vault, query=SHORT_ONLY_QUERY)
    assert fired, "注入没有生效：没有拦截到短词查询的联合打分候选查询"
    _assert_documented_fallback(call, off, "短词-only 候选查询失败")


def test_sqlite_error_in_the_corpus_statistics_falls_back_to_the_original_order(
    golden_vault: Path,
) -> None:
    """Requirement: 联合打分失败时退回原排序
    Scenario: 注入 SQL 错误 (the corpus statistics statement: N and avgdl)

    docs: "If the scoring fails in SQLite, the original order is returned and
    errors carries cjk_short_scoring_failed."  The statistics statement is part
    of the scoring, so a failure there must fall back the same way.
    """
    off = cjk_matrix.search_text(golden_vault, QUERY, setting="off")
    with surface.sqlite_fault(surface.joint_statistics_predicate) as fired:
        call = _bm25_call(golden_vault)
    assert fired, "注入没有生效：没有拦截到联合打分的语料统计查询"
    _assert_documented_fallback(call, off, "语料统计查询失败")


def test_sqlite_error_in_the_section_count_falls_back_to_the_original_order(
    golden_vault: Path,
) -> None:
    """Requirement: 联合打分失败时退回原排序
    Scenario: 注入 SQL 错误 (the section count the size cap is decided on)
    """
    off = cjk_matrix.search_text(golden_vault, QUERY, setting="off")
    with surface.sqlite_fault(surface.joint_section_count_predicate) as fired:
        call = _bm25_call(golden_vault)
    assert fired, "注入没有生效：没有拦截到联合打分的节数查询"
    _assert_documented_fallback(call, off, "节数查询失败")


def test_off_never_runs_any_joint_statement(golden_vault: Path) -> None:
    """Requirement: 联合打分失败时退回原排序 (guard: the predicates stay off the off path)

    None of the three joint predicates may match a statement of the off path --
    neither for the mixed query nor for the short-terms-only query -- and the off
    answer must stay byte-identical while they are armed.
    """
    predicates = (
        surface.joint_candidate_predicate,
        surface.joint_statistics_predicate,
        surface.joint_section_count_predicate,
    )
    for query in (QUERY, SHORT_ONLY_QUERY):
        plain = cjk_matrix.search_text(golden_vault, query, setting="off")
        for predicate in predicates:
            with surface.sqlite_fault(predicate) as fired:
                off = cjk_matrix.search_text(golden_vault, query, setting="off")
            assert fired == [], (
                f"off 状态下也执行了联合打分语句 ({predicate.__name__}, {query!r}): {fired[:2]}"
            )
            assert cjk_env.CODE_FAILED not in off.errors
            assert off.text == plain.text


def test_shadow_failure_does_not_mark_the_primary_query(
    golden_vault: Path, monkeypatch
) -> None:
    """Requirement: 联合打分失败时退回原排序
    Scenario: 注入 SQL 错误（只命中 note-keywords shadow 的那一次）

    design「同源审计 #1 裁定」Minor 3 与 docs：「A failure in the note-keywords
    shadow query is logged for the shadow only and never marks the primary
    query.」

    GIVEN MEMFW_NOTE_KEYWORDS=shadow，设置 bm25，trigram 索引
    WHEN 注入的 SQL 错误只命中 shadow 的联合候选语句
    THEN 主查询的 errors 里没有 cjk_short_scoring_failed
    AND 主查询的回应与未注入时相同
    """
    monkeypatch.setenv("MEMFW_NOTE_KEYWORDS", "shadow")
    healthy = _bm25_call(golden_vault, query=SHADOW_QUERY)
    assert healthy.ids, f"{SHADOW_QUERY!r} 没有命中任何记忆，无法验证: {healthy.text[:200]!r}"
    predicate = surface.shadow_only_predicate(SHADOW_INSTR_COUNT)
    with surface.sqlite_fault(predicate) as fired:
        call = _bm25_call(golden_vault, query=SHADOW_QUERY)
    assert fired, "注入没有生效：没有命中 shadow 的联合候选语句"
    assert len(fired) == 1, f"判别式命中了 {len(fired)} 条语句，应只命中 shadow 那一条: {fired[:2]}"
    assert not call.is_error, f"异常被抛给了调用方: {call.text[:300]!r}"
    assert cjk_env.CODE_FAILED not in call.errors, (
        f"shadow 查询失败给主查询打了 {cjk_env.CODE_FAILED}: {call.errors}"
    )
    assert call.ids == healthy.ids, f"shadow 失败改变了主查询的结果: {call.ids} / {healthy.ids}"
    assert call.text == healthy.text, "shadow 失败改变了主查询回应的字节"


# --------------------------------------------------------------------------- #
# cjk_short_scoring_skipped:admission
# --------------------------------------------------------------------------- #
def test_admission_failure_falls_back_with_the_code(golden_vault: Path) -> None:
    """Requirement: 联合打分失败时退回原排序 (r2 裁定 4: skipped:admission)

    docs: "If the caller's admission cannot be evaluated (it raises), the joint
    scoring is not attempted: the original order is returned and errors carries
    cjk_short_scoring_skipped:admission."

    The hook is the notes-index admission-id helper (ASSUMPTION A2).
    """
    off = cjk_matrix.search_text(golden_vault, QUERY, setting="off", clearance=CLEARANCE)
    with surface.admission_fault():
        call = _bm25_call(golden_vault, clearance=CLEARANCE)
    assert not call.is_error, f"准入失败被抛给了调用方: {call.text[:300]!r}"
    assert cjk_env.CODE_SKIPPED_ADMISSION in call.errors, f"errors 里没有固定码: {call.errors}"
    assert _rows(call) == _rows(off), f"退回的结果与 off 不同: {_rows(call)} / {_rows(off)}"


def test_admission_failure_never_leaks_a_private_row(
    admission_vaults: tuple[Path, Path],
) -> None:
    """Requirement: 联合打分失败时退回原排序 (skipped:admission must stay fail-closed)

    Even when the joint admission cannot be evaluated, a memory the caller may
    not see must not appear in the answer.
    """
    _, private_vault = admission_vaults
    off = cjk_matrix.search_text(
        private_vault, QUERY, setting="off", clearance=CLEARANCE
    )
    with surface.admission_fault():
        call = _bm25_call(private_vault, clearance=CLEARANCE)
    assert not call.is_error, f"准入失败被抛给了调用方: {call.text[:300]!r}"
    assert cjk_vault.ADMISSION_PRIVATE.id not in call.ids, (
        f"受限记忆出现在结果里: {call.ids}"
    )
    assert _rows(call) == _rows(off), f"退回的结果与 off 不同: {_rows(call)} / {_rows(off)}"


#: The two ways the spec names to make one memory unreadable.
UNREADABLE_KINDS: tuple[str, ...] = ("permission", "unparseable")

#: A memory the probe query hits, and that carries the CJK short terms.
TARGET = "g-04"


def _break_memory(vault: Path, kind: str) -> bytes:
    """Make one memory unreadable; return its original bytes."""
    path = cjk_vault.memory_path(vault, TARGET)
    original = path.read_bytes()
    if kind == "permission":
        cjk_vault.set_memory_mode(vault, TARGET, 0o000)
    else:
        path.write_text(
            "---\nid: g-04\ntitle: [unclosed\n---\n备份 迁移 备份\n", encoding="utf-8"
        )
    return original


def _restore_memory(vault: Path, kind: str, original: bytes) -> None:
    path = cjk_vault.memory_path(vault, TARGET)
    if kind == "permission":
        cjk_vault.set_memory_mode(vault, TARGET, 0o644)
    else:
        path.write_bytes(original)


@pytest.mark.parametrize("kind", UNREADABLE_KINDS)
def test_an_unreadable_memory_is_not_admitted_and_is_not_reported(
    golden_vault: Path, kind: str
) -> None:
    """Requirement: 准入失败时跳过联合打分
    Scenario: 单条记忆读不了时该条不计入、不记码

    GIVEN 设置为 bm25，合成 trigram vault 中有若干条含同一 CJK 短词的记忆，索引已建好
    AND 通过文件系统让其中一条记忆文件不可读（权限 000，或内容无法解析）
    WHEN 用含该 CJK 短词的查询调用 memory_search
    THEN 不抛异常，结果不含该条记忆
    AND errors 不含 cjk_short_scoring_skipped:admission
    AND 同一请求在 off 下的结果也不含该条记忆
    WHEN 恢复该文件后再调用一次
    THEN 该条记忆重新出现在结果中，errors 不含 cjk_short_scoring_skipped:admission
    """
    healthy = _bm25_call(golden_vault, clearance=CLEARANCE)
    assert TARGET in healthy.ids, f"探针查询没有命中 {TARGET}: {healthy.ids}"
    assert healthy.errors == [], f"健康状态下联合打分被跳过: {healthy.errors}"

    original = _break_memory(golden_vault, kind)
    try:
        call = _bm25_call(golden_vault, clearance=CLEARANCE)
        off = cjk_matrix.search_text(golden_vault, QUERY, setting="off", clearance=CLEARANCE)
    finally:
        _restore_memory(golden_vault, kind, original)

    assert not call.is_error, f"单条记忆读不了时异常被抛给了调用方: {call.text[:300]!r}"
    assert TARGET not in call.ids, f"读不了的记忆出现在结果里: {call.ids}"
    assert cjk_env.CODE_SKIPPED_ADMISSION not in call.errors, (
        f"单条记忆读不了不应记 {cjk_env.CODE_SKIPPED_ADMISSION}: {call.errors}"
    )
    codes = [code for code in call.errors if code.startswith("cjk_short_scoring")]
    assert not codes, f"单条记忆读不了不应跳过或失败联合打分: {codes}"
    assert _rows(call) != _rows(off), (
        f"单条记忆读不了后联合打分没有运行（结果与 off 相同）: {_rows(call)}"
    )
    assert TARGET not in off.ids, f"off 下读不了的记忆仍在结果里: {off.ids}"

    restored = _bm25_call(golden_vault, clearance=CLEARANCE)
    assert TARGET in restored.ids, f"恢复后该记忆没有回来: {restored.ids}"
    assert cjk_env.CODE_SKIPPED_ADMISSION not in restored.errors, (
        f"恢复后 errors 里仍有 {cjk_env.CODE_SKIPPED_ADMISSION}: {restored.errors}"
    )
    assert restored.ids == healthy.ids, (
        f"恢复后的结果与健康状态不同: {restored.ids} / {healthy.ids}"
    )


def test_an_unreadable_memory_is_not_counted_in_the_statistics(tmp_path: Path) -> None:
    """Requirement: 准入失败时跳过联合打分
    Scenario: 单条记忆读不了时该条不计入、不记码 (其节 SHALL NOT 计入联合统计)

    The answer for a vault whose memory is unreadable must be the answer for a
    vault that never held that memory: same ids, same order, same scores.
    """
    env = cjk_env.child_env(cjk_env.fake_home(tmp_path))
    with_target = cjk_vault.build_vault(
        tmp_path / "with", list(cjk_vault.GOLDEN_MEMORIES), env=env
    )
    without = cjk_vault.build_vault(
        tmp_path / "without",
        [memory for memory in cjk_vault.GOLDEN_MEMORIES if memory.id != TARGET],
        env=env,
    )
    reference = _bm25_call(without, clearance=CLEARANCE)
    assert TARGET not in reference.ids and reference.ids, f"参照库的探针查询没有命中: {reference.ids}"

    original = _break_memory(with_target, "permission")
    try:
        call = _bm25_call(with_target, clearance=CLEARANCE)
    finally:
        _restore_memory(with_target, "permission", original)

    assert not call.is_error, f"单条记忆读不了时异常被抛给了调用方: {call.text[:300]!r}"
    assert _rows(call) == _rows(reference), (
        f"读不了的记忆仍被计入语料统计: 有它（不可读）{_rows(call)} / 没有它 {_rows(reference)}"
    )


def test_a_visible_memory_that_cannot_be_read_is_not_counted_in_the_statistics(
    tmp_path: Path,
) -> None:
    """Requirement: 准入失败时跳过联合打分
    Scenario: 单条记忆读不了时该条不计入、不记码 (其节 SHALL NOT 计入联合统计)

    The test above builds its vault and breaks the memory *before* the first
    search, so the notes index never held its sections and "not counted" is
    vacuous for the corpus statistics.  This one searches once while the memory
    is readable -- the index really holds its sections -- and uses the
    statistics fixture whose visible order flips when one more memory is
    counted in N / avgdl (`STATS_UNREADABLE_MEMORY` has the shape of
    `STATS_PRIVATE_MEMORY` but is visible, so no clearance filter hides it).

    Mutation evidence: admitting an unreadable memory into the admitted set
    (while the row itself is still dropped) survives the test above and is
    killed by this one.
    """
    env = cjk_env.child_env(cjk_env.fake_home(tmp_path))
    reference_vault = cjk_vault.build_vault(
        tmp_path / "reference", list(cjk_vault.STATS_VISIBLE_MEMORIES), env=env
    )
    broken_vault = cjk_vault.build_vault(
        tmp_path / "broken", cjk_vault.stats_memories_unreadable(), env=env
    )

    reference = _bm25_call(reference_vault, clearance=CLEARANCE, query=cjk_vault.STATS_QUERY)
    assert list(reference.ids) == list(cjk_vault.STATS_EXPECTED_ORDER), (
        f"参照库的顺序与规格公式不符: 期望 {list(cjk_vault.STATS_EXPECTED_ORDER)} "
        f"实际 {reference.ids}"
    )

    # The notes index is built while the extra memory is still readable.
    readable = _bm25_call(broken_vault, clearance=CLEARANCE, query=cjk_vault.STATS_QUERY)
    assert cjk_vault.STATS_UNREADABLE_MEMORY.id in readable.ids, (
        f"可读时该记忆应当可见: {readable.ids}"
    )
    assert surface.count_notes(broken_vault) == len(cjk_vault.STATS_VISIBLE_MEMORIES) + 1, (
        f"notes 索引里的笔记数是 {surface.count_notes(broken_vault)}"
    )

    cjk_vault.set_memory_mode(broken_vault, cjk_vault.STATS_UNREADABLE_MEMORY.id, 0o000)
    try:
        call = _bm25_call(broken_vault, clearance=CLEARANCE, query=cjk_vault.STATS_QUERY)
    finally:
        cjk_vault.set_memory_mode(broken_vault, cjk_vault.STATS_UNREADABLE_MEMORY.id, 0o644)

    assert not call.is_error, f"单条记忆读不了时异常被抛给了调用方: {call.text[:300]!r}"
    assert cjk_vault.STATS_UNREADABLE_MEMORY.id not in call.ids, (
        f"读不了的记忆出现在结果里: {call.ids}"
    )
    assert _rows(call) == _rows(reference), (
        f"读不了的记忆仍被计入语料统计: 有它（不可读）{_rows(call)} / 没有它 {_rows(reference)}"
    )
    codes = [code for code in call.errors if code.startswith("cjk_short_scoring")]
    assert not codes, f"单条记忆读不了不应跳过或失败联合打分: {codes}"

    # Non-vacuity: with the memory readable the visible order really flips, so
    # "not counted" cannot pass because counting it would change nothing.
    visible_when_readable = [
        memory_id for memory_id in readable.ids if memory_id != cjk_vault.STATS_UNREADABLE_MEMORY.id
    ]
    assert visible_when_readable != list(reference.ids), (
        f"该记忆可读时可见顺序没有变化（{visible_when_readable}），"
        f"这条测试无法区分「没计入统计」与「计入也不影响」"
    )


# --------------------------------------------------------------------------- #
# cjk_short_scoring_skipped:size
# --------------------------------------------------------------------------- #
def test_section_cap_skips_joint_scoring(golden_vault: Path) -> None:
    """Requirement: 联合打分失败时退回原排序 (r2 裁定 Minor 1: skipped:size)

    docs: "When the sections in the search's filtered scope ... number more than
    this, the query keeps the original order and errors carries
    cjk_short_scoring_skipped:size."
    """
    off = cjk_matrix.search_text(golden_vault, QUERY, setting="off")
    with cjk_env.setting_env(
        **{cjk_env.SETTING_ENV: "bm25", cjk_env.MAX_SECTIONS_ENV: "1"}
    ):
        instance = surface.gateway(golden_vault)
        call = surface.call_tool(
            instance, "memory_search", {"query": QUERY, "limit": 10, "mode": "hybrid"}
        )
    assert not call.is_error, f"上限触发后报错: {call.text[:300]!r}"
    assert cjk_env.CODE_SKIPPED_SIZE in call.errors, f"errors 里没有固定码: {call.errors}"
    assert _rows(call) == _rows(off), f"退回的结果与 off 不同: {_rows(call)} / {_rows(off)}"


def test_default_section_cap_is_ten_thousand(cap_vault_factory) -> None:
    """Requirement: 联合打分失败时退回原排序 (r2 裁定 Minor 1: 默认上限 10,000)

    Exactly 10,000 sections must still take the joint path; 10,001 must not.
    """
    at_cap = cap_vault_factory(20, 500)
    cjk_matrix.assert_trigram_after_search(at_cap, QUERY, setting="off")
    assert surface.count_sections(at_cap) == 10000, surface.count_sections(at_cap)
    call = _bm25_call(at_cap)
    assert cjk_env.CODE_SKIPPED_SIZE not in call.errors, (
        f"10,000 节不应触发上限: {call.errors}"
    )

    over_cap = cap_vault_factory(20, 500, extra_sections=1)
    cjk_matrix.assert_trigram_after_search(over_cap, QUERY, setting="off")
    assert surface.count_sections(over_cap) == 10001, surface.count_sections(over_cap)
    over = _bm25_call(over_cap)
    assert cjk_env.CODE_SKIPPED_SIZE in over.errors, f"10,001 节应触发上限: {over.errors}"


def test_section_cap_ceiling_is_fifty_thousand(golden_vault: Path) -> None:
    """Requirement: 联合打分失败时退回原排序 (r2 裁定 Minor 1: 上限可配但不超过 50,000)

    The ceiling itself must be accepted; a small vault simply never reaches it.
    """
    with cjk_env.setting_env(
        **{cjk_env.SETTING_ENV: "bm25", cjk_env.MAX_SECTIONS_ENV: "50000"}
    ):
        instance = surface.gateway(golden_vault)
        call = surface.call_tool(
            instance, "memory_search", {"query": QUERY, "limit": 10, "mode": "hybrid"}
        )
    assert not call.is_error, f"上限 50000 被拒绝: {call.text[:300]!r}"
    assert cjk_env.CODE_SKIPPED_SIZE not in call.errors
    cjk_matrix.assert_switch_is_live(golden_vault, QUERY)




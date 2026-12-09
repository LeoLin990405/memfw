# ruff: noqa: E501
"""Acceptance tests -- Requirement: 非 CJK 查询逐字节不变.

Spec (`specs/notes-fts-cjk-ranking/spec.md`, quoted):

    设置为 bm25 时，查询的短词里不含 CJK 字符的（包括纯英文、纯 ASCII、只有 ≥3 字
    中文词、双引号短语），memfw SHALL 返回与 off 逐字节相同的结果。

Scenarios: 英文查询在 bm25 下不变 / 只有长中文词的查询不变 / 14 条非 CJK 基线不变
（本套件用自己的 14 条替代集，design「minimax r3 验收 REJECT 的裁定」Q3 接受；
Q4 删去了 raw_score 那一半）/ unicode61 索引不受影响.

Every test is guarded by `assert_switch_is_live` on a query that *does* take the
joint path, so a ref where the setting is not wired up fails instead of passing
vacuously.
"""

from __future__ import annotations

from pathlib import Path

import _cjk_env as cjk_env
import _cjk_golden
import _cjk_matrix as cjk_matrix
import _cjk_queries as cjk_queries
import _cjk_surface as surface
import _cjk_vault as cjk_vault

LIVE_QUERY = cjk_vault.SPEC_QUERY

#: Every parity request must return hits, so the golden comparison never
#: compares empty answers (true for both recorded environments).
PARITY_MIN_NON_EMPTY = 28


def _assert_unchanged(vault: Path, query: str, *, limit: int = 10) -> tuple[surface.ToolCall, surface.ToolCall]:
    off = cjk_matrix.search_text(vault, query, setting="off", limit=limit)
    on = cjk_matrix.search_text(vault, query, setting="bm25", limit=limit)
    assert not off.is_error and not on.is_error, f"{query!r}: {off.text[:200]!r} / {on.text[:200]!r}"
    assert off.text == on.text, (
        f"{query!r} 在 bm25 下与 off 不逐字节相同: off ids={off.ids} bm25 ids={on.ids}"
    )
    return off, on


def test_english_queries_are_unchanged_under_bm25(golden_vault: Path) -> None:
    """Requirement: 非 CJK 查询逐字节不变
    Scenario: 英文查询在 bm25 下不变

    GIVEN 合成 trigram vault，设置为 bm25
    AND 一组英文查询，含 2 字符 ASCII 词（如 AI）、重音字母、AND/OR/NOT、前缀、
        引号短语、标点
    WHEN 调用 memory_search
    THEN 每条结果的 id、顺序、score 与 off 下逐字节相同
    """
    cjk_matrix.assert_switch_is_live(golden_vault, LIVE_QUERY)
    for query in cjk_queries.ENGLISH_QUERIES:
        _assert_unchanged(golden_vault, query)
    for query in cjk_queries.ENGLISH_QUERIES_WITH_HITS:
        off = cjk_matrix.search_text(golden_vault, query, setting="off")
        assert off.ids, f"{query!r} 在 off 下没有命中任何记忆，「不变」是空比较"


def test_long_cjk_queries_are_unchanged_under_bm25(golden_vault: Path) -> None:
    """Requirement: 非 CJK 查询逐字节不变
    Scenario: 只有长中文词的查询不变

    GIVEN 合成 trigram vault，设置为 bm25
    AND 一条查询切词后只有 ≥3 字的中文词和英文词，没有 CJK 短词
    WHEN 调用 memory_search
    THEN 结果与 off 下逐字节相同
    """
    cjk_matrix.assert_switch_is_live(golden_vault, LIVE_QUERY)
    for query in cjk_queries.LONG_CJK_QUERIES:
        off, _ = _assert_unchanged(golden_vault, query)
        assert off.ids, f"{query!r} 在 off 下没有命中任何记忆，「不变」是空比较"


def test_long_cjk_queries_do_not_take_the_joint_path(golden_vault: Path) -> None:
    """Requirement: 非 CJK 查询逐字节不变 (the premise of the scenario)

    GIVEN 合成 trigram vault，设置为 bm25
    WHEN 对每条 LONG_CJK_QUERIES 把联合候选语句武装成「一执行就报错」
    THEN 一次也没有命中（这些查询根本不进入联合路径）
    AND 检索没有报错

    Without this the "unchanged" comparison above can pass by accident: a query
    that does take the joint path may still answer identically to off when it
    has one or two hits.  The query set was chosen by measuring this property.
    """
    for query in cjk_queries.LONG_CJK_QUERIES:
        with surface.sqlite_fault(surface.joint_candidate_predicate) as fired:
            call = cjk_matrix.search_text(golden_vault, query, setting="bm25")
        assert fired == [], (
            f"{query!r} 进入了联合路径（命中了联合候选语句）：{fired[:1]}；"
            f"它不能用来验证「只有长中文词的查询不变」"
        )
        assert not call.is_error, f"{query!r} 报错: {call.text[:200]!r}"


def test_quoted_phrase_queries_are_unchanged_under_bm25(golden_vault: Path) -> None:
    """Requirement: 非 CJK 查询逐字节不变
    Scenario: 英文查询在 bm25 下不变 (the quoted-phrase half of design 2.1)

    A query written as one double-quoted phrase keeps the original path even
    when it contains 2-character Chinese words.

    The two 2-character CJK phrases are the discriminating shape: a phrase of
    three or more characters is one long term and never produces a short term,
    so only a 2-character phrase can reach the quoted-phrase gate.  The
    4-character control pins phrase semantics: quoted it matches nothing,
    unquoted the same characters match.
    """
    cjk_matrix.assert_switch_is_live(golden_vault, LIVE_QUERY)
    for query in cjk_queries.QUOTED_PHRASE_QUERIES:
        _assert_unchanged(golden_vault, query)
    for query in cjk_queries.QUOTED_PHRASE_QUERIES_WITH_HITS:
        off = cjk_matrix.search_text(golden_vault, query, setting="off")
        assert off.ids, f"{query!r} 在 off 下没有命中任何记忆，「不变」是空比较"
    control = cjk_matrix.search_text(golden_vault, cjk_queries.QUOTED_PHRASE_CONTROL, setting="off")
    assert control.ids == [], (
        f"{cjk_queries.QUOTED_PHRASE_CONTROL!r} 意外命中 {control.ids}："
        f"引号短语必须按短语匹配（库里没有这四个字连续出现）"
    )
    unquoted = cjk_matrix.search_text(
        golden_vault, cjk_queries.QUOTED_PHRASE_CONTROL_UNQUOTED, setting="off"
    )
    assert unquoted.ids, (
        f"{cjk_queries.QUOTED_PHRASE_CONTROL_UNQUOTED!r} 在 off 下没有命中任何记忆，"
        f"短语对照失去意义（同一批短词不加引号应当命中）"
    )


def test_non_cjk_parity_set_is_unchanged_under_bm25(golden_vault: Path) -> None:
    """Requirement: 非 CJK 查询逐字节不变
    Scenario: 14 条非 CJK 基线不变

    The 0.8.1 release audit's own 14-query parity suite and its serialised
    golden (SHA-256 53c251ec...a79e3) are not in this repository, so this suite
    pins its own 14-query non-CJK set (README "未决问题", report QUESTION).
    """
    cjk_matrix.assert_switch_is_live(golden_vault, LIVE_QUERY)
    assert len(cjk_queries.NON_CJK_PARITY_QUERIES) == 14
    for query in cjk_queries.NON_CJK_PARITY_QUERIES:
        _assert_unchanged(golden_vault, query, limit=10)


def _parity_recorded() -> dict[str, dict[str, object]]:
    """The parity golden recorded on the 0.8.1 baseline for this environment."""
    environment = cjk_matrix.env_key()
    arms = _cjk_golden.ARMS.get(environment)
    assert arms is not None, (
        f"本环境 {environment} 没有录制金样（已录制: {sorted(_cjk_golden.ARMS)}）；"
        f"用 record_parity.py 在基线上补录"
    )
    matrix = arms.get("parity")
    assert matrix is not None, (
        f"本环境 {environment} 没有 parity 臂的金样（已有: {sorted(arms)}）"
    )
    return matrix


def test_non_cjk_parity_matches_the_baseline_golden(golden_vault: Path, monkeypatch) -> None:
    """Requirement: 非 CJK 查询逐字节不变
    Scenario: 14 条非 CJK 基线不变 (the golden half of the scenario)

    GIVEN 在 0.8.1 基线上录制的 14 条无 CJK 查询金样（limit 10 与 limit 50）
    WHEN 在交付提交上以 bm25 重跑
    THEN 14/14 的 id、顺序与 score 与金样逐字节相同（响应不含 raw_score，不比较该字段）

    The 0.8.1 release audit's own 14-query suite and its serialised golden are
    not in this repository, so the golden is this suite's own 14-query set
    recorded on the baseline (`record_parity.py`) -- accepted by design
    「minimax r3 验收 REJECT 的裁定」Q3.

    Q4 of the same ruling removed `raw_score` from the scenario: the response
    carries no such field (only the rank-based `1/(60+rank)` score), so the
    comparison is over id, order and `score` and nothing else.
    """
    monkeypatch.setenv(cjk_env.SETTING_ENV, "bm25")
    recorded = _parity_recorded()
    actual = cjk_matrix.run_parity(golden_vault)
    assert len(actual) == len(recorded) == len(cjk_queries.NON_CJK_PARITY_QUERIES) * 2
    problems = cjk_matrix.compare(recorded, actual)
    assert not problems, "bm25 下 14 条非 CJK 查询与基线金样不一致:\n" + "\n".join(problems[:20])
    non_empty = sum(1 for entry in actual.values() if entry["ids"])
    assert non_empty >= PARITY_MIN_NON_EMPTY, (
        f"只有 {non_empty}/{len(actual)} 个请求有命中，与金样的比较大部分是空的"
    )


def test_unicode61_index_is_unaffected(golden_vault: Path, spec_vault: Path) -> None:
    """Requirement: 非 CJK 查询逐字节不变
    Scenario: unicode61 索引不受影响

    GIVEN 用 unicode61 分词器建的合成 notes 索引，设置为 bm25
    WHEN 用含 2 字中文词的查询调用 memory_search
    THEN 结果与 off 下逐字节相同

    The index is steered to unicode61 by denying every statement that asks
    SQLite for the trigram tokenizer while the notes index is built; the test
    asserts that the interception fired and that `meta.fts_tokenizer` really
    is `unicode61`.  Liveness is checked on a second, trigram vault, because a
    unicode61 index can never show the joint path.
    """
    with surface.sqlite_fault(surface.trigram_predicate) as fired:
        first = cjk_matrix.search_text(golden_vault, LIVE_QUERY, setting="off")
    assert fired, "没有拦截到任何 trigram 语句，索引可能仍是 trigram"
    assert not first.is_error, f"unicode61 索引下的检索报错: {first.text[:300]!r}"
    surface.assert_unicode61_index(golden_vault)

    _assert_unchanged(golden_vault, LIVE_QUERY)
    cjk_matrix.assert_switch_is_live(spec_vault, LIVE_QUERY)

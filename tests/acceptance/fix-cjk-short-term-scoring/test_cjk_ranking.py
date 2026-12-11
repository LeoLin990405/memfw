# ruff: noqa: E501
"""Acceptance tests -- Requirement: CJK 短词参与相关度排序.

Spec (`specs/notes-fts-cjk-ranking/spec.md`, quoted):

    设置为 bm25、索引是 trigram、且查询含至少一个 CJK 短词时，memfw SHALL 用同一个
    BM25 分数（k1=1.2，b=0.75，idf 为 ln(1+(N−df+0.5)/(df+0.5))，tf 为子串不重叠
    出现次数，文档为节的 heading、content 与所属记忆 title 的拼接）给全部查询词
    打分并排序。SHALL NOT 再把只命中短词的节按 id 追加在长词命中之后。分数相同时
    SHALL 按节 id 升序。候选集合 SHALL 与 off 下相同。

Scenarios: 只含短词的相关记忆排到前面 / 候选集合不变 / 结果确定.

The raw BM25 score is not part of the response (the response `score` is the
rank-based 1/(60+rank) value), so the tests assert the *order* the score
produces and the tie-break rule's observable consequence.
"""

from __future__ import annotations

from pathlib import Path

import _cjk_matrix as cjk_matrix
import _cjk_queries as cjk_queries
import _cjk_surface as surface
import _cjk_vault as cjk_vault

QUERY = cjk_vault.SPEC_QUERY
A = cjk_vault.SPEC_A
B = cjk_vault.SPEC_B


def test_short_only_memory_ranks_first(spec_vault: Path) -> None:
    """Requirement: CJK 短词参与相关度排序
    Scenario: 只含短词的相关记忆排到前面

    GIVEN 合成 trigram vault：记忆 A 含 3 次「迁移」、1 次「备份」；记忆 B 只含 1 次
        英文词 scheduler；另有 6 条记忆只含 1 次「备份」
    AND 设置为 bm25
    WHEN 查询「备份迁移 scheduler」
    THEN A 排在第 1
    AND 在 off 下 B 排在 A 之前（作为对照）
    """
    cjk_matrix.assert_trigram_after_search(spec_vault, QUERY)
    off = cjk_matrix.search_text(spec_vault, QUERY, setting="off", limit=10)
    on = cjk_matrix.search_text(spec_vault, QUERY, setting="bm25", limit=10)

    assert A in on.ids and B in on.ids, f"探针查询没有同时命中 A 与 B: {on.ids}"
    assert on.ids[0] == A, f"bm25 下 A 应排第 1，实际顺序: {on.ids}"
    assert off.ids.index(B) < off.ids.index(A), (
        f"off 下 B 应排在 A 之前（对照），实际顺序: {off.ids}"
    )


def test_candidate_set_is_unchanged(spec_vault: Path) -> None:
    """Requirement: CJK 短词参与相关度排序
    Scenario: 候选集合不变

    GIVEN 同一合成 vault 与查询，分别在 off 与 bm25 下调用，limit 大于候选总数
    WHEN 比较两次结果的记忆 id 集合
    THEN 两个集合相等，只有顺序和 score 不同
    """
    off = cjk_matrix.search_text(spec_vault, QUERY, setting="off", limit=50)
    on = cjk_matrix.search_text(spec_vault, QUERY, setting="bm25", limit=50)

    assert len(off.ids) == len(cjk_vault.SPEC_MEMORIES), f"off 候选数不对: {off.ids}"
    assert set(off.ids) == set(on.ids), f"候选集合变了: off={sorted(off.ids)} bm25={sorted(on.ids)}"
    assert off.text != on.text, "顺序与 score 都没变，联合打分没有生效"


def test_results_are_deterministic(spec_vault: Path) -> None:
    """Requirement: CJK 短词参与相关度排序
    Scenario: 结果确定

    GIVEN 设置为 bm25
    WHEN 同一查询在同一索引上调用两次
    THEN 两次结果逐字节相同
    """
    first = cjk_matrix.search_text(spec_vault, QUERY, setting="bm25", limit=10)
    second = cjk_matrix.search_text(spec_vault, QUERY, setting="bm25", limit=10)
    assert first.text == second.text, f"两次调用不一致: {first.ids} / {second.ids}"
    assert first.ids[0] == A


def _section_ids_by_path(vault: Path) -> dict[str, int]:
    """`{note path: section id}` as the notes index holds it (read-only)."""
    with surface.sqlite_readonly(surface.notes_index(vault)) as connection:
        rows = connection.execute(
            "SELECT n.path, s.id FROM sections s JOIN notes n ON s.note_id = n.id"
        ).fetchall()
    mapping = {str(path): int(section_id) for path, section_id in rows}
    assert mapping, f"notes 索引里没有节: {vault}"
    return mapping


def test_ties_break_by_ascending_section_id(tie_vault: Path) -> None:
    """Requirement: CJK 短词参与相关度排序
    Scenario: 结果确定 ("分数相同时 SHALL 按节 id 升序")

    Two memories with byte-identical title and body have identical joint
    scores, so the order is decided by the section id.  The section ids are
    read back from the notes index, so the assertion is about *section id
    order* and not about the alphabetical order of the file names.
    """
    on = cjk_matrix.search_text(tie_vault, cjk_vault.TIE_QUERY, setting="bm25", limit=10)
    assert on.ids == ["tie-a", "tie-b"], f"并列时没有按节 id 升序: {on.ids}"
    # The notes index really holds both notes with the same text.
    assert surface.count_notes(tie_vault) == 2
    assert surface.count_sections(tie_vault) == 2
    section_ids = _section_ids_by_path(tie_vault)
    answered = [section_ids[f"{memory_id}.md"] for memory_id in on.ids]
    assert len(set(answered)) == 2, f"两个并列的节没有各自的节 id: {section_ids}"
    assert answered == sorted(answered), (
        f"并列的两节没有按节 id 升序: 回答顺序 {on.ids} 对应节 id {answered}"
    )


def test_ties_do_not_depend_on_the_order_the_candidates_are_read_in(tie_vault: Path) -> None:
    """Requirement: CJK 短词参与相关度排序
    Scenario: 结果确定 (the tie-break is explicit, not the scan order)

    design「minimax r3 验收 REJECT 的裁定」Q10: the joint candidate query
    carries an explicit `ORDER BY` on the section id, and the spec says the
    result "SHALL NOT 依赖候选行的读取顺序".  With
    `PRAGMA reverse_unordered_selects=ON` every unordered SELECT of the process
    answers in reverse, so a ranking that leans on the scan order flips while an
    explicit one does not.
    """
    normal = cjk_matrix.search_text(tie_vault, cjk_vault.TIE_QUERY, setting="bm25", limit=10)
    with surface.reverse_unordered_selects() as applied:
        reversed_rows = cjk_matrix.search_text(
            tie_vault, cjk_vault.TIE_QUERY, setting="bm25", limit=10
        )
    index_connections = [path for path in applied if surface.NOTES_INDEX_NAME in path]
    assert index_connections, (
        f"notes 索引的连接没有在 PRAGMA 生效期间打开（打开过的连接: {applied[:5]}），"
        "这个比较是空的"
    )
    assert normal.ids == ["tie-a", "tie-b"], f"并列时没有按节 id 升序: {normal.ids}"
    assert reversed_rows.text == normal.text, (
        "候选行的读取顺序反过来之后回答就变了："
        f"正常 ids={normal.ids} 反序 ids={reversed_rows.ids}"
    )


def test_score_outranks_section_id(tie_control_vault: Path) -> None:
    """Requirement: CJK 短词参与相关度排序
    Scenario: 结果确定 (control: the score decides before the tie-break)

    In the control vault the *later* path carries 6 occurrences of 备份 and the
    earlier one only 1, with equal lengths.  The better scoring document must
    come first even though its section id is higher.
    """
    on = cjk_matrix.search_text(
        tie_control_vault, cjk_vault.TIE_QUERY, setting="bm25", limit=10
    )
    assert on.ids == ["tie-b", "tie-a"], f"分数没有压过节 id: {on.ids}"


# --------------------------------------------------------------------------- #
# The constants of the formula (k1 = 1.2, b = 0.75, non-overlapping tf)
# --------------------------------------------------------------------------- #
def test_term_frequency_saturation_uses_k1_1_2(k1_vault: Path) -> None:
    """Requirement: CJK 短词参与相关度排序 (k1 = 1.2)

    With a single query term the order cannot depend on k1 at all (the
    comparison of two documents reduces to tf_a * L_b against tf_b * L_a), so
    this fixture uses two terms: 13 occurrences of 备份 in a short document
    against 1 occurrence of the rarer 迁移 in a long one.

    The spec formula gives, for this vault (rounded):
      N = 4, avgdl = (251 + 252 + 252 + 971) / 4 = 431.5
      df(备份) = 3, df(迁移) = 1
      idf(备份) = ln(1 + (4 - 3 + 0.5) / 3.5) = 0.356675
      idf(迁移) = ln(1 + (4 - 1 + 0.5) / 1.5) = 1.203973
      k1-b : dl 251, tf(备份) 13, norm 0.823523 -> 0.737938
      k1-c3: dl 252, tf(备份) 1,  norm 0.825608 -> 0.429821
      k1-c4: dl 252, tf(备份) 1,  norm 0.825608 -> 0.429821
      k1-z : dl 971, tf(迁移) 1,  norm 2.325261 -> 0.796551
    so the order is k1-z, k1-b, k1-c3, k1-c4.  With k1 = 1.5 the same rows score
    k1-b 0.826260 above k1-z 0.770478, so a wrong saturation constant flips the
    first two rows and this test fails.
    """
    cjk_matrix.assert_trigram_after_search(k1_vault, cjk_vault.K1_QUERY, setting="off")
    assert surface.count_sections(k1_vault) == len(cjk_vault.K1_MEMORIES)
    off = cjk_matrix.search_text(k1_vault, cjk_vault.K1_QUERY, setting="off", limit=10)
    on = cjk_matrix.search_text(k1_vault, cjk_vault.K1_QUERY, setting="bm25", limit=10)
    assert not on.is_error, f"bm25 检索报错: {on.text[:300]!r}"
    assert list(off.ids) == list(cjk_vault.K1_OFF_ORDER), f"off 下的顺序变了: {off.ids}"
    assert list(on.ids) == list(cjk_vault.K1_EXPECTED_ORDER), (
        f"bm25 下的顺序与规格公式不符: 期望 {list(cjk_vault.K1_EXPECTED_ORDER)} 实际 {on.ids}"
    )


def test_length_normalisation_uses_b_0_75(b_vault: Path) -> None:
    """Requirement: CJK 短词参与相关度排序 (b = 0.75)

    The spec formula gives, for this vault (rounded):
      N = 3, avgdl = (70 + 490 + 135) / 3 = 231.6667
      df(备份) = 3, idf = ln(1 + (3 - 3 + 0.5) / 3.5) = 0.133531
      b-a     : dl 70,  tf 8, norm 0.571942 -> 0.274168
      b-b     : dl 490, tf 2, norm 2.203597 -> 0.139770
      b-filler: dl 135, tf 1, norm 0.824460 -> 0.161017
    so the order is b-a, b-filler, b-b.  With b = 0.4 the length normalisation
    is weaker and b-b (0.157295) outranks b-filler (0.146906), so this test
    fails when b is wrong.
    """
    cjk_matrix.assert_trigram_after_search(b_vault, cjk_vault.B_QUERY, setting="off")
    assert surface.count_sections(b_vault) == len(cjk_vault.B_MEMORIES)
    off = cjk_matrix.search_text(b_vault, cjk_vault.B_QUERY, setting="off", limit=10)
    on = cjk_matrix.search_text(b_vault, cjk_vault.B_QUERY, setting="bm25", limit=10)
    assert not on.is_error, f"bm25 检索报错: {on.text[:300]!r}"
    assert list(off.ids) == list(cjk_vault.B_OFF_ORDER), f"off 下的顺序变了: {off.ids}"
    assert list(on.ids) == list(cjk_vault.B_EXPECTED_ORDER), (
        f"bm25 下的顺序与规格公式不符: 期望 {list(cjk_vault.B_EXPECTED_ORDER)} 实际 {on.ids}"
    )


def test_tf_counts_non_overlapping_occurrences(overlap_vault: Path) -> None:
    """Requirement: CJK 短词参与相关度排序 (tf 为子串不重叠出现次数)

    ov-b holds ababab: one non-overlapping occurrence of the long term abab
    and two overlapping ones.  The long term is scored like every other query
    term (the requirement says all query terms are scored by the same BM25).

    The spec formula gives, for this vault (rounded):
      N = 3, avgdl = (71 + 491 + 256) / 3 = 272.6667
      df(备份) = 2, df(abab) = 2, idf = 0.470004 for both
      ov-a     : dl 71,  tf 备份 2 / abab 1, norm 0.534352 -> 1.489899
      ov-b     : dl 491, tf 备份 0 / abab 1, norm 1.920660 -> 0.354032
      ov-filler: dl 256, tf 备份 1 / abab 0, norm 1.144988 -> 0.482058
    so the order is ov-a, ov-filler, ov-b.  Counting the overlapping occurrence
    lifts ov-b to 0.527466, above ov-filler, so this test fails when tf counts
    overlapping occurrences.
    """
    cjk_matrix.assert_trigram_after_search(
        overlap_vault, cjk_vault.OVERLAP_QUERY, setting="off"
    )
    assert surface.count_sections(overlap_vault) == len(cjk_vault.OVERLAP_MEMORIES)
    on = cjk_matrix.search_text(
        overlap_vault, cjk_vault.OVERLAP_QUERY, setting="bm25", limit=10
    )
    assert not on.is_error, f"bm25 检索报错: {on.text[:300]!r}"
    assert list(on.ids) == list(cjk_vault.OVERLAP_EXPECTED_ORDER), (
        f"bm25 下的顺序与规格公式不符: 期望 {list(cjk_vault.OVERLAP_EXPECTED_ORDER)} 实际 {on.ids}"
    )


# --------------------------------------------------------------------------- #
# The comparison is ASCII-case-insensitive (design 2.2)
# --------------------------------------------------------------------------- #
def test_query_case_does_not_change_the_joint_ranking(golden_vault: Path) -> None:
    """Requirement: CJK 短词参与相关度排序 (design 2.2: 比较时 ASCII 小写化)

    GIVEN 合成 trigram vault，设置为 bm25
    WHEN 用同一条查询的大写与小写 ASCII 写法调用 memory_search
    THEN 两次响应逐字节相同
    AND 大写写法确实走了联合打分（与 off 不同），否则这条断言是空比较

    候选集合本来就按 ASCII 不区分大小写取（`instr(lower(...), lower(?))` 与
    trigram 匹配），所以只有**打分**口径写成大小写敏感时才会不一致；这条测试
    钉住「打分与候选同口径」。
    """
    cjk_matrix.assert_switch_is_live(golden_vault, QUERY)
    for upper, lower in cjk_queries.CASE_VARIANT_QUERY_PAIRS:
        on_upper = cjk_matrix.search_text(golden_vault, upper, setting="bm25", limit=10)
        on_lower = cjk_matrix.search_text(golden_vault, lower, setting="bm25", limit=10)
        assert not on_upper.is_error and not on_lower.is_error, (
            f"{upper!r} / {lower!r} 检索报错: {on_upper.text[:200]!r} / {on_lower.text[:200]!r}"
        )
        assert on_upper.text == on_lower.text, (
            f"{upper!r} 与 {lower!r} 在 bm25 下不逐字节相同: {on_upper.ids} / {on_lower.ids}"
        )
        off_upper = cjk_matrix.search_text(golden_vault, upper, setting="off", limit=10)
        assert off_upper.text != on_upper.text, (
            f"{upper!r} 在 bm25 下与 off 相同：联合打分没有生效，这条断言是空比较"
        )


# --------------------------------------------------------------------------- #
# tf is counted per field (docs: "per field")
# --------------------------------------------------------------------------- #
def test_term_frequency_does_not_cross_field_boundaries(boundary_vault: Path) -> None:
    """Requirement: CJK 短词参与相关度排序 (docs: tf counts ... per field)

    bx-x's content ends with 备 and its title starts with 份, so a joined text
    without a field separator would hold a third 备份; the field-wise count
    sees two.

    The spec formula gives, for this vault (rounded):
      N = 2, df(备份) = 2, idf = ln(1 + (2 - 2 + 0.5) / 2.5) = 0.182322
      avgdl = (111 + 142) / 2 = 126.5
      bx-y: dl 0 + 100 + 9 + 2 = 111, tf 2, norm 1.089723 -> 1.424080
      bx-x: dl 0 + 130 + 10 + 2 = 142, tf 2, norm 1.310277 -> 1.329194
    so the order is bx-y, bx-x.  Counting the boundary occurrence lifts bx-x's
    tf to 3 (the length, and so the norm, is unchanged) and its score to
    1.531222, above bx-y, so this test fails when tf is counted on a
    separator-less concatenation.
    """
    cjk_matrix.assert_trigram_after_search(
        boundary_vault, cjk_vault.BOUNDARY_QUERY, setting="off"
    )
    assert surface.count_sections(boundary_vault) == len(cjk_vault.BOUNDARY_MEMORIES)
    on = cjk_matrix.search_text(
        boundary_vault, cjk_vault.BOUNDARY_QUERY, setting="bm25", limit=10
    )
    assert not on.is_error, f"bm25 检索报错: {on.text[:300]!r}"
    assert list(on.ids) == list(cjk_vault.BOUNDARY_EXPECTED_ORDER), (
        f"bm25 下的顺序与规格公式不符: 期望 {list(cjk_vault.BOUNDARY_EXPECTED_ORDER)} 实际 {on.ids}"
    )

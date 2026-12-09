# ruff: noqa: E501
"""Acceptance tests -- Requirement: 不需要重建索引.

Spec (`specs/notes-fts-cjk-ranking/spec.md`, quoted):

    启用 bm25 SHALL NOT 要求重建或迁移现有 notes 索引，SHALL NOT 写入索引文件。

Scenario: 打开开关后索引文件不变

    GIVEN 用 0.8.1 基线建好的合成 trigram notes 索引，记下文件 SHA-256
    WHEN 在交付提交上把设置改为 bm25 并调用 memory_search 10 次（只读请求，
         record_access 关闭）
    THEN 索引文件 SHA-256 不变，meta.fts_tokenizer 仍为 trigram

The notes index is built by the first hybrid search (the same way the baseline
builds it); the switch is then flipped and the file hash compared.
"""

from __future__ import annotations

from pathlib import Path

import _cjk_env as cjk_env
import _cjk_matrix as cjk_matrix
import _cjk_surface as surface
import _cjk_vault as cjk_vault

QUERY = cjk_vault.SPEC_QUERY
SEARCHES = 10


def test_enabling_bm25_does_not_write_the_notes_index(golden_vault: Path) -> None:
    """Requirement: 不需要重建索引
    Scenario: 打开开关后索引文件不变
    """
    cjk_matrix.assert_trigram_after_search(golden_vault, QUERY, setting="off")
    index = surface.notes_index(golden_vault)
    before = surface.index_sha256(index)

    with cjk_env.setting_env(**{cjk_env.SETTING_ENV: "bm25"}):
        instance = surface.gateway(golden_vault)
        for round_number in range(SEARCHES):
            call = surface.call_tool(
                instance,
                "memory_search",
                {"query": QUERY, "limit": 10, "mode": "hybrid"},
                request_id=round_number + 1,
            )
            assert not call.is_error, f"第 {round_number + 1} 次检索报错: {call.text[:300]!r}"
            assert call.ids, f"第 {round_number + 1} 次检索没有命中"

    after = surface.index_sha256(index)
    assert before == after, f"notes 索引文件被改写: {before} -> {after}"
    assert surface.meta_value(golden_vault, "fts_tokenizer") == "trigram"
    cjk_matrix.assert_switch_is_live(golden_vault, QUERY)


def test_one_index_answers_both_settings(golden_vault: Path) -> None:
    """Requirement: 不需要重建索引 (supplementary: 没有迁移步骤)

    The index built while the setting was off answers a bm25 search without any
    rebuild, and the file is byte-identical afterwards.
    """
    cjk_matrix.assert_trigram_after_search(golden_vault, QUERY, setting="off")
    index = surface.notes_index(golden_vault)
    before = surface.index_sha256(index)
    off = cjk_matrix.search_text(golden_vault, QUERY, setting="off")
    on = cjk_matrix.search_text(golden_vault, QUERY, setting="bm25")
    after = surface.index_sha256(index)

    assert before == after, f"切换设置改写了索引: {before} -> {after}"
    assert off.ids and on.ids, "两种设置下都应有命中"
    assert off.text != on.text, "bm25 与 off 相同，开关没有生效"
    assert surface.count_notes(golden_vault) == len(cjk_vault.GOLDEN_MEMORIES)

# ruff: noqa: E501
"""Acceptance tests -- Fleet recall is byte-identical under both settings.

design "开发交付后裁定" 3 / 偏离 4: Fleet `recall` goes through the recall
kernel and not through `MemoryHybridRetriever`, so the setting must not change
it.  The only normalisation is `elapsed_ms`, which differs between two runs of
the same commit.
"""

from __future__ import annotations

from pathlib import Path

import _cjk_env as cjk_env
import _cjk_matrix as cjk_matrix
import _cjk_surface as surface
import _cjk_vault as cjk_vault

QUERIES = (
    cjk_vault.SPEC_QUERY,
    "scheduler backup notes",
    "备份",
    "人工智能 数据库",
)


def _recall(vault: Path, query: str, intent: str, *, setting: str) -> surface.ToolCall:
    with cjk_env.setting_env(**{cjk_env.SETTING_ENV: setting}):
        instance = surface.gateway(vault, fleet_compat=True)
        return surface.call_tool(
            instance, "recall", {"query": query, "intent": intent, "limit": 5}
        )


def test_fleet_recall_is_identical_under_off_and_bm25(golden_vault: Path) -> None:
    """Requirement: 关闭态逐字节不变 / 非 CJK 查询逐字节不变 (Fleet recall)

    GIVEN Fleet 兼容模式的 recall，5 种意图
    WHEN 分别在 off 与 bm25 下调用
    THEN 两次响应逐字节相同（elapsed_ms 归一后）
    """
    cjk_matrix.assert_switch_is_live(golden_vault, cjk_vault.SPEC_QUERY)
    hits = 0
    for query in QUERIES:
        for intent in cjk_matrix.RECALL_INTENTS:
            off = _recall(golden_vault, query, intent, setting="off")
            on = _recall(golden_vault, query, intent, setting="bm25")
            assert not off.is_error and not on.is_error, (
                f"recall({query!r}, {intent}) 报错: {off.text[:200]!r} / {on.text[:200]!r}"
            )
            off_text, off_seen = surface.normalise_timing(off.text)
            on_text, on_seen = surface.normalise_timing(on.text)
            assert off_seen and on_seen, f"recall 回应里没有 elapsed_ms 字段: {query!r} {intent}"
            assert off_text == on_text, (
                f"recall({query!r}, {intent}) 在 bm25 下与 off 不同: "
                f"off ids={off.ids} bm25 ids={on.ids}"
            )
            hits += len(off.ids)
    assert hits > 0, "所有 recall 都没有返回结果，比较是空的"


def test_fleet_memory_search_does_take_the_joint_path(golden_vault: Path) -> None:
    """Requirement: CJK 短词参与相关度排序 (Fleet 兼容模式)

    The guard for the test above: in Fleet mode the setting must reach the
    memory search, otherwise "recall is unchanged" would be trivially true.
    """
    off = cjk_matrix.search_text(
        golden_vault, cjk_vault.SPEC_QUERY, setting="off", fleet_compat=True
    )
    on = cjk_matrix.search_text(
        golden_vault, cjk_vault.SPEC_QUERY, setting="bm25", fleet_compat=True
    )
    assert off.text != on.text, f"Fleet 模式下开关没有生效: off ids={off.ids} bm25 ids={on.ids}"
    assert on.errors == [], f"Fleet 模式联合打分被跳过: {on.errors}"

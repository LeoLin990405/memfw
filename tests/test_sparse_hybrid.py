"""Fabricated paired comparison. bm25s is the real library. Qdrant is not called."""

from __future__ import annotations

import pytest

from memfw.retrieval.sparse_hybrid import (
    FabricatedDoc,
    FabricatedQuery,
    compare_sparse_hybrid,
    cut_chinese,
)

pytest.importorskip("bm25s")

_DOCS = (
    FabricatedDoc("dock", "城北渡口把潮汐表钉在木牌上"),
    FabricatedDoc("belt", "南站行李传送带周四停机检修"),
    FabricatedDoc("kiln", "西巷砖窑用松枝试烧一批陶坯"),
    FabricatedDoc("lamp", "桥洞灯塔的玻璃罩被海风蒙住"),
    FabricatedDoc("seed", "旱田留种的黄豆装进布袋"),
    FabricatedDoc("ink", "书院磨墨时先热一小砚水"),
    FabricatedDoc("net", "渔港补网的人把浮子重新穿绳"),
    FabricatedDoc("well", "村口石井的辘轳换了新轴"),
)

_QUERIES = (
    FabricatedQuery("潮汐表钉在哪里", "dock"),
    FabricatedQuery("行李传送带何时检修", "belt"),
    FabricatedQuery("砖窑试烧用什么", "kiln"),
    FabricatedQuery("灯塔的玻璃罩", "lamp"),
    FabricatedQuery("黄豆留种装进什么", "seed"),
    FabricatedQuery("磨墨先热什么", "ink"),
    FabricatedQuery("补网的浮子", "net"),
    FabricatedQuery("石井的辘轳", "well"),
    FabricatedQuery("渡口木牌上的潮汐", "dock"),
    FabricatedQuery("南站传送带停机", "belt"),
    FabricatedQuery("松枝试烧陶坯", "kiln"),
    FabricatedQuery("海风蒙住玻璃罩", "lamp"),
    FabricatedQuery("旱田布袋里的黄豆", "seed"),
    FabricatedQuery("砚水与磨墨", "ink"),
    FabricatedQuery("渔港重新穿绳", "net"),
    FabricatedQuery("村口换了新轴", "well"),
    FabricatedQuery("木牌潮汐表", "dock"),
    FabricatedQuery("周四检修传送带", "belt"),
    FabricatedQuery("西巷的砖窑", "kiln"),
    FabricatedQuery("桥洞灯塔", "lamp"),
    FabricatedQuery("留种黄豆", "seed"),
    FabricatedQuery("书院的砚", "ink"),
    FabricatedQuery("浮子穿绳", "net"),
    FabricatedQuery("辘轳新轴", "well"),
)


def test_cut_uses_jieba_on_a_fabricated_phrase() -> None:
    tokens = cut_chinese("潮汐表")
    assert tokens
    assert "".join(tokens) == "潮汐表"


def test_distinctive_query_hits_the_gold_doc_through_bm25s() -> None:
    report = compare_sparse_hybrid(
        _DOCS[:2],
        (FabricatedQuery("潮汐表", "dock"),),
        limit=1,
    )
    assert report["sparse_backend"] == "bm25s"
    assert report["qdrant_used"] is False
    assert report["qdrant_reason"] == "client_missing"
    assert report["bm25s_hits"] == 1
    assert report["n"] == 1
    assert report["decision"] == "样本不足"


def test_twenty_four_queries_do_not_switch_without_a_clear_gain() -> None:
    report = compare_sparse_hybrid(_DOCS, _QUERIES, limit=5)
    assert report["n"] == 24
    assert report["tokenizer"] == "jieba"
    assert report["qdrant_used"] is False
    assert 0 <= int(report["bm25s_hits"]) <= 24
    assert 0 <= int(report["hybrid_hits"]) <= 24
    assert int(report["bm25s_hits"]) == 24
    assert report["decision"] in {"不换", "换hybrid", "样本不足"}
    assert report["decision"] != "换hybrid"
    assert float(report["bm25s_p50_ms"]) >= 0.0
    assert float(report["hybrid_p50_ms"]) >= 0.0

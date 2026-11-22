"""Rerank reorders only. Fast tier and a failing model are not required."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence

import pytest

from memfw.retrieval.rerank import FakeReranker, NullReranker, OverlapReranker, rerank_for_tier

ROWS = (
    {"id": "a", "text": "alpha beta"},
    {"id": "b", "text": "beta"},
    {"id": "c", "text": "gamma"},
)


def test_fast_tier_keeps_order_even_with_a_reranker() -> None:
    ordered = rerank_for_tier("fast", "beta", ROWS, FakeReranker(["c", "b", "a"]))
    assert [row["id"] for row in ordered] == ["a", "b", "c"]


def test_fake_reranker_does_not_add_ids() -> None:
    ordered = FakeReranker(["c", "missing", "a"]).rerank("beta", ROWS)
    assert [row["id"] for row in ordered] == ["c", "a", "b"]


def test_null_and_overlap_keep_the_id_set() -> None:
    assert [row["id"] for row in NullReranker().rerank("beta", ROWS)] == ["a", "b", "c"]
    overlap = OverlapReranker().rerank("beta", ROWS)
    assert sorted(row["id"] for row in overlap) == ["a", "b", "c"]
    assert overlap[0]["id"] in {"a", "b"}
    again = rerank_for_tier("balanced", "beta", ROWS, OverlapReranker())
    assert [row["id"] for row in again] == [row["id"] for row in overlap]


class _Bad:
    def __init__(self, rows: Sequence[Mapping[str, object]] | None, *, boom: str = "") -> None:
        self.rows = rows
        self.boom = boom

    def rerank(
        self, query: str, candidates: Sequence[Mapping[str, object]]
    ) -> list[Mapping[str, object]]:
        del query, candidates
        if self.boom:
            raise RuntimeError(self.boom)
        assert self.rows is not None
        return list(self.rows)


def test_rerank_pipeline_keeps_input_when_ids_change_or_it_raises(
    caplog: pytest.LogCaptureFixture,
) -> None:
    original = ["a", "b", "c"]
    cases = (
        _Bad([{"id": "z", "text": "extra"}]),
        _Bad(list(ROWS[:1])),
        _Bad([ROWS[0], ROWS[0]]),
        _Bad(None, boom="secret boom"),
    )
    with caplog.at_level(logging.WARNING):
        for reranker in cases:
            ordered = rerank_for_tier("balanced", "beta", ROWS, reranker)
            assert [row["id"] for row in ordered] == original
    assert "secret" not in caplog.text
    assert "boom" not in caplog.text
    assert "reranker_invalid" in caplog.text
    assert "reranker_error" in caplog.text

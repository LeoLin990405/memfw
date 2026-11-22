"""MEMFW_NOTE_KEYWORDS: off, shadow, and on. Shadow returns the off result."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path

import pytest

import memfw.notes.index as notes_index
from memfw.note_keywords import (
    NoteKeywordProvider,
    plan_note_query,
    prepare_note_query,
)
from memfw.notes import NotesIndex
from memfw.ports.types import RecallBudget
from memfw.retrieval.note_keywords import prepare_note_query as public_prepare


def _vault(tmp_path: Path) -> tuple[NotesIndex, str]:
    root = tmp_path / "vault"
    root.mkdir()
    (root / "tide.md").write_text("# 笔记\n\n梯度下降是优化方法\n", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    index = NotesIndex(db)
    index.index(root)
    return index, "请问梯度下降是什么"


def _paths(index: NotesIndex, query: str) -> list[str]:
    return [hit.path for hit in index.search(query, mode="fts")]


def _watch(index: NotesIndex, seen: list[str]) -> None:
    real = index._fts_search

    def spy(
        connection: object,
        text: str,
        limit: int,
        filters: object = notes_index.NO_FILTERS,
    ) -> list[object]:
        seen.append(text)
        return real(connection, text, limit, filters)  # type: ignore[arg-type]

    index._fts_search = spy  # type: ignore[method-assign]


def test_public_prepare_is_the_same_function() -> None:
    assert public_prepare is prepare_note_query


def test_off_is_the_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("MEMFW_NOTE_KEYWORDS", raising=False)
    index, query = _vault(tmp_path)
    seen: list[str] = []
    _watch(index, seen)
    found = _paths(index, query)
    assert seen == [query]
    assert found == ["tide.md"]
    assert plan_note_query(query).mode == "off"


def test_shadow_matches_off_and_hides_the_query(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("MEMFW_NOTE_KEYWORDS", "shadow")
    index, query = _vault(tmp_path)
    monkeypatch.delenv("MEMFW_NOTE_KEYWORDS", raising=False)
    off = _paths(index, query)
    monkeypatch.setenv("MEMFW_NOTE_KEYWORDS", "shadow")
    seen: list[str] = []
    _watch(index, seen)
    with caplog.at_level(logging.INFO):
        shadow = _paths(index, query)
    assert shadow == off == ["tide.md"]
    assert seen[0] == query
    assert seen[1] == prepare_note_query(query).search_text
    assert query not in caplog.text
    assert "note_keywords_shadow" in caplog.text
    assert "primary_hits=" in caplog.text


def test_on_sends_the_keywords(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MEMFW_NOTE_KEYWORDS", "on")
    index, query = _vault(tmp_path)
    seen: list[str] = []
    _watch(index, seen)
    found = _paths(index, query)
    prepared = prepare_note_query(query)
    assert seen == [prepared.search_text]
    assert prepared.search_text != query
    assert found == ["tide.md"]


def test_missing_segmenter_keeps_the_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEMFW_NOTE_KEYWORDS", "on")

    def missing(query: str) -> object:
        from memfw.note_keywords import PreparedQuery

        return PreparedQuery(query, (query.strip(),), False, "missing")

    monkeypatch.setattr("memfw.note_keywords.prepare_note_query", missing)
    plan = plan_note_query("梯度下降是什么")
    assert plan.search_text == "梯度下降是什么"
    assert plan.reason == "note_keywords_missing"
    assert plan.shadow_text == ""


class _Inner:
    name = "qmd-notes"

    def __init__(self) -> None:
        self.queries: list[str] = []

    def available(self) -> str:
        return "ok"

    def search(self, query: str, **kwargs: object) -> Sequence[str]:
        del kwargs
        self.queries.append(query)
        return ["hit"] if "梯度" in query or "下降" in query else []


def test_qmd_notes_wrapper_shadow_returns_the_first_search(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("MEMFW_NOTE_KEYWORDS", "shadow")
    inner = _Inner()
    wrapped = NoteKeywordProvider(inner)
    query = "请问梯度下降是什么"
    with caplog.at_level(logging.INFO):
        found = wrapped.search(query, limit=3)
    assert found == ["hit"]
    assert inner.queries[0] == query
    assert inner.queries[1] == prepare_note_query(query).search_text
    assert query not in caplog.text


def test_vector_search_does_not_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MEMFW_NOTE_KEYWORDS", "on")
    index, query = _vault(tmp_path)

    def boom(text: str) -> object:
        raise AssertionError(text)

    monkeypatch.setattr(notes_index, "plan_note_query", boom)
    assert index.search(query, mode="vector") == []


def test_qmd_shadow_stays_inside_one_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMFW_NOTE_KEYWORDS", "shadow")

    class _Slow:
        name = "qmd-notes"

        def __init__(self) -> None:
            self.queries: list[str] = []

        def available(self) -> str:
            return "ok"

        def search(self, query: str, **kwargs: object) -> list[str]:
            import time

            budget = kwargs["budget"]
            assert isinstance(budget, RecallBudget)
            time.sleep(budget.timeout_seconds)
            self.queries.append(query)
            return ["hit"]

    inner = _Slow()
    found = NoteKeywordProvider(inner).search(
        "请问梯度下降是什么", budget=RecallBudget(timeout_seconds=0.15)
    )
    assert found == ["hit"]
    assert inner.queries == ["请问梯度下降是什么"]


def test_unknown_mode_stays_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMFW_NOTE_KEYWORDS", "all")
    assert plan_note_query("请问梯度下降是什么").mode == "off"

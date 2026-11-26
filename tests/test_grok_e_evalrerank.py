"""Behaviors for eval-tool-v1 §2, §5 (EVT-3), and §7.

The list is the observable behavior. It does not choose an implementation.

1. An empty candidate head records rerank time 0 and does not call an external reranker.
2. Each items.jsonl object has only the keys id, arm, hit_at_10, memory, notes,
   conversations, remember_correct.
3. A positive integer candidates value, including 10**9 and 10**18, is stored
   verbatim as a JSON integer in that arm of manifest.json.
4. rerank_backend.candidates is required. A missing key yields
   rerank_config_missing:candidates. 0, a negative, a bool, a float, or a
   string yields rerank_config_invalid:candidates.
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any

import pytest

from eval.tool.rerank import HttpRerank
from eval.tool.runner import run_questions

_ITEM_KEYS = {
    "id",
    "arm",
    "hit_at_10",
    "memory",
    "notes",
    "conversations",
    "remember_correct",
}


class _Empty:
    """Synthetic bank: one channel, no hits, no documents."""

    docs: list[dict[str, str]] = []

    def retrieve(self, question: dict[str, Any], arm: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"name": "memory", "hits": []}]


def _question() -> dict[str, Any]:
    return {
        "id": "ordinary-0099",
        "category": "ordinary",
        "query": "synthetic empty head",
        "intent": "lookup",
        "gt_memory": ["mem:gold"],
        "gt_notes": [],
        "gt_conversations": [],
        "gt_old": [],
        "tags": ["ordinary"],
    }


def _arm(candidates: Any = 4) -> dict[str, Any]:
    return {
        "name": "rr",
        "memory": True,
        "bm25s": False,
        "qdrant": False,
        "multihop": False,
        "fusion": "fill",
        "weights": {},
        "rerank": True,
        "rerank_backend": {
            "endpoint": "http://127.0.0.1:9/v1/rerank",
            "model": "synthetic-reranker",
            "timeout_seconds": 1,
            "candidates": candidates,
        },
    }


def _clock() -> Any:
    ticks = itertools.count()
    return lambda: next(ticks) * 0.01


def _run(out: Path, arm: dict[str, Any]) -> dict[str, Any]:
    return run_questions(
        [_question()],
        [arm],
        _Empty(),
        split="all",
        k=10,
        results_dir=out,
        clock=_clock(),
    )


def test_empty_head_records_rerank_time_zero_and_does_not_call_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[int] = []

    def refuse(self: HttpRerank, query: str, documents: list[str]) -> list[int]:
        called.append(1)
        raise AssertionError("external reranker was called")

    monkeypatch.setattr(HttpRerank, "order", refuse)
    summary = _run(tmp_path / "out", _arm())
    timing = summary["arms"]["rr"]["timing_ms"]["rerank"]
    assert timing["p50"] == 0 and timing["p90"] == 0, timing
    assert summary["arms"]["rr"]["rerank"]["empty"] == 1
    assert called == []


def test_items_jsonl_has_only_the_whitelist_keys(tmp_path: Path) -> None:
    out = tmp_path / "out"
    _run(out, _arm())
    lines = (out / "items.jsonl").read_text(encoding="utf-8").splitlines()
    assert lines
    for line in lines:
        row = json.loads(line)
        assert set(row) == _ITEM_KEYS, row
        assert "rerank" not in row and "rerank_timeout" not in row


@pytest.mark.parametrize("value", [10**9, 10**18])
def test_positive_candidates_are_stored_verbatim(tmp_path: Path, value: int) -> None:
    out = tmp_path / "out"
    _run(out, _arm(value))
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    got = {row["name"]: row for row in manifest["arms"]}["rr"]["rerank_backend"]["candidates"]
    assert type(got) is int
    assert got == value


def test_missing_candidates_is_rejected(tmp_path: Path) -> None:
    arm = _arm()
    del arm["rerank_backend"]["candidates"]
    with pytest.raises(ValueError, match=r"^rerank_config_missing:candidates$"):
        _run(tmp_path / "out", arm)


@pytest.mark.parametrize("value", [0, -3, True, 1.5, "4"])
def test_bad_candidates_are_invalid(tmp_path: Path, value: Any) -> None:
    arm = _arm()
    arm["rerank_backend"]["candidates"] = value
    with pytest.raises(ValueError, match=r"^rerank_config_invalid:candidates$"):
        _run(tmp_path / "out", arm)

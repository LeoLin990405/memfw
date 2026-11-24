"""hit@k, per-source hit@k, and remember-correct scores.

Reports contain counts and rates only. They do not contain question text,
gold ids, or paths.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from eval.banks.split import split_of
from eval.scoring.stats import wilson_interval

NOT_CURRENT = frozenset({"stale", "superseded", "conflict", "retired", "disputed"})
TEMPORAL = ("stale", "conflict", "superseded")
SOURCE_FIELDS = (
    ("memory", "gt_memory"),
    ("notes", "gt_notes"),
    ("conversations", "gt_conversations"),
)
HIT_CUTOFFS = (1, 5, 10)


def hit_at_k(retrieved_ids: Sequence[str], gold_ids: Sequence[str], k: int) -> float | None:
    """1 when any gold id is in the top ``k`` unique ids, else 0.

    An empty gold list is not a miss. The caller must leave it out of the mean.
    """

    checked = _require_k(k)
    if not gold_ids:
        return None
    gold = set(gold_ids)
    return 1.0 if any(item in gold for item in _unique(retrieved_ids)[:checked]) else 0.0


def score_remember(question: Mapping[str, Any], hits: Sequence[Any], *, k: int) -> dict[str, bool]:
    """Three judgements for one stale, conflict, or superseded question."""

    if str(question.get("category")) in {"alias", "ordinary"}:
        return {
            "answered_new": False,
            "marked_old": False,
            "old_not_current": False,
            "remember_correct": False,
        }
    window = _window(hits, _require_k(k))
    current = _current_gold(question)
    old = list(question["gt_old"])
    answered = any(item in window and window[item] not in NOT_CURRENT for item in current)
    marked = any(item in window and window[item] in NOT_CURRENT for item in old)
    old_not_current = not any(item in window and window[item] not in NOT_CURRENT for item in old)
    return {
        "answered_new": answered,
        "marked_old": marked,
        "old_not_current": old_not_current,
        "remember_correct": answered and marked and old_not_current,
    }


def score_bank(
    questions: Sequence[Mapping[str, Any]],
    predictions: Mapping[str, Sequence[Any]],
    *,
    split: str,
    k: int,
    bank_version: str = "public-synthetic-v1",
) -> dict[str, Any]:
    """Score one split. ``split`` may be dev, held-out, or all."""

    if split not in {"dev", "held-out", "all"}:
        raise ValueError("split")
    checked = _require_k(k)
    chosen = [question for question in questions if _in_split(question["id"], split)]
    return _summarize(chosen, predictions, split=split, k=checked, bank_version=bank_version)


def fit_thresholds(
    questions: Sequence[Mapping[str, Any]],
    predictions: Mapping[str, Sequence[Any]],
    *,
    split: str,
    k: int = 10,
) -> dict[str, Any]:
    """Dev-only aggregate. Refuses held-out before any question is read."""

    if split != "dev":
        raise ValueError("split")
    return score_bank(questions, predictions, split="dev", k=k)


def _summarize(
    questions: Sequence[Mapping[str, Any]],
    predictions: Mapping[str, Sequence[Any]],
    *,
    split: str,
    k: int,
    bank_version: str,
) -> dict[str, Any]:
    overall = {cutoff: [] for cutoff in HIT_CUTOFFS}
    by_source: dict[str, dict[int, list[float]]] = {
        name: {cutoff: [] for cutoff in HIT_CUTOFFS} for name, _field in SOURCE_FIELDS
    }
    remember_flags: dict[str, list[dict[str, bool]]] = {name: [] for name in TEMPORAL}

    for question in questions:
        hits = predictions.get(question["id"], ())
        window_ids = list(_window(hits, max(HIT_CUTOFFS)))
        current = _current_gold(question)
        for cutoff in HIT_CUTOFFS:
            overall[cutoff].append(hit_at_k(window_ids, current, cutoff))
            for name, field in SOURCE_FIELDS:
                by_source[name][cutoff].append(hit_at_k(window_ids, question[field], cutoff))
        if question["category"] in remember_flags:
            remember_flags[question["category"]].append(score_remember(question, hits, k=k))

    return {
        "schema": "stale-conflict-scoring-v1",
        "bank_version": bank_version,
        "split": split,
        "k": k,
        "n": len(questions),
        "hit_at": {str(cutoff): _mean(overall[cutoff]) for cutoff in HIT_CUTOFFS},
        "by_source": {name: _source_block(by_source[name]) for name, _field in SOURCE_FIELDS},
        "remember": {name: _remember_block(remember_flags[name]) for name in TEMPORAL},
    }


def _source_block(columns: dict[int, list[float]]) -> dict[str, Any]:
    usable = [value for value in columns[10] if value is not None]
    block: dict[str, Any] = {"n": len(usable)}
    if not usable:
        return block
    for cutoff in HIT_CUTOFFS:
        block[f"hit_at_{cutoff}"] = _mean(columns[cutoff])
    successes = sum(1 for value in usable if value == 1.0)
    block["wilson95_hit_at_10"] = list(wilson_interval(successes, len(usable)))
    return block


def _remember_block(rows: list[dict[str, bool]]) -> dict[str, Any]:
    block: dict[str, Any] = {"n": len(rows)}
    if not rows:
        return block
    for name in ("answered_new", "marked_old", "old_not_current", "remember_correct"):
        block[name] = sum(1 for row in rows if row[name]) / len(rows)
    successes = sum(1 for row in rows if row["remember_correct"])
    block["wilson95_remember_correct"] = list(wilson_interval(successes, len(rows)))
    return block


def _mean(values: Sequence[float | None]) -> float:
    usable = [value for value in values if value is not None]
    if not usable:
        return 0.0
    return sum(usable) / len(usable)


def _current_gold(question: Mapping[str, Any]) -> list[str]:
    return [
        *question["gt_memory"],
        *question["gt_notes"],
        *question["gt_conversations"],
    ]


def _window(hits: Sequence[Any], k: int) -> dict[str, str]:
    ordered: dict[str, str] = {}
    for hit in hits:
        if isinstance(hit, str):
            item_id, status = hit, "current"
        else:
            item_id = hit["id"]
            status = hit.get("status", "current")
        if not isinstance(status, str) or status == "":
            raise ValueError("status")
        if item_id in ordered:
            continue
        ordered[item_id] = status
        if len(ordered) == k:
            break
    return ordered


def _unique(ids: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in ids:
        if item in seen:
            continue
        seen.add(item)
        ordered.append(item)
    return ordered


def _in_split(question_id: str, split: str) -> bool:
    return split == "all" or split_of(question_id) == split


def _require_k(k: int) -> int:
    if isinstance(k, bool) or not isinstance(k, int) or k < 1:
        raise ValueError("k")
    return k


__all__ = ["NOT_CURRENT", "fit_thresholds", "hit_at_k", "score_bank", "score_remember"]

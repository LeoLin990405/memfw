"""Note-section contract v1 (see README.md).

Cut the raw ranking at k before matching unique section IDs. Hit means any
gold ID, recall is the fraction covered (macro over questions). For deletes
both mean no forbidden ID. Old and forbidden exposure are independent any-ID
flags. Stale selection and degradation are per-query observations, not ID
inferences. Latency is end-to-end ms, nearest-rank p50/p90.

Span success requires any exact selected section (ID, path, heading, inclusive
1-based bounds, source SHA-256) among retrieved gold. Conditional includes only
gold hits, unconditional includes every non-delete. Explicit [] is a measured
miss. Missing/null observations propagate as not_emitted, never zero. Excluded
rows and empty denominators are not_applicable.
"""

from __future__ import annotations

import math
from dataclasses import asdict
from typing import Any

from eval.evidence_quality.cases import Question
from eval.retrieval_r0.metrics import evidence_recall, mean, percentile

MISSING = "not_emitted"
NA = "not_applicable"
RATES = (
    "hit_at_k",
    "evidence_recall_at_k",
    "span_hit_conditional_at_k",
    "span_hit_unconditional_at_k",
    "old_hit_at_k",
    "forbidden_hit_at_k",
    "stale_selected",
    "degraded",
)


def _span_hit(question: Question, top: set[str], spans: list[dict] | None) -> int | str:
    if spans is None:
        return MISSING
    if not isinstance(spans, list):
        raise ValueError("spans")
    targets = {s.id: asdict(s) for s in question.gold if s.id in top}
    incomplete = False
    for span in spans:
        if not isinstance(span, dict):
            raise ValueError("span")
        target = targets.get(span.get("id"))
        if span.get("id") is None or (target and any(span.get(key) is None for key in target)):
            incomplete = True
        elif target and (
            type(span["start"]) is int
            and type(span["end"]) is int
            and all(span[key] == value for key, value in target.items())
        ):
            return 1
    return MISSING if incomplete and targets else 0


def score(question: Question, observed: dict[str, Any], *, k: int) -> dict[str, Any]:
    """Score a normalized observation. No fallback to the gold for absent output."""
    if type(k) is not int or k <= 0:
        raise ValueError("k must be a positive integer")
    item: dict[str, Any] = {"id": question.id}
    for key in ("stale_selected", "degraded"):
        flag = observed.get(key)
        if flag is not None and not isinstance(flag, bool):
            raise ValueError(key)
        item[key] = MISSING if flag is None else int(flag)
    ms = observed.get("latency_ms")
    if ms is not None and (type(ms) not in (int, float) or not math.isfinite(ms) or ms < 0):
        raise ValueError("latency_ms")
    item["latency_ms"] = MISSING if ms is None else ms

    ranked = observed.get("ranked_ids")
    if ranked is None:
        for key in RATES:
            item.setdefault(key, MISSING)
        item["top_ids"] = MISSING
        if not question.gold:
            item["span_hit_conditional_at_k"] = item["span_hit_unconditional_at_k"] = NA
        return item
    if not isinstance(ranked, list) or not all(isinstance(i, str) and i for i in ranked):
        raise ValueError("ranked_ids")
    item["top_ids"] = ranked[:k]
    top = set(item["top_ids"])
    gold = tuple(section.id for section in question.gold)
    recall = evidence_recall(ranked, gold, question.forbidden, k=k)
    item["evidence_recall_at_k"] = recall
    item["hit_at_k"] = int(recall > 0)
    item["old_hit_at_k"] = int(bool(top.intersection(question.old)))
    item["forbidden_hit_at_k"] = int(bool(top.intersection(question.forbidden)))
    span = _span_hit(question, top, observed.get("spans")) if gold else NA
    item["span_hit_unconditional_at_k"] = span
    item["span_hit_conditional_at_k"] = span if gold and recall > 0 else NA
    return item


def summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Refuse a partial mean. Report measured and missing counts independently."""
    summary: dict[str, Any] = {"questions": len(items)}
    for key in (*RATES, "latency_ms"):
        values = [item[key] for item in items if item[key] != NA]
        measured = [value for value in values if value != MISSING]
        missing = len(values) - len(measured)
        row = {
            "n": len(measured),
            "not_emitted": missing,
            "not_applicable": len(items) - len(values),
        }
        unavailable = MISSING if missing else NA if not measured else None
        if key == "latency_ms":
            for p in (50, 90):
                row[f"p{p}"] = unavailable or percentile(measured, p)
        else:
            row["rate"] = unavailable or mean(measured)
        summary[key] = row
    return summary

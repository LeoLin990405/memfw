"""Run several arms on one bank and summarise. The summary has no question text."""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from importlib.metadata import version
from pathlib import Path
from typing import Any

from eval.banks.split import split_of
from eval.scoring.score import hit_at_k, score_remember
from eval.tool.arms import rotate, validate_arm
from eval.tool.fuse import fuse_hits
from eval.tool.stats import exact_mcnemar, percentile

_SOURCES = (
    ("overall", None),
    ("memory", "gt_memory"),
    ("notes", "gt_notes"),
    ("conversations", "gt_conversations"),
)
_TEMPORAL = frozenset({"stale", "conflict", "superseded"})
_SEGMENTS = ("encode", "retrieve", "fuse", "rerank", "total")


def fit_arm_weights(
    questions: Sequence[Mapping[str, Any]],
    arms: Sequence[Mapping[str, Any]],
    *,
    split: str,
) -> dict[str, Any]:
    """Accept caller weights on dev only. Does not search for new weights."""

    if split != "dev":
        raise ValueError("split")
    n = sum(1 for question in questions if split_of(str(question["id"])) == "dev")
    return {"split": "dev", "n": n, "weights_unchanged": True, "arms": len(list(arms))}


def run_questions(
    questions: Sequence[Mapping[str, Any]],
    arms: Sequence[Mapping[str, Any]],
    backend: Any,
    *,
    split: str,
    k: int,
    results_dir: str | Path | None = None,
    bank_version: str = "inline",
    questions_sha256: str = "",
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Score ``arms`` on the selected split. Held-out rows are not retrieved unless asked."""

    if split not in {"dev", "held-out", "all"}:
        raise ValueError("split")
    if isinstance(k, bool) or not isinstance(k, int) or k < 1:
        raise ValueError("k")
    normalised = [validate_arm(dict(arm)) for arm in arms]
    chosen = [question for question in questions if _selected(str(question["id"]), split)]
    names = [arm["name"] for arm in normalised]
    by_name = {arm["name"]: arm for arm in normalised}
    now = clock or time.perf_counter
    per_arm: dict[str, list[dict[str, Any]]] = {name: [] for name in names}
    items: list[dict[str, Any]] = []

    for index, question in enumerate(chosen):
        started = now()
        _encode(question)
        encoded = now()
        encode_ms = _ms(started, encoded)
        for name in rotate(names, index):
            arm = by_name[name]
            retrieve_started = now()
            channels = list(backend.retrieve(question, arm))
            retrieve_done = now()
            fused = fuse_hits(channels, arm, k)
            fused_done = now()
            # No external reranker is called in this version.
            rerank_done = now()
            retrieve_ms = _ms(retrieve_started, retrieve_done)
            fuse_ms = _ms(retrieve_done, fused_done)
            rerank_ms = _ms(fused_done, rerank_done)
            record = _score_one(question, fused, k)
            record["reasons"] = [
                channel["reason"] for channel in channels if channel.get("reason")
            ]
            record["timing_ms"] = {
                "encode": encode_ms,
                "retrieve": retrieve_ms,
                "fuse": fuse_ms,
                "rerank": rerank_ms,
                "total": encode_ms + retrieve_ms + fuse_ms + rerank_ms,
            }
            per_arm[name].append(record)
            items.append({"id": question["id"], "arm": name, **_public_item(record)})

    summary = _summary(chosen, normalised, per_arm, split=split, k=k, bank_version=bank_version)
    if results_dir is not None:
        _write_results(
            Path(results_dir),
            summary,
            items,
            backend,
            normalised,
            bank_version=bank_version,
            questions_sha256=questions_sha256,
        )
    return summary


def _score_one(
    question: Mapping[str, Any],
    hits: Sequence[Mapping[str, str]],
    k: int,
) -> dict[str, Any]:
    ids = [hit["id"] for hit in hits]
    current = [
        *question["gt_memory"],
        *question["gt_notes"],
        *question["gt_conversations"],
    ]
    scored: dict[str, Any] = {"hit": {}}
    for source, field in _SOURCES:
        gold = current if field is None else list(question[field])
        value = hit_at_k(ids, gold, k)
        scored["hit"][source] = None if value is None else int(value)
    if question["category"] in _TEMPORAL:
        judged = score_remember(question, hits, k=k)
        scored["remember_correct"] = int(judged["remember_correct"])
    else:
        scored["remember_correct"] = None
    return scored


def _public_item(record: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "hit_at_10": record["hit"]["overall"],
        "memory": record["hit"]["memory"],
        "notes": record["hit"]["notes"],
        "conversations": record["hit"]["conversations"],
        "remember_correct": record["remember_correct"],
    }


def _summary(
    questions: Sequence[Mapping[str, Any]],
    arms: Sequence[Mapping[str, Any]],
    per_arm: Mapping[str, list[dict[str, Any]]],
    *,
    split: str,
    k: int,
    bank_version: str,
) -> dict[str, Any]:
    arm_reports = {arm["name"]: _arm_report(per_arm[arm["name"]]) for arm in arms}
    pairs: list[dict[str, Any]] = []
    if arms:
        baseline = arms[0]["name"]
        for arm in arms[1:]:
            pairs.extend(_pairs(arm["name"], baseline, per_arm[arm["name"]], per_arm[baseline]))
    return {
        "schema": "eval-tool-v1",
        "bank_version": bank_version,
        "split": split,
        "k": k,
        "n": len(questions),
        "arms": arm_reports,
        "pairs": pairs,
    }


def _arm_report(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    reasons: Counter[str] = Counter()
    for row in rows:
        reasons.update(row["reasons"])
    timing = {
        segment: {
            "n": len(rows),
            "p50": percentile([float(row["timing_ms"][segment]) for row in rows], 50),
        }
        for segment in _SEGMENTS
        if rows
    }
    by_source = {}
    for source, _field in _SOURCES:
        if source == "overall":
            continue
        values = [row["hit"][source] for row in rows if row["hit"][source] is not None]
        block: dict[str, Any] = {"n": len(values)}
        if values:
            block["hit_at_10"] = sum(values) / len(values)
        by_source[source] = block
    overall_values = [row["hit"]["overall"] for row in rows if row["hit"]["overall"] is not None]
    return {
        "n": len(rows),
        "hit_at_10": (sum(overall_values) / len(overall_values)) if overall_values else None,
        "by_source": by_source,
        "degraded": {"count": sum(reasons.values()), "reasons": dict(reasons)},
        "timing_ms": timing,
    }


def _pairs(
    candidate: str,
    baseline: str,
    candidate_rows: Sequence[Mapping[str, Any]],
    baseline_rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    rows = []
    for source, _field in _SOURCES:
        rows.append(
            _one_pair(
                candidate,
                baseline,
                "hit_at_10",
                source,
                [row["hit"][source] for row in candidate_rows],
                [row["hit"][source] for row in baseline_rows],
            )
        )
    rows.append(
        _one_pair(
            candidate,
            baseline,
            "remember_correct",
            "remember_correct",
            [row["remember_correct"] for row in candidate_rows],
            [row["remember_correct"] for row in baseline_rows],
        )
    )
    return rows


def _one_pair(
    candidate: str,
    baseline: str,
    metric: str,
    source: str,
    candidate_bits: Sequence[int | None],
    baseline_bits: Sequence[int | None],
) -> dict[str, Any]:
    plus = 0
    minus = 0
    trials = 0
    for left, right in zip(candidate_bits, baseline_bits, strict=True):
        if left is None or right is None:
            continue
        trials += 1
        if left == 1 and right == 0:
            plus += 1
        elif left == 0 and right == 1:
            minus += 1
    pair: dict[str, Any] = {
        "candidate": candidate,
        "baseline": baseline,
        "metric": metric,
        "source": source,
        "plus": plus,
        "minus": minus,
        "n": trials,
    }
    if trials:
        pair["p_exact"] = exact_mcnemar(plus, minus)
    return pair


def _write_results(
    root: Path,
    summary: Mapping[str, Any],
    items: Sequence[Mapping[str, Any]],
    backend: Any,
    arms: Sequence[Mapping[str, Any]],
    *,
    bank_version: str,
    questions_sha256: str,
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    adapters = list(backend.adapters()) if hasattr(backend, "adapters") else []
    manifest = {
        "schema": "eval-tool-v1",
        "bank_version": bank_version,
        "questions_sha256": questions_sha256,
        "memfw_version": _memfw_version(),
        "adapters": adapters,
        "arms": arms,
    }
    (root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (root / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    lines = [
        json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for item in items
    ]
    (root / "items.jsonl").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _encode(question: Mapping[str, Any]) -> list[str]:
    return str(question["query"]).casefold().split()


def _selected(question_id: str, split: str) -> bool:
    return split == "all" or split_of(question_id) == split


def _ms(started: float, finished: float) -> float:
    return max(0.0, (finished - started) * 1000.0)


def _memfw_version() -> str:
    try:
        return version("memfw")
    except Exception:
        return ""


__all__ = ["fit_arm_weights", "run_questions"]

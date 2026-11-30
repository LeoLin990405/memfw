"""Run several arms on one bank and summarise. The summary has no question text."""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from importlib.metadata import version
from pathlib import Path
from typing import Any

from eval.banks.split import split_of
from eval.scoring.score import hit_at_k, score_remember
from eval.tool import rerank as rerank_tool
from eval.tool.ablation import ablation_block
from eval.tool.arms import rotate, validate_arm
from eval.tool.fleet import pair_block
from eval.tool.fuse import fuse_hits
from eval.tool.sources import question_split
from eval.tool.sources import summarize as source_summary
from eval.tool.stats import exact_mcnemar, percentile

_SOURCES = (
    ("overall", None),
    ("memory", "gt_memory"),
    ("notes", "gt_notes"),
    ("conversations", "gt_conversations"),
)
_TEMPORAL = ("stale", "conflict", "superseded")
_TEMPORAL_SET = frozenset(_TEMPORAL)
_SEGMENTS = ("encode", "retrieve", "fuse", "rerank", "total")
_SCHEMAS = frozenset({"eval-tool-v1", "eval-baseline-v1", "eval-fleet-arm-v1"})
_COMMIT = re.compile(r"[0-9a-f]{40}")
_BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,80}")
_SETTINGS = frozenset({"query_shape"})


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
    settings = {arm["name"]: _arm_settings(backend, arm) for arm in normalised}
    recorded = [{**arm, **settings[arm["name"]]} for arm in normalised]
    chosen = [question for question in questions if _selected(str(question["id"]), split)]
    names = [arm["name"] for arm in normalised]
    by_name = {arm["name"]: arm for arm in normalised}
    now = clock or time.perf_counter
    per_arm: dict[str, list[dict[str, Any]]] = {name: [] for name in names}
    items: list[dict[str, Any]] = []
    rerankers = {
        arm["name"]: rerank_tool.HttpRerank(arm["rerank_backend"])
        for arm in normalised
        if arm["rerank"]
    }
    texts = _doc_texts(backend) if rerankers and chosen else {}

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
            reranker = rerankers.get(name)
            if reranker is None:
                fused = fuse_hits(channels, arm, k)
                fused_done = now()
                # No external model is configured. The segment is 0, not the
                # time spent noticing that. now() still advances a scripted clock.
                now()
                rerank_ms = 0.0
            else:
                width = max(k, int(arm["rerank_backend"]["candidates"]))
                wide = fuse_hits(channels, arm, width)
                fused_done = now()
                if not wide:
                    # Empty head: the segment does not run. Record 0 and do
                    # not call the reranker. now() still advances a scripted clock.
                    fused = []
                    outcome, timed_out = "empty", False
                    now()
                    rerank_ms = 0.0
                else:
                    fused, outcome, timed_out = rerank_tool.rerank_hits(
                        reranker, str(question["query"]), wide, texts, k
                    )
                    rerank_ms = _ms(fused_done, now())
            retrieve_ms = _ms(retrieve_started, retrieve_done)
            fuse_ms = _ms(retrieve_done, fused_done)
            record = _score_one(question, fused, k)
            record["id"] = str(question["id"])
            record["reasons"] = _reasons(channels)
            record["source_split"] = question_split(question, channels, fused)
            record["timing_ms"] = {
                "encode": encode_ms,
                "retrieve": retrieve_ms,
                "fuse": fuse_ms,
                "rerank": rerank_ms,
                "total": encode_ms + retrieve_ms + fuse_ms + rerank_ms,
            }
            item = {"id": question["id"], "arm": name, **_public_item(record)}
            if reranker is not None:
                # Outcome stays on the summary record. items.jsonl is the §7 whitelist.
                record["rerank"] = outcome
                record["rerank_timeout"] = timed_out
            per_arm[name].append(record)
            items.append(item)

    summary = _summary(
        chosen,
        normalised,
        per_arm,
        split=split,
        k=k,
        bank_version=bank_version,
        schema=_schema_of(backend),
        latency_ratio=_latency_ratio(backend),
    )
    for arm in normalised:
        if arm["rerank"]:
            summary["arms"][arm["name"]]["rerank"] = _rerank_report(
                arm["rerank_backend"], per_arm[arm["name"]]
            )
    if results_dir is not None:
        _write_results(
            Path(results_dir),
            summary,
            items,
            backend,
            recorded,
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
    scored: dict[str, Any] = {"hit": {}, "category": question["category"]}
    for source, field in _SOURCES:
        gold = current if field is None else list(question[field])
        value = hit_at_k(ids, gold, k)
        scored["hit"][source] = None if value is None else int(value)
    if question["category"] in _TEMPORAL_SET:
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
    schema: str,
    latency_ratio: float | None,
) -> dict[str, Any]:
    # Settings such as ``query_shape`` go to manifest.json only. The summary
    # stays counts, rates, +N/-M, p values and timing (eval-tool-v1 section 7).
    arm_reports = {arm["name"]: _arm_report(per_arm[arm["name"]]) for arm in arms}
    pairs: list[dict[str, Any]] = []
    if arms:
        baseline = arms[0]["name"]
        for arm in arms[1:]:
            pairs.extend(_pairs(arm["name"], baseline, per_arm[arm["name"]], per_arm[baseline]))
    report: dict[str, Any] = {
        "schema": schema,
        "bank_version": bank_version,
        "split": split,
        "k": k,
        "n": len(questions),
        "arms": arm_reports,
        "pairs": pairs,
        "by_source": source_summary([arm["name"] for arm in arms], per_arm),
    }
    if schema == "eval-fleet-arm-v1":
        report.update(pair_block(list(arms), dict(per_arm), latency_ratio))
    block = ablation_block(per_arm, split=split)
    if block is not None:
        report["ablation"] = block
    return report


def _arm_report(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    reasons: Counter[str] = Counter()
    for row in rows:
        reasons.update(row["reasons"])
    timing = {
        segment: {
            "n": len(rows),
            "p50": percentile([float(row["timing_ms"][segment]) for row in rows], 50),
            "p90": percentile([float(row["timing_ms"][segment]) for row in rows], 90),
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
        "remember_correct": _remember(rows),
        "degraded": {"count": sum(reasons.values()), "reasons": dict(reasons)},
        "timing_ms": timing,
    }


def _rerank_report(config: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    outcomes = Counter(str(row["rerank"]) for row in rows)
    reasons = {
        code: outcomes[code] for code in ("reranker_error", "reranker_invalid") if outcomes[code]
    }
    fallback = sum(reasons.values())
    return {
        "config": dict(config),
        # True only when every question that had candidates was reranked. A
        # rerank-on vs rerank-off comparison is only a model comparison then.
        "complete": fallback == 0,
        "n": len(rows),
        "applied": outcomes["applied"],
        "empty": outcomes["empty"],
        "fallback": fallback,
        "timeout": sum(1 for row in rows if row["rerank_timeout"]),
        "reasons": reasons,
    }


def _doc_texts(backend: Any) -> dict[str, str]:
    """Bank text by eval id, from the backend's own loaded documents."""

    docs = getattr(backend, "docs", None)
    if docs is None:
        docs = getattr(getattr(backend, "kernel", None), "docs", None)
    if not isinstance(docs, list):
        raise ValueError("rerank_text")
    return {str(doc["id"]): str(doc["text"]) for doc in docs}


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
        "schema": summary["schema"],
        "bank_version": bank_version,
        "questions_sha256": questions_sha256,
        "memfw_version": _memfw_version(),
        "adapters": adapters,
        "arms": list(arms),
    }
    manifest.update(_provenance(backend))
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


def _remember(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Rate of remember-correct over stale, conflict, and superseded questions."""

    by_category: dict[str, dict[str, Any]] = {}
    total_n = 0
    total_hits = 0
    for name in _TEMPORAL:
        values = [
            int(row["remember_correct"])
            for row in rows
            if row.get("category") == name and row["remember_correct"] is not None
        ]
        if not values:
            continue
        hits = sum(values)
        total_n += len(values)
        total_hits += hits
        by_category[name] = {"n": len(values), "rate": hits / len(values)}
    report: dict[str, Any] = {"n": total_n, "by_category": by_category}
    if total_n:
        report["rate"] = total_hits / total_n
    return report


def _reasons(channels: Sequence[Mapping[str, Any]]) -> list[str]:
    found: list[str] = []
    for channel in channels:
        one = channel.get("reason")
        if isinstance(one, str) and one:
            found.append(one)
        extra = channel.get("reasons")
        if isinstance(extra, list):
            found.extend(item for item in extra if isinstance(item, str) and item)
    return found


def _arm_settings(backend: Any, arm: Mapping[str, Any]) -> dict[str, str]:
    """Settings the backend applied to one arm. Only ``query_shape`` today.

    A backend without ``arm_settings`` has no kernel, so an arm that asks for
    a query shape there is refused rather than silently ignored.
    """

    method = getattr(backend, "arm_settings", None)
    if not callable(method):
        if "query_shape" in arm:
            raise ValueError("query_shape_backend")
        return {}
    raw = method(dict(arm))
    if not isinstance(raw, dict) or set(raw) - _SETTINGS:
        raise ValueError("arm_settings")
    if not all(isinstance(value, str) for value in raw.values()):
        raise ValueError("arm_settings")
    return dict(raw)


def _latency_ratio(backend: Any) -> float | None:
    method = getattr(backend, "latency_ratio", None)
    if not callable(method):
        return None
    value = method()
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("latency_ratio")
    return float(value)


def _schema_of(backend: Any) -> str:
    method = getattr(backend, "result_schema", None)
    if not callable(method):
        return "eval-tool-v1"
    name = method()
    if name not in _SCHEMAS:
        raise ValueError("schema")
    return str(name)


def _provenance(backend: Any) -> dict[str, str]:
    method = getattr(backend, "provenance", None)
    if not callable(method):
        return {}
    raw = method()
    if not isinstance(raw, dict) or set(raw) - {"git_branch", "git_commit"}:
        raise ValueError("provenance")
    branch = raw.get("git_branch", "")
    commit = raw.get("git_commit", "")
    if not isinstance(branch, str) or not isinstance(commit, str):
        raise ValueError("provenance")
    if branch and _BRANCH.fullmatch(branch) is None:
        raise ValueError("provenance")
    if commit and _COMMIT.fullmatch(commit) is None:
        raise ValueError("provenance")
    return {"git_branch": branch, "git_commit": commit}


def _memfw_version() -> str:
    try:
        return version("memfw")
    except Exception:
        return ""


__all__ = ["fit_arm_weights", "run_questions"]

"""Dev-only search over fusion weights and the memory floor (fusion-tuning-v1).

Each dev question is retrieved once with the base arm; every candidate is a
re-fusion of those channel lists. Held-out ids are refused before any
retrieval. ``accept`` scores one recommendation on held-out and adds Holm
correction. Nothing here writes a default value.

``zero_flip`` is an opt-in gate: every question the baseline got right must
stay right in the candidate. ``accept(..., zero_flip=True)`` adds it to the
verdict, and ``python -m eval.tool.tuning zero-flip`` compares two
``items.jsonl`` files from ``eval.tool run``. Without the option, ``accept`` and
the ``eval.tool.tune`` command line are unchanged.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import sys
from collections.abc import Iterable, Mapping, Sequence
from fractions import Fraction
from importlib.metadata import version
from pathlib import Path
from typing import Any, NoReturn

from eval.banks.split import split_of
from eval.tool.arms import validate_arm
from eval.tool.fuse import RRF_K, apply_memory_floor, fuse_hits
from eval.tool.runner import _score_one
from eval.tool.stats import exact_mcnemar

SCHEMA = "fusion-tuning-v1"
ACCEPT_SCHEMA = "fusion-tuning-v1-acceptance"
CHANNELS = ("memory", "bm25s", "qdrant")
SOURCES = ("memory", "notes", "conversations")
DEFAULT_GRID: dict[str, list[Any]] = {
    "weights": [0, 0.5, 1, 2, 4],
    "source_weights": [1],
    "memory_floor": [None, 1, 2, 3, 5, 7],
}
MAX_GRID = 20000
MAX_PASSES = 10
ALPHA = 0.05
_PREFIX = (("mem:", "memory"), ("kh:", "notes"), ("conv:", "conversations"))
_METRICS = (
    ("hit_at_10", "overall"),
    ("hit_at_10", "memory"),
    ("hit_at_10", "notes"),
    ("hit_at_10", "conversations"),
    ("remember_correct", "remember_correct"),
)


def source_of(item_id: str) -> str:
    """Source of a hit id by prefix. Unknown prefixes are ``other``."""

    for prefix, name in _PREFIX:
        if item_id.startswith(prefix):
            return name
    return "other"


def _number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def validate_grid(grid: Mapping[str, Any] | None, k: int) -> dict[str, list[Any]]:
    """Return a normalised grid or raise ``ValueError("invalid_grid")``."""

    if grid is not None and not isinstance(grid, Mapping):
        raise ValueError("invalid_grid")
    raw = dict(DEFAULT_GRID if grid is None else grid)
    if set(raw) - set(DEFAULT_GRID):
        raise ValueError("invalid_grid")
    out: dict[str, list[Any]] = {}
    for key, default in DEFAULT_GRID.items():
        values = raw.get(key, default)
        if grid is None and key == "memory_floor":
            # The default floors stop at 7; a smaller k keeps only those that fit.
            values = [value for value in values if value is None or value <= k]
        if not isinstance(values, list) or not values:
            raise ValueError("invalid_grid")
        clean: list[Any] = []
        for value in values:
            if key == "memory_floor":
                ok = value is None or (
                    not isinstance(value, bool) and isinstance(value, int) and 1 <= value <= k
                )
                item = value
            elif key == "weights":
                ok = _number(value) and value >= 0
                item = float(value) if ok else None
            else:
                ok = _number(value) and value > 0
                item = float(value) if ok else None
            if not ok:
                raise ValueError("invalid_grid")
            if item not in clean:
                clean.append(item)
        out[key] = clean
    return out


def neutral_config(base_arm: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "fusion": "rrf",
        "weights": {name: 1.0 for name in CHANNELS if base_arm[name]},
        "source_weights": {name: 1.0 for name in SOURCES},
        "memory_floor": None,
    }


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _distance(config: Mapping[str, Any]) -> Fraction:
    total = Fraction(0)
    for value in config["weights"].values():
        total += abs(Fraction(value) - 1)
    for value in config["source_weights"].values():
        total += abs(Fraction(value) - 1)
    return total + (config["memory_floor"] or 0)


def _lists(channels: Sequence[Mapping[str, Any]]) -> tuple[list[tuple[str, list[str]]], dict]:
    lists: list[tuple[str, list[str]]] = []
    status: dict[str, str] = {}
    for channel in channels:
        ids: list[str] = []
        for hit in channel.get("hits", []):
            ids.append(hit["id"])
            status.setdefault(hit["id"], hit.get("status") or "current")
        lists.append((channel["name"], ids))
    return lists, status


def fuse_tuned(
    channels: Sequence[Mapping[str, Any]],
    config: Mapping[str, Any],
    limit: int,
) -> list[dict[str, str]]:
    """Weighted RRF with a per-source multiplier, then the memory floor."""

    lists, status = _lists(channels)
    weights = config.get("weights") or {}
    sources = config.get("source_weights") or {}
    scores: dict[str, float] = {}
    best_rank: dict[str, int] = {}
    first_channel: dict[str, int] = {}
    for order, (name, ids) in enumerate(lists):
        weight = float(weights.get(name, 1.0))
        if weight < 0:
            raise ValueError("invalid_weight")
        seen: set[str] = set()
        rank = 0
        for item in ids:
            if item in seen:
                continue
            seen.add(item)
            rank += 1
            scores[item] = scores.get(item, 0.0) + weight / (RRF_K + rank)
            best_rank[item] = min(best_rank.get(item, rank), rank)
            first_channel.setdefault(item, order)
    final = {
        item: float(sources.get(source_of(item), 1.0)) * value for item, value in scores.items()
    }
    ordered = sorted(
        final,
        key=lambda item: (-final[item], best_rank[item], first_channel[item], item),
    )
    floor = config.get("memory_floor")
    if floor is not None:
        ordered = apply_memory_floor(lists, ordered, floor, limit)
    else:
        ordered = ordered[:limit]
    return [{"id": item, "status": status.get(item, "current")} for item in ordered]


def _fuse(channels: Sequence[Mapping[str, Any]], arm_or_config: Mapping[str, Any], k: int):
    if arm_or_config.get("fusion") == "fill":
        return fuse_hits(list(channels), arm_or_config, k)
    return fuse_tuned(channels, arm_or_config, k)


class _Evaluator:
    """Scores configs on fixed (question, channels) rows. Results are cached."""

    def __init__(self, rows: list[tuple[Mapping[str, Any], list]], k: int) -> None:
        self.rows = rows
        self.k = k
        self.cache: dict[str, dict[str, Any]] = {}

    def score(self, config: Mapping[str, Any], key: str | None = None) -> dict[str, Any]:
        cache_key = key or _canonical(config)
        if cache_key in self.cache:
            return self.cache[cache_key]
        bits: list[dict[str, Any]] = []
        mrr = Fraction(0)
        for question, channels in self.rows:
            hits = _fuse(channels, config, self.k)
            record = _score_one(question, hits, self.k)
            bits.append({**record["hit"], "remember_correct": record["remember_correct"]})
            gold = {*question["gt_memory"], *question["gt_notes"], *question["gt_conversations"]}
            for rank, hit in enumerate(hits[: self.k], start=1):
                if hit["id"] in gold:
                    mrr += Fraction(1, rank)
                    break
        result = _summarise(bits, mrr)
        self.cache[cache_key] = result
        return result


def _summarise(bits: list[dict[str, Any]], mrr: Fraction) -> dict[str, Any]:
    def count(field: str) -> tuple[int, int]:
        values = [row[field] for row in bits if row[field] is not None]
        return len(values), sum(values)

    by_source = {}
    rates: list[Fraction] = []
    for name in SOURCES:
        n, hit = count(name)
        by_source[name] = {"n": n, "hit": hit}
        if n:
            rates.append(Fraction(hit, n))
    n_o, h_o = count("overall")
    n_r, h_r = count("remember_correct")
    macro = sum(rates, Fraction(0)) / len(rates) if rates else Fraction(0)
    return {
        "bits": bits,
        "overall": {"n": n_o, "hit": h_o},
        "by_source": by_source,
        "remember": {"n": n_r, "hit": h_r},
        "macro": macro,
        "mrr": mrr,
    }


def _feasible(score: Mapping[str, Any], base: Mapping[str, Any]) -> bool:
    for name in SOURCES:
        if base["by_source"][name]["n"] and (
            score["by_source"][name]["hit"] < base["by_source"][name]["hit"]
        ):
            return False
    return (
        score["overall"]["hit"] >= base["overall"]["hit"]
        and score["remember"]["hit"] >= base["remember"]["hit"]
    )


def _key5(score: Mapping[str, Any], base: Mapping[str, Any]) -> tuple:
    return (
        _feasible(score, base),
        score["macro"],
        score["overall"]["hit"],
        score["remember"]["hit"],
        score["mrr"],
    )


def _better(
    left: tuple[Mapping[str, Any], Mapping[str, Any]],
    right: tuple[Mapping[str, Any], Mapping[str, Any]],
    base: Mapping[str, Any],
) -> bool:
    """True when config ``left`` beats ``right`` on all seven keys of section 3."""

    (lconf, lscore), (rconf, rscore) = left, right
    lk = (*_key5(lscore, base), -_distance(lconf))
    rk = (*_key5(rscore, base), -_distance(rconf))
    if lk != rk:
        return lk > rk
    return _canonical(lconf) < _canonical(rconf)


def _dimensions(base_arm: Mapping[str, Any], grid: Mapping[str, list[Any]]):
    dims: list[tuple[str, str | None, list[Any]]] = []
    for name in CHANNELS:
        if base_arm[name]:
            dims.append(("weights", name, grid["weights"]))
    for name in SOURCES:
        dims.append(("source_weights", name, grid["source_weights"]))
    dims.append(("memory_floor", None, grid["memory_floor"]))
    return dims


def _with(config: Mapping[str, Any], field: str, name: str | None, value: Any) -> dict[str, Any]:
    new = {
        "fusion": "rrf",
        "weights": dict(config["weights"]),
        "source_weights": dict(config["source_weights"]),
        "memory_floor": config["memory_floor"],
    }
    if name is None:
        new[field] = value
    else:
        new[field][name] = value
    return new


def _coordinate(evaluator: _Evaluator, start: dict, dims, base_score) -> tuple[dict, int]:
    current = start
    current_score = evaluator.score(current)
    passes = 0
    for _ in range(MAX_PASSES):
        passes += 1
        moved = False
        for field, name, values in dims:
            for value in values:
                candidate = _with(current, field, name, value)
                score = evaluator.score(candidate)
                if _better((candidate, score), (current, current_score), base_score):
                    current, current_score, moved = candidate, score, True
        if not moved:
            break
    return current, passes


def _grid_size(dims) -> int:
    size = 1
    for _field, _name, values in dims:
        size *= len(values)
    return size


def _exhaustive(evaluator: _Evaluator, start: dict, dims, base_score) -> dict:
    if _grid_size(dims) > MAX_GRID:
        raise ValueError("grid_too_large")
    best = start
    best_score = evaluator.score(start)
    for combo in itertools.product(*(values for _f, _n, values in dims)):
        candidate = start
        for (field, name, _values), value in zip(dims, combo, strict=True):
            candidate = _with(candidate, field, name, value)
        score = evaluator.score(candidate)
        if _better((candidate, score), (best, best_score), base_score):
            best, best_score = candidate, score
    return best


def _check_ids(questions: Iterable[Mapping[str, Any]], refuse: str, reason: str) -> list:
    rows = list(questions)
    for question in rows:
        if split_of(str(question["id"])) == refuse:
            raise ValueError(reason)
    return rows


def _retrieve(rows, backend, arm) -> list[tuple[Mapping[str, Any], list]]:
    return [(question, list(backend.retrieve(question, arm))) for question in rows]


def _public_score(score: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "overall": dict(score["overall"]),
        "by_source": {name: dict(value) for name, value in score["by_source"].items()},
        "remember": dict(score["remember"]),
        "macro": float(score["macro"]),
        "mrr": float(score["mrr"]),
    }


def _pairs(candidate: Mapping[str, Any], baseline: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for metric, field in _METRICS:
        plus = minus = trials = 0
        for left, right in zip(
            (row[field] for row in candidate["bits"]),
            (row[field] for row in baseline["bits"]),
            strict=True,
        ):
            if left is None or right is None:
                continue
            trials += 1
            if left == 1 and right == 0:
                plus += 1
            elif left == 0 and right == 1:
                minus += 1
        pair: dict[str, Any] = {
            "metric": metric,
            "source": field,
            "plus": plus,
            "minus": minus,
            "n": trials,
        }
        if trials:
            pair["p_exact"] = exact_mcnemar(plus, minus)
        rows.append(pair)
    return rows


def _arm_from(base_arm: Mapping[str, Any], config: Mapping[str, Any] | None) -> dict[str, Any]:
    if config is None:
        arm = dict(base_arm)
        arm["name"] = "tuned"
        return validate_arm(arm)
    arm = {
        "name": "tuned",
        "memory": base_arm["memory"],
        "bm25s": base_arm["bm25s"],
        "qdrant": base_arm["qdrant"],
        "multihop": base_arm["multihop"],
        "fusion": "rrf",
        "weights": dict(config["weights"]),
        "rerank": base_arm["rerank"],
    }
    if config["memory_floor"] is not None:
        arm["memory_floor"] = config["memory_floor"]
    return validate_arm(arm)


def fingerprint_of(payload: Mapping[str, Any]) -> str:
    body = {key: value for key, value in payload.items() if key != "fingerprint"}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def _provenance(backend: Any) -> dict[str, str]:
    method = getattr(backend, "provenance", None)
    raw = method() if callable(method) else {}
    raw = raw if isinstance(raw, dict) else {}
    return {
        "git_branch": str(raw.get("git_branch", "")),
        "git_commit": str(raw.get("git_commit", "")),
    }


def _memfw_version() -> str:
    try:
        return version("memfw")
    except Exception:
        return ""


def fit_fusion(
    questions: Iterable[Mapping[str, Any]],
    backend: Any,
    base_arm: Mapping[str, Any],
    *,
    split: str,
    k: int = 10,
    grid: Mapping[str, Any] | None = None,
    search: str = "auto",
    bank_version: str = "inline",
    questions_sha256: str = "",
) -> dict[str, Any]:
    """Search weights and floor on dev rows only. Returns the recommendation."""

    if split != "dev":
        raise ValueError("split")
    if isinstance(k, bool) or not isinstance(k, int) or k < 1:
        raise ValueError("k")
    if search not in {"auto", "coordinate", "grid"}:
        raise ValueError("search")
    base = validate_arm(dict(base_arm))
    clean_grid = validate_grid(grid, k)
    rows = _check_ids(questions, "held-out", "held_out_id")
    evaluator = _Evaluator(_retrieve(rows, backend, base), k)
    base_score = evaluator.score(base, key="__base__")
    dims = _dimensions(base, clean_grid)
    start = neutral_config(base)
    requested = search
    if search == "auto":
        search = "grid" if _grid_size(dims) <= MAX_GRID else "coordinate"
    if search == "grid":
        best = _exhaustive(evaluator, start, dims, base_score)
        passes = 1
    else:
        best, passes = _coordinate(evaluator, start, dims, base_score)
    best_score = evaluator.score(best)
    changed = _key5(best_score, base_score) > _key5(base_score, base_score)
    chosen_score = best_score if changed else base_score
    source_weights = dict(best["source_weights"]) if changed else dict(start["source_weights"])
    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "bank_version": bank_version,
        "questions_sha256": questions_sha256,
        "split": "dev",
        "n": len(rows),
        "k": k,
        "base_arm": base,
        "grid": clean_grid,
        "search": {
            "method": search,
            "requested": requested,
            "evaluated": len(evaluator.cache) - 1,
            "passes": passes,
        },
        "baseline": _public_score(base_score),
        "recommended_scores": _public_score(chosen_score),
        "recommended": {
            "arm": _arm_from(base, best if changed else None),
            "source_weights": source_weights,
        },
        "requires_source_weights": any(value != 1.0 for value in source_weights.values()),
        "changed": changed,
        "dev_pairs": _pairs(chosen_score, base_score),
        "dev_pairs_selection_biased": True,
        "memfw_version": _memfw_version(),
        **_provenance(backend),
    }
    payload["fingerprint"] = fingerprint_of(payload)
    return payload


def holm(pvalues: Sequence[float]) -> list[float]:
    """Holm step-down adjusted p-values, monotone and capped at 1."""

    count = len(pvalues)
    order = sorted(range(count), key=lambda index: (pvalues[index], index))
    adjusted = [0.0] * count
    running = 0.0
    for position, index in enumerate(order):
        value = min(1.0, (count - position) * float(pvalues[index]))
        running = max(running, value)
        adjusted[index] = running
    return adjusted


def restrict_aliases(backend: Any, split: str) -> None:
    """Keep only alias items whose question is in ``split``. Items without an id stay."""

    items = getattr(backend, "aliases", None)
    if not isinstance(items, list):
        return
    backend.aliases = [
        item
        for item in items
        if not isinstance(item, Mapping)
        or "question_id" not in item
        or split_of(str(item["question_id"])) == split
    ]


def held_out_key(question_ids: Iterable[str]) -> str:
    """Order-free fingerprint of a held-out set: sha256 of the sorted ids."""

    ids = sorted({str(item) for item in question_ids})
    return hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest()


def held_out_marks(questions: Iterable[Mapping[str, Any]]) -> dict[str, list[str]]:
    """Per-question hashes of a held-out set: one list for ids, one for queries.

    The ledger refuses any overlap, so dropping or renaming one question does
    not make the rest of the set new. Only hashes are stored.
    """

    def digest(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    rows = list(questions)
    return {
        "ids": sorted({digest(str(row["id"])) for row in rows}),
        "queries": sorted({digest(" ".join(str(row["query"]).casefold().split())) for row in rows}),
    }


def _check_structure(recommendation: Mapping[str, Any]) -> None:
    k = recommendation.get("k")
    if isinstance(k, bool) or not isinstance(k, int) or k < 1:
        raise ValueError("recommendation")
    try:
        base = validate_arm(dict(recommendation["base_arm"]))
        recommended = recommendation["recommended"]
        arm = validate_arm(dict(recommended["arm"]))
        sources = recommended["source_weights"]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("recommendation") from exc
    for flag in ("memory", "bm25s", "qdrant", "multihop", "rerank"):
        if arm[flag] != base[flag]:
            raise ValueError("recommendation")
    if set(arm["weights"]) - {name for name in CHANNELS if base[name]}:
        raise ValueError("recommendation")
    if not all(_number(value) for value in arm["weights"].values()):
        raise ValueError("recommendation")
    floor = arm.get("memory_floor")
    if floor is not None and not 1 <= floor <= k:
        raise ValueError("recommendation")
    if not isinstance(sources, Mapping) or set(sources) != set(SOURCES):
        raise ValueError("recommendation")
    if not all(_number(value) and value > 0 for value in sources.values()):
        raise ValueError("recommendation")
    if arm["fusion"] != "rrf":
        # fill ignores weights and source weights. Only the unchanged base arm
        # may be fill, so the file never names a config that is not applied.
        same = {key: value for key, value in arm.items() if key != "name"}
        if same != {key: value for key, value in base.items() if key != "name"}:
            raise ValueError("recommendation")
        if any(value != 1.0 for value in sources.values()):
            raise ValueError("recommendation")


def check_recommendation(
    recommendation: Mapping[str, Any], questions_sha256: str | None = None
) -> None:
    if not isinstance(recommendation, Mapping) or recommendation.get("schema") != SCHEMA:
        raise ValueError("recommendation")
    if recommendation.get("split") != "dev":
        raise ValueError("recommendation")
    if fingerprint_of(recommendation) != recommendation.get("fingerprint"):
        raise ValueError("fingerprint")
    if questions_sha256 is not None and questions_sha256 != recommendation.get("questions_sha256"):
        raise ValueError("bank_mismatch")
    _check_structure(recommendation)


def accept(
    questions: Iterable[Mapping[str, Any]],
    backend: Any,
    recommendation: Mapping[str, Any],
    *,
    split: str,
    questions_sha256: str | None = None,
    zero_flip: bool = False,
) -> dict[str, Any]:
    """Score a frozen recommendation on held-out rows.

    The once-per-held-out-set rule lives in the CLI ledger, not here.
    ``zero_flip=True`` adds the zero-flip gate (see :func:`zero_flip`) as
    ``verdict["zero_flip"]`` plus a ``zero_flip`` block. Left false, the
    payload is the same as before the option existed.
    """

    if split != "held-out":
        raise ValueError("split")
    check_recommendation(recommendation, questions_sha256)
    k = int(recommendation["k"])
    base = validate_arm(dict(recommendation["base_arm"]))
    arm = validate_arm(dict(recommendation["recommended"]["arm"]))
    config: dict[str, Any] = dict(arm)
    config["source_weights"] = dict(recommendation["recommended"]["source_weights"])
    config["memory_floor"] = arm.get("memory_floor")
    rows = _check_ids(questions, "dev", "dev_id")
    evaluator = _Evaluator(_retrieve(rows, backend, base), k)
    base_score = evaluator.score(base, key="__base__")
    tuned_score = evaluator.score(config, key="__tuned__")
    pairs = [pair for pair in _pairs(tuned_score, base_score) if pair["n"]]
    for pair, adjusted in zip(pairs, holm([pair["p_exact"] for pair in pairs]), strict=True):
        pair["p_holm"] = adjusted
    verdict = {
        "no_regression": not any(
            pair["minus"] > pair["plus"] and pair["p_holm"] < ALPHA for pair in pairs
        ),
        "improved": any(pair["plus"] > pair["minus"] and pair["p_holm"] < ALPHA for pair in pairs),
        # Raw direction, no test: true when any metric lost more than it gained.
        "any_minus_gt_plus": any(pair["minus"] > pair["plus"] for pair in pairs),
    }
    payload = {
        "schema": ACCEPT_SCHEMA,
        "fingerprint": recommendation["fingerprint"],
        "bank_version": recommendation["bank_version"],
        "questions_sha256": recommendation["questions_sha256"],
        "split": "held-out",
        "n": len(rows),
        "k": k,
        "baseline": _public_score(base_score),
        "recommended_scores": _public_score(tuned_score),
        "pairs": pairs,
        "alpha": ALPHA,
        "verdict": verdict,
    }
    if zero_flip:
        gate = _zero_flip_bits(rows, base_score["bits"], tuned_score["bits"])
        payload["zero_flip"] = gate
        verdict["zero_flip"] = gate["pass"]
    return payload


# --------------------------------------------------------------------------- zero_flip

ZERO_FLIP_METRICS = ("hit_at_10", "remember_correct")
# accept() keeps the per-question overall hit under "overall".
_BIT_FIELD = {"hit_at_10": "overall", "remember_correct": "remember_correct"}


def _judged(value: Any) -> int | None:
    """A per-question metric is 1, 0 or None (not judged). Anything else is refused."""

    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value not in (0, 1):
        raise ValueError("metric_value")
    return value


def _by_id(rows: Iterable[Any], metrics: Sequence[str]) -> dict[str, dict[str, int | None]]:
    table: dict[str, dict[str, int | None]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("question_id")
        qid = row.get("id")
        if not isinstance(qid, str) or not qid:
            raise ValueError("question_id")
        if qid in table:
            raise ValueError("duplicate_id")
        if any(metric not in row for metric in metrics):
            raise ValueError("metric_value")
        table[qid] = {metric: _judged(row[metric]) for metric in metrics}
    return table


def zero_flip(
    baseline: Iterable[Mapping[str, Any]],
    candidate: Iterable[Mapping[str, Any]],
    *,
    metrics: Sequence[str] = ZERO_FLIP_METRICS,
) -> dict[str, Any]:
    """Zero-flip gate: every question the baseline got right stays right.

    Rows are paired by ``id`` (the ``items.jsonl`` shape of ``eval.tool run``:
    ``{"id", "hit_at_10", "remember_correct", ...}``). For each metric, a
    question whose baseline value is 1 flips when the candidate value is not 1
    (0, or None: a judgement the candidate lost fails closed). Baseline 0 or
    None does not take part. Both sides must hold the same ids, once each, and
    at least one question. Per-source hits are not part of the gate: the
    question counts as right when its overall hit (and, for temporal
    questions, remember-correct) holds.
    """

    names = list(metrics)
    if not names or len(set(names)) != len(names) or set(names) - set(ZERO_FLIP_METRICS):
        raise ValueError("metrics")
    left = _by_id(baseline, names)
    right = _by_id(candidate, names)
    if set(left) != set(right):
        raise ValueError("id_mismatch")
    if not left:
        # No question at all is no evidence: refuse instead of passing.
        raise ValueError("items_empty")
    by_metric: dict[str, list[str]] = {name: [] for name in names}
    protected = 0
    for qid in sorted(left):
        if any(left[qid][name] == 1 for name in names):
            protected += 1
        for name in names:
            if left[qid][name] == 1 and right[qid][name] != 1:
                by_metric[name].append(qid)
    flips = sorted({qid for ids in by_metric.values() for qid in ids})
    return {
        "gate": "zero_flip",
        "metrics": names,
        "n": len(left),
        "baseline_correct": protected,
        "flips": flips,
        "by_metric": by_metric,
        "pass": not flips,
    }


def _zero_flip_bits(
    rows: Sequence[Mapping[str, Any]],
    base_bits: Sequence[Mapping[str, Any]],
    tuned_bits: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    def table(bits: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        return [
            {"id": str(question["id"]), **{m: bit[_BIT_FIELD[m]] for m in ZERO_FLIP_METRICS}}
            for question, bit in zip(rows, bits, strict=True)
        ]

    return zero_flip(table(base_bits), table(tuned_bits))


def _reject_constant(_token: str) -> NoReturn:
    raise ValueError("items_invalid_json")


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _value in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("items_invalid_json")
    return dict(pairs)


def _same_file(left: Path, right: Path) -> bool:
    try:
        return left.samefile(right)
    except OSError:
        return False


def _run_meta(path: Path) -> tuple[tuple[Any, ...], Mapping[str, Any]] | None:
    """Bank identity and summary of a run: ``manifest.json`` and ``summary.json``
    next to the items.

    None when neither file is there (a bare items file); ValueError when one
    is there but unreadable or incomplete.
    """

    path = path.resolve()  # a symlink to a run's items.jsonl is that run
    if path.is_dir():
        root = path
    elif path.name == "items.jsonl" or _same_file(path, path.parent / "items.jsonl"):
        # The second test catches ITEMS.jsonl on a case-insensitive file system.
        root = path.parent
    else:
        # Another file name inside a results directory must not borrow that
        # directory's identity.
        return None
    manifest_path, summary_path = root / "manifest.json", root / "summary.json"
    if not manifest_path.exists() and not summary_path.exists():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        meta = (
            manifest["bank_version"],
            manifest["questions_sha256"],
            summary["k"],
            summary["split"],
        )
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError):
        raise ValueError("run_meta_invalid") from None
    bank, sha, k, split = meta
    strings = all(isinstance(value, str) and value for value in (bank, sha, split))
    if not strings or isinstance(k, bool) or not isinstance(k, int):
        raise ValueError("run_meta_invalid")
    if not isinstance(summary, Mapping):
        raise ValueError("run_meta_invalid")
    return meta, summary


def _count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("run_meta_invalid")
    return value


def _check_complete(rows: Sequence[Mapping[str, Any]], summary: Mapping[str, Any]) -> None:
    """A verified run directory must hold every question of every arm it names.

    ``summary.json`` says how many questions the run scored (``n``) and which
    arms it ran (``arms``, each with its own ``n``). Per arm, ``items.jsonl``
    must hold exactly ``n`` rows with ``n`` distinct ids, and every arm the
    same ids; the arms in the items must be the arms in the summary. A file
    cut short (or with rows of an arm removed) is ``items_incomplete``: a
    truncated pair would otherwise pass on the few questions left.
    """

    arms = summary.get("arms")
    if not isinstance(arms, Mapping) or not arms:
        raise ValueError("run_meta_invalid")
    n = _count(summary.get("n"))
    per_arm: dict[str, list[str]] = {}
    for row in rows:
        qid = row.get("id")
        if not isinstance(qid, str) or not qid:
            raise ValueError("question_id")
        per_arm.setdefault(str(row["arm"]), []).append(qid)
    if set(per_arm) != {str(name) for name in arms}:
        raise ValueError("items_incomplete")
    expected: set[str] | None = None
    for name, report in arms.items():
        if not isinstance(report, Mapping):
            raise ValueError("run_meta_invalid")
        ids = per_arm[str(name)]
        if _count(report.get("n")) != n or len(ids) != n or len(set(ids)) != n:
            raise ValueError("items_incomplete")
        if expected is None:
            expected = set(ids)
        elif set(ids) != expected:
            raise ValueError("items_incomplete")


def _same_bank(
    baseline: Path,
    candidate: Path,
    allow_unverified: bool,
    rows: tuple[Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]]],
) -> None:
    left, right = _run_meta(baseline), _run_meta(candidate)
    # A side that carries a run identity is checked for completeness even when
    # the other side is a bare file and --allow-unverified-bank is given.
    for meta, side_rows in ((left, rows[0]), (right, rows[1])):
        if meta is not None:
            _check_complete(side_rows, meta[1])
    if left is None or right is None:
        if not allow_unverified:
            raise ValueError("bank_unverified")
        return
    if left[0] != right[0]:
        raise ValueError("bank_mismatch")


def _read_rows(path: Path) -> list[dict[str, Any]]:
    """Every row (all arms) of an ``items.jsonl`` file or a results directory."""

    target = path / "items.jsonl" if path.is_dir() else path
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ValueError("items_missing") from None
    except (OSError, UnicodeDecodeError):
        raise ValueError("items_unreadable") from None
    rows: list[Any] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            rows.append(
                json.loads(line, parse_constant=_reject_constant, object_pairs_hook=_unique_keys)
            )
        except json.JSONDecodeError:
            raise ValueError("items_invalid_json") from None
    if not all(isinstance(row, Mapping) for row in rows):
        raise ValueError("question_id")
    if not all(isinstance(row.get("arm"), str) for row in rows):
        raise ValueError("arm_invalid")
    return rows


def _select_arm(rows: list[dict[str, Any]], arm: str | None) -> list[dict[str, Any]]:
    """Rows of one arm; ``arm`` may be omitted only when there is one arm."""

    arms = sorted({row["arm"] for row in rows})
    if arm is None:
        if len(arms) > 1:
            raise ValueError("arm_required")
        return rows
    if arm not in arms:
        raise ValueError("arm_missing")
    return [row for row in rows if row["arm"] == arm]


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        raise SystemExit(2)


def main(argv: list[str] | None = None) -> int:
    """``zero-flip``: exit 0 when no question flipped, 1 when one did, 2 on bad input.

    Both sides must come from the same bank, k and split: the ``manifest.json``
    and ``summary.json`` beside each ``items.jsonl`` are compared. A bare items
    file without them is refused unless ``--allow-unverified-bank`` is given.
    A side with them must also be complete: every arm holds ``summary.n``
    distinct questions (else ``items_incomplete``, exit 2).
    """

    parser = _Parser(prog="python -m eval.tool.tuning", description="zero_flip gate")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    gate = sub.add_parser("zero-flip")
    gate.add_argument("--baseline", type=Path, required=True)
    gate.add_argument("--candidate", type=Path, required=True)
    gate.add_argument("--baseline-arm")
    gate.add_argument("--candidate-arm")
    gate.add_argument("--allow-unverified-bank", action="store_true")
    args = parser.parse_args(argv)
    try:
        base_rows = _read_rows(args.baseline)
        cand_rows = _read_rows(args.candidate)
        baseline = _select_arm(base_rows, args.baseline_arm)
        candidate = _select_arm(cand_rows, args.candidate_arm)
        _same_bank(
            args.baseline,
            args.candidate,
            args.allow_unverified_bank,
            (base_rows, cand_rows),
        )
        result = zero_flip(baseline, candidate)
    except ValueError as exc:
        print(str(exc) or "ValueError", file=sys.stderr)
        return 2
    except Exception:  # noqa: BLE001 - never exit 1 (a flip) or print a traceback
        print("internal_error", file=sys.stderr)
        return 2
    json.dump(result, sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
    return 0 if result["pass"] else 1


__all__ = [
    "ACCEPT_SCHEMA",
    "DEFAULT_GRID",
    "SCHEMA",
    "accept",
    "check_recommendation",
    "fingerprint_of",
    "fit_fusion",
    "fuse_tuned",
    "held_out_key",
    "held_out_marks",
    "holm",
    "neutral_config",
    "restrict_aliases",
    "source_of",
    "validate_grid",
    "zero_flip",
]


if __name__ == "__main__":
    raise SystemExit(main())

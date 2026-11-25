"""Acceptance tests for contracts/fusion-tuning-v1.md.

Written from the contract only. Synthetic questions and fake backends drive the
library; the public synthetic bank drives the CLI. All outputs go to tmp dirs.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import random
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from eval.banks.load import load_bank
from eval.banks.split import split_of
from eval.tool.arms import validate_arm
from eval.tool.fuse import fuse_hits
from eval.tool.stats import exact_mcnemar

_REPO = Path(__file__).resolve().parents[1]
_BANK = _REPO / "eval" / "banks" / "public-v1"
_ARMS = _REPO / "eval" / "tool" / "ablation-arms.json"
_SOURCES = ("memory", "notes", "conversations")


def _tuning() -> Any:
    from eval.tool import tuning

    return tuning


def _tune_main() -> Any:
    from eval.tool import tune

    return tune.main


# --------------------------------------------------------------------------- helpers


def _base_arm() -> dict[str, Any]:
    arms = json.loads(_ARMS.read_text(encoding="utf-8"))
    return validate_arm(next(arm for arm in arms if arm["name"] == "l4-all"))


def _ids(split: str, count: int, prefix: str = "ordinary", start: int = 0) -> list[str]:
    found: list[str] = []
    number = start
    while len(found) < count:
        item = f"{prefix}-{number:04d}"
        if split_of(item) == split:
            found.append(item)
        number += 1
    return found


def _question(
    qid: str,
    *,
    memory: list[str] | None = None,
    notes: list[str] | None = None,
    conversations: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": qid,
        "category": "ordinary",
        "intent": "lookup",
        "query": f"Synthetic tuning question number {qid[-4:]}?",
        "gt_memory": list(memory or []),
        "gt_notes": list(notes or []),
        "gt_conversations": list(conversations or []),
        "gt_old": [],
        "tags": ["ordinary"],
    }


def _hits(ids: list[str]) -> list[dict[str, str]]:
    return [{"id": item, "status": "current"} for item in ids]


def _mem(qid: str, tag: str) -> str:
    return f"mem:{qid}-{tag}"


def _note(qid: str, tag: str) -> str:
    return f"kh:catalog/{qid}-{tag}.md#Current"


class _Backend:
    """Channels per question id. Counts retrieve calls."""

    def __init__(self, table: dict[str, list[dict[str, Any]]]) -> None:
        self.table = table
        self.calls = 0

    def retrieve(self, question: dict[str, Any], arm: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls += 1
        return json.loads(json.dumps(self.table[str(question["id"])]))


class _NoRetrieve:
    def retrieve(self, question: dict[str, Any], arm: dict[str, Any]) -> list[dict[str, Any]]:
        raise AssertionError("backend.retrieve was called")


class _Exploding:
    """A question collection that must not be touched."""

    def __iter__(self) -> Any:
        raise AssertionError("questions were iterated")

    def __len__(self) -> int:
        raise AssertionError("questions were measured")

    def __getitem__(self, index: Any) -> Any:
        raise AssertionError("questions were indexed")


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _fingerprint(rec: dict[str, Any]) -> str:
    body = {key: value for key, value in rec.items() if key != "fingerprint"}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def _config_of(rec: dict[str, Any]) -> dict[str, Any]:
    arm = rec["recommended"]["arm"]
    return {
        "fusion": arm["fusion"],
        "weights": dict(arm.get("weights") or {}),
        "source_weights": dict(rec["recommended"]["source_weights"]),
        "memory_floor": arm.get("memory_floor"),
    }


def _ranked(channels: list[dict[str, Any]], rec: dict[str, Any], k: int) -> list[str]:
    config = _config_of(rec)
    if config["fusion"] == "rrf":
        fused = _tuning().fuse_tuned(channels, config, k)
    else:
        fused = fuse_hits(channels, rec["recommended"]["arm"], k)
    return [hit["id"] for hit in fused]


def _hit(ids: list[str], gold: list[str], k: int = 10) -> bool:
    return any(item in set(gold) for item in ids[:k])


def _pair_rows(pairs: Any) -> list[dict[str, Any]]:
    if isinstance(pairs, dict):
        return [row for row in pairs.values() if isinstance(row, dict)]
    return list(pairs)


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = _tune_main()(argv)
        except SystemExit as exc:  # argparse errors
            code = exc.code if isinstance(exc.code, int) else 2
    return int(code), out.getvalue(), err.getvalue()


# --------------------------------------------------------------------------- scenarios


def _scenario_qdrant_notes(ids: list[str]) -> tuple[list[dict[str, Any]], _Backend]:
    """Gold note sits at qdrant rank 1; fill buries it at position 21, rrf finds it."""

    questions, table = [], {}
    for qid in ids:
        gold = _note(qid, "gold")
        questions.append(_question(qid, notes=[gold]))
        table[qid] = [
            {"name": "memory", "hits": _hits([_mem(qid, f"junk-{i}") for i in range(10)])},
            {"name": "bm25s", "hits": _hits([_note(qid, f"junk-{i}") for i in range(10)])},
            {"name": "qdrant", "hits": _hits([gold])},
        ]
    return questions, _Backend(table)


def _scenario_memory_rank5(ids: list[str]) -> tuple[list[dict[str, Any]], _Backend]:
    """Gold memory at memory rank 5; fill (memory first) finds it, rrf drowns it."""

    questions, table = [], {}
    for qid in ids:
        gold = _mem(qid, "gold")
        memory = [_mem(qid, f"junk-{i}") for i in range(4)] + [gold]
        memory += [_mem(qid, f"junk-{i}") for i in range(4, 9)]
        questions.append(_question(qid, memory=[gold]))
        table[qid] = [
            {"name": "memory", "hits": _hits(memory)},
            {"name": "bm25s", "hits": _hits([_note(qid, f"junk-{i}") for i in range(10)])},
            {"name": "qdrant", "hits": _hits([_note(qid, f"other-{i}") for i in range(10)])},
        ]
    return questions, _Backend(table)


# --------------------------------------------------------------------------- 1, 2 guards


@pytest.mark.parametrize("split", ["held-out", "all", "", "DEV"])
def test_fit_refuses_non_dev_split_before_reading_questions(split: str) -> None:
    with pytest.raises(ValueError) as caught:
        _tuning().fit_fusion(_Exploding(), _NoRetrieve(), _base_arm(), split=split)
    assert str(caught.value) == "split"


def test_fit_refuses_held_out_id_before_any_retrieve() -> None:
    dev = _ids("dev", 5)
    held = _ids("held-out", 1)
    questions, backend = _scenario_qdrant_notes(dev + held)
    # put the held-out question last so a lazy implementation would retrieve first
    with pytest.raises(ValueError) as caught:
        _tuning().fit_fusion(questions, backend, _base_arm(), split="dev")
    assert str(caught.value) == "held_out_id"
    assert backend.calls == 0


# --------------------------------------------------------------------------- 3, 4 fuse_tuned


def test_source_of_prefixes() -> None:
    source_of = _tuning().source_of
    assert source_of("mem:alpha-0001-new") == "memory"
    assert source_of("kh:catalog/a.md#Current") == "notes"
    assert source_of("conv:paper:sess@0") == "conversations"
    assert source_of("note:old-style") == "other"
    assert source_of("x:anything") == "other"


def _random_channels(rng: random.Random) -> list[dict[str, Any]]:
    pool = (
        [f"mem:m{i}" for i in range(8)]
        + [f"kh:catalog/n{i}.md#Current" for i in range(8)]
        + [f"conv:p:s{i}@0" for i in range(5)]
        + [f"x:o{i}" for i in range(3)]
    )
    statuses = ("current", "stale", "superseded", "current")
    channels = []
    for name in ("memory", "bm25s", "qdrant"):
        if rng.random() < 0.15:
            continue
        length = rng.randint(0, 14)
        ids = [rng.choice(pool) for _ in range(length)]  # duplicates on purpose
        channels.append(
            {"name": name, "hits": [{"id": item, "status": rng.choice(statuses)} for item in ids]}
        )
    return channels


@pytest.mark.parametrize("seed", range(40))
def test_fuse_tuned_with_unit_source_weights_matches_fuse_hits(seed: int) -> None:
    rng = random.Random(seed)
    channels = _random_channels(rng)
    weights = {name: rng.choice([0, 0.5, 1, 2, 4]) for name in ("memory", "bm25s", "qdrant")}
    floor = rng.choice([None, 1, 2, 3, 5, 7, 10])
    limit = rng.choice([5, 10])
    config = {
        "fusion": "rrf",
        "weights": weights,
        "source_weights": {source: 1 for source in _SOURCES},
        "memory_floor": floor,
    }
    arm: dict[str, Any] = {"fusion": "rrf", "weights": dict(weights)}
    if floor is not None:
        arm["memory_floor"] = floor
    expected = fuse_hits(json.loads(json.dumps(channels)), arm, limit)
    got = _tuning().fuse_tuned(json.loads(json.dumps(channels)), config, limit)
    assert [dict(hit) for hit in got] == expected


def test_source_weights_reorder_by_formula() -> None:
    fuse_tuned = _tuning().fuse_tuned
    channels = [
        {"name": "memory", "hits": _hits(["mem:a"])},
        {"name": "bm25s", "hits": _hits(["kh:catalog/b.md#Current", "conv:p:c@0", "x:d"])},
    ]
    unit = {"memory": 1, "notes": 1, "conversations": 1}
    neutral = {"fusion": "rrf", "weights": {}, "source_weights": unit, "memory_floor": None}
    # mem:a and kh:b both 1/61; tie broken by channel order (memory first)
    assert [h["id"] for h in fuse_tuned(channels, neutral, 10)] == [
        "mem:a",
        "kh:catalog/b.md#Current",
        "conv:p:c@0",
        "x:d",
    ]
    # notes 3 -> kh:b = 3/61; conversations 2 -> conv:c = 2/62 > mem:a = 1/61 > x:d = 1/63
    weighted = dict(neutral, source_weights={"memory": 1, "notes": 3, "conversations": 2})
    assert [h["id"] for h in fuse_tuned(channels, weighted, 10)] == [
        "kh:catalog/b.md#Current",
        "conv:p:c@0",
        "mem:a",
        "x:d",
    ]
    # memory 0.5 -> mem:a = 0.5/61 falls below x:d = 1/63 ("other" weight stays 1)
    low = dict(neutral, source_weights={"memory": 0.5, "notes": 1, "conversations": 1})
    assert [h["id"] for h in fuse_tuned(channels, low, 10)] == [
        "kh:catalog/b.md#Current",
        "conv:p:c@0",
        "x:d",
        "mem:a",
    ]


def test_source_weights_then_memory_floor() -> None:
    channels = [
        {"name": "memory", "hits": _hits(["mem:a", "mem:b"])},
        {"name": "bm25s", "hits": _hits(["kh:catalog/c.md#Current"])},
    ]
    config = {
        "fusion": "rrf",
        "weights": {},
        "source_weights": {"memory": 1, "notes": 4, "conversations": 1},
        "memory_floor": 1,
    }
    got = [h["id"] for h in _tuning().fuse_tuned(channels, config, 10)]
    assert got == ["mem:a", "kh:catalog/c.md#Current", "mem:b"]


# --------------------------------------------------------------------------- 5, 6 objective


def _no_regression_scenario() -> tuple[list[dict[str, Any]], _Backend]:
    """memory x4 lifts three memory questions but drops two notes questions."""

    questions, table = [], {}
    for qid in _ids("dev", 3, start=0):
        gold = _mem(qid, "gold")
        questions.append(_question(qid, memory=[gold]))
        junk = [_note(qid, f"junk-{i}") for i in range(10)]
        table[qid] = [{"name": "bm25s", "hits": _hits(junk + [gold])}]
    for qid in _ids("dev", 2, start=500):
        gold = _note(qid, "gold")
        questions.append(_question(qid, notes=[gold]))
        junk = [_mem(qid, f"junk-{i}") for i in range(10)]
        table[qid] = [{"name": "bm25s", "hits": _hits([gold] + junk)}]
    return questions, _Backend(table)


@pytest.mark.parametrize("search", ["coordinate", "grid"])
def test_config_that_drops_a_source_is_not_recommended(search: str) -> None:
    questions, backend = _no_regression_scenario()
    grid = {"weights": [1], "source_weights": [1, 4], "memory_floor": [None]}
    rec = _tuning().fit_fusion(
        questions, backend, _base_arm(), split="dev", grid=grid, search=search
    )
    weights = rec["recommended"]["source_weights"]
    assert not (weights.get("memory", 1) > weights.get("notes", 1))
    for source in _SOURCES:
        base = rec["baseline"]["by_source"][source]
        tuned = rec["recommended_scores"]["by_source"][source]
        assert tuned["hit"] >= base["hit"]
    assert rec["changed"] is False
    assert rec["recommended_scores"] == rec["baseline"]
    assert backend.calls == len(questions)


def test_nothing_beats_baseline_recommends_baseline() -> None:
    questions, backend = _scenario_memory_rank5(_ids("dev", 6))
    base = _base_arm()
    rec = _tuning().fit_fusion(questions, backend, base, split="dev")
    assert rec["changed"] is False
    arm = rec["recommended"]["arm"]
    validate_arm(arm)
    assert arm["name"] == "tuned"
    for flag in ("memory", "bm25s", "qdrant", "multihop"):
        assert arm[flag] == base[flag]
    assert arm["fusion"] == base["fusion"]
    assert arm.get("memory_floor") == base.get("memory_floor")
    assert all(value == 1 for value in rec["recommended"]["source_weights"].values())
    assert rec["requires_source_weights"] is False
    assert rec["recommended_scores"] == rec["baseline"]


def test_strictly_better_feasible_config_is_recommended() -> None:
    dev = _ids("dev", 6)
    questions, backend = _scenario_qdrant_notes(dev)
    extra_q, extra_b = _scenario_memory_rank5(_ids("dev", 3, start=700))
    questions += extra_q
    backend.table.update(extra_b.table)
    base = _base_arm()
    rec = _tuning().fit_fusion(questions, backend, base, split="dev")
    assert backend.calls == len(questions)  # one retrieve per question
    assert rec["changed"] is True
    arm = rec["recommended"]["arm"]
    validate_arm(arm)
    assert arm["name"] == "tuned"
    assert arm["fusion"] == "rrf"
    for flag in ("memory", "bm25s", "qdrant", "multihop"):
        assert arm[flag] == base[flag]
    base_scores, tuned_scores = rec["baseline"], rec["recommended_scores"]
    for source in _SOURCES:
        assert tuned_scores["by_source"][source]["hit"] >= base_scores["by_source"][source]["hit"]
    assert tuned_scores["by_source"]["notes"]["hit"] > base_scores["by_source"]["notes"]["hit"]
    # the recommended config, re-fused with the public fuse_tuned, reproduces the scores
    for source, field in (("memory", "gt_memory"), ("notes", "gt_notes")):
        hit = 0
        for question in questions:
            if not question[field]:
                continue
            ids = _ranked(backend.table[question["id"]], rec, rec["k"])
            hit += _hit(ids, question[field], rec["k"])
        assert tuned_scores["by_source"][source]["hit"] == hit
    assert rec["dev_pairs_selection_biased"] is True


@pytest.mark.parametrize("search", ["grid", None])
def test_macro_is_equal_weight_and_tie_goes_to_distance_not_memory(search: str | None) -> None:
    """Memory gain needs memory x4 (distance 3); notes gain needs notes x2 (distance 1).

    Both lift one source from 0/2 to 2/2 with rank 1, so macro, overall, remember
    and mrr tie. Key 6 (distance to neutral) must pick notes, not memory.
    ``search=None`` is the default (``auto``): a grid this small is searched in
    full, so the coordinate order (memory first) cannot decide the tie.
    """
    search = search or "auto"

    questions, table = [], {}
    for qid in _ids("dev", 2, start=0):
        gold = _mem(qid, "gold")
        questions.append(_question(qid, memory=[gold]))
        junk = [_note(qid, f"junk-{i}") for i in range(89)]
        table[qid] = [{"name": "bm25s", "hits": _hits(junk + [gold])}]  # gold rank 90
    for qid in _ids("dev", 2, start=500):
        gold = _note(qid, "gold")
        questions.append(_question(qid, notes=[gold]))
        junk = [_mem(qid, f"junk-{i}") for i in range(10)]
        table[qid] = [{"name": "bm25s", "hits": _hits(junk + [gold])}]  # gold rank 11
    backend = _Backend(table)
    grid = {"weights": [1], "source_weights": [1, 2, 4], "memory_floor": [None]}
    rec = _tuning().fit_fusion(
        questions, backend, _base_arm(), split="dev", grid=grid, search=search
    )
    if search == "auto":
        assert rec["search"]["method"] == "grid"
    sw = rec["recommended"]["source_weights"]
    assert {key: float(value) for key, value in sw.items()} == {
        "memory": 1.0,
        "notes": 2.0,
        "conversations": 1.0,
    }
    assert rec["changed"] is True
    assert rec["requires_source_weights"] is True
    assert rec["recommended_scores"]["by_source"]["notes"]["hit"] == 2
    assert rec["recommended_scores"]["by_source"]["memory"]["hit"] == 0
    assert Fraction(rec["recommended_scores"]["macro"]).limit_denominator(100) == Fraction(1, 2)


# --------------------------------------------------------------------------- 7 grid validation


@pytest.mark.parametrize(
    "grid",
    [
        {"weights": [-1, 1], "source_weights": [1], "memory_floor": [None]},
        {"weights": [1], "source_weights": [0, 1], "memory_floor": [None]},
        {"weights": [1], "source_weights": [-2], "memory_floor": [None]},
        {"weights": [1], "source_weights": [1], "memory_floor": [0]},
        {"weights": [1], "source_weights": [1], "memory_floor": [11]},
        {"weights": [1], "source_weights": [1], "memory_floor": [1.5]},
        {"weights": [True], "source_weights": [1], "memory_floor": [None]},
        {"weights": [1], "source_weights": [True], "memory_floor": [None]},
        {"weights": [1], "source_weights": [1], "memory_floor": [True]},
        {"weights": [], "source_weights": [1], "memory_floor": [None]},
        {"weights": [1], "source_weights": [], "memory_floor": [None]},
        {"weights": [1], "source_weights": [1], "memory_floor": []},
    ],
)
def test_invalid_grid_is_refused(grid: dict[str, Any]) -> None:
    questions, backend = _scenario_qdrant_notes(_ids("dev", 3))
    with pytest.raises(ValueError) as caught:
        _tuning().fit_fusion(questions, backend, _base_arm(), split="dev", k=10, grid=grid)
    assert str(caught.value) == "invalid_grid"


def _big_grid() -> dict[str, Any]:
    return {
        "weights": [0, 0.25, 0.5, 0.75, 1, 1.5, 2, 3, 4, 8],
        "source_weights": [0.25, 0.5, 0.75, 1, 1.5, 2, 3, 4, 6, 8],
        "memory_floor": [None, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
    }


def test_grid_search_over_20000_candidates_is_refused() -> None:
    questions, backend = _scenario_qdrant_notes(_ids("dev", 3))
    with pytest.raises(ValueError) as caught:
        _tuning().fit_fusion(
            questions, backend, _base_arm(), split="dev", grid=_big_grid(), search="grid"
        )
    assert str(caught.value) == "grid_too_large"


def test_coordinate_search_accepts_the_same_big_grid() -> None:
    questions, backend = _scenario_qdrant_notes(_ids("dev", 3))
    rec = _tuning().fit_fusion(questions, backend, _base_arm(), split="dev", grid=_big_grid())
    # auto falls back to coordinate ascent when the full grid is over the cap
    assert rec["search"]["method"] == "coordinate" and rec["search"]["requested"] == "auto"
    assert 1 <= rec["search"]["passes"] <= 10
    assert rec["requires_source_weights"] in (True, False)


def test_default_grid_value() -> None:
    assert _tuning().DEFAULT_GRID == {
        "weights": [0, 0.5, 1, 2, 4],
        "source_weights": [1],
        "memory_floor": [None, 1, 2, 3, 5, 7],
    }


# ---------------------------------------------------------------- 8 recommendation object


_FIELDS = {
    "schema",
    "bank_version",
    "questions_sha256",
    "split",
    "n",
    "k",
    "base_arm",
    "grid",
    "search",
    "baseline",
    "recommended_scores",
    "recommended",
    "requires_source_weights",
    "changed",
    "dev_pairs",
    "dev_pairs_selection_biased",
    "memfw_version",
    "git_branch",
    "git_commit",
    "fingerprint",
}


def test_library_recommendation_fields_and_fingerprint() -> None:
    questions, backend = _scenario_qdrant_notes(_ids("dev", 6))
    rec = _tuning().fit_fusion(
        questions,
        backend,
        _base_arm(),
        split="dev",
        bank_version="synthetic-v1",
        questions_sha256="a" * 64,
    )
    assert _FIELDS <= set(rec)
    assert rec["schema"] == "fusion-tuning-v1"
    assert rec["bank_version"] == "synthetic-v1"
    assert rec["questions_sha256"] == "a" * 64
    assert rec["split"] == "dev"
    assert rec["n"] == 6 and rec["k"] == 10
    assert rec["base_arm"] == _base_arm()
    assert rec["grid"] == _tuning().DEFAULT_GRID
    assert rec["search"]["method"] == "grid" and rec["search"]["requested"] == "auto"
    assert isinstance(rec["search"]["evaluated"], int) and rec["search"]["evaluated"] >= 1
    assert rec["fingerprint"] == _fingerprint(rec)
    validate_arm(rec["recommended"]["arm"])
    assert rec["requires_source_weights"] is False
    text = json.dumps(rec)
    for question in questions:
        assert question["id"] not in text
        assert question["query"] not in text
    for channels in backend.table.values():
        for channel in channels:
            for hit in channel["hits"]:
                assert hit["id"] not in text


# --------------------------------------------------------------------------- 9 accept + holm


def test_holm_hand_example_and_bounds() -> None:
    holm = _tuning().holm
    assert holm([]) == []
    assert holm([0.01, 0.04, 0.03]) == pytest.approx([0.03, 0.06, 0.06])
    assert holm([0.3, 0.9, 0.02]) == pytest.approx([0.6, 0.9, 0.06])
    assert holm([0.5, 0.6]) == pytest.approx([1.0, 1.0])
    rng = random.Random(7)
    for _ in range(50):
        values = [rng.random() for _ in range(rng.randint(1, 6))]
        adjusted = holm(values)
        assert len(adjusted) == len(values)
        for raw, adj in zip(values, adjusted, strict=True):
            assert raw <= adj + 1e-12 and adj <= 1.0
        for i, left in enumerate(values):
            for j, right in enumerate(values):
                if left <= right:
                    assert adjusted[i] <= adjusted[j] + 1e-12


def _fitted(sha: str = "b" * 64) -> dict[str, Any]:
    questions, backend = _scenario_qdrant_notes(_ids("dev", 6))
    rec = _tuning().fit_fusion(
        questions,
        backend,
        _base_arm(),
        split="dev",
        bank_version="synthetic-v1",
        questions_sha256=sha,
    )
    assert rec["changed"] is True
    return rec


@pytest.mark.parametrize("split", ["dev", "all", ""])
def test_accept_refuses_non_held_out_split(split: str) -> None:
    with pytest.raises(ValueError) as caught:
        _tuning().accept(_Exploding(), _NoRetrieve(), _fitted(), split=split)
    assert str(caught.value) == "split"


def test_accept_refuses_dev_id() -> None:
    held = _ids("held-out", 3)
    dev = _ids("dev", 1, start=900)
    questions, backend = _scenario_qdrant_notes(held + dev)
    with pytest.raises(ValueError) as caught:
        _tuning().accept(questions, backend, _fitted(), split="held-out")
    assert str(caught.value) == "dev_id"


def test_accept_refuses_tampered_recommendation() -> None:
    rec = _fitted()
    rec["recommended"]["arm"]["weights"] = {"memory": 3.0}
    questions, backend = _scenario_qdrant_notes(_ids("held-out", 3))
    with pytest.raises(ValueError) as caught:
        _tuning().accept(questions, backend, rec, split="held-out")
    assert str(caught.value) == "fingerprint"


def test_accept_refuses_other_bank_only_when_sha_given() -> None:
    rec = _fitted(sha="c" * 64)
    questions, backend = _scenario_qdrant_notes(_ids("held-out", 3))
    with pytest.raises(ValueError) as caught:
        _tuning().accept(questions, backend, rec, split="held-out", questions_sha256="d" * 64)
    assert str(caught.value) == "bank_mismatch"
    # no sha given -> no bank check
    report = _tuning().accept(questions, backend, rec, split="held-out")
    assert report["questions_sha256"] == "c" * 64


def _check_pairs(report: dict[str, Any]) -> list[dict[str, Any]]:
    rows = [row for row in _pair_rows(report["pairs"]) if row.get("n")]
    for row in rows:
        assert row["p_exact"] == exact_mcnemar(row["plus"], row["minus"])
    assert [row["p_holm"] for row in rows] == pytest.approx(
        _tuning().holm([row["p_exact"] for row in rows])
    )
    return rows


def test_accept_verdict_improved() -> None:
    rec = _fitted()
    held, backend = _scenario_qdrant_notes(_ids("held-out", 10))
    for question in held:  # precondition: tuned hits, baseline misses
        channels = backend.table[question["id"]]
        assert _hit(_ranked(channels, rec, 10), question["gt_notes"])
        base_ids = [h["id"] for h in fuse_hits(channels, rec["base_arm"], 10)]
        assert not _hit(base_ids, question["gt_notes"])
    report = _tuning().accept(held, backend, rec, split="held-out", questions_sha256="b" * 64)
    assert report["schema"] == "fusion-tuning-v1-acceptance"
    assert report["fingerprint"] == rec["fingerprint"]
    assert report["split"] == "held-out"
    assert report["n"] == 10
    rows = _check_pairs(report)
    assert len(rows) == 2  # overall + notes; memory/conversations/remember have n = 0
    for row in rows:
        assert row["plus"] == 10 and row["minus"] == 0 and row["p_holm"] < 0.05
    assert report["verdict"]["no_regression"] is True
    assert report["verdict"]["improved"] is True
    text = json.dumps(report)
    for question in held:
        assert question["id"] not in text and question["query"] not in text
        assert question["gt_notes"][0] not in text


def test_accept_verdict_regression() -> None:
    rec = _fitted()
    held, backend = _scenario_memory_rank5(_ids("held-out", 10))
    for question in held:  # precondition: tuned misses, baseline (fill) hits
        channels = backend.table[question["id"]]
        assert not _hit(_ranked(channels, rec, 10), question["gt_memory"])
        base_ids = [h["id"] for h in fuse_hits(channels, rec["base_arm"], 10)]
        assert _hit(base_ids, question["gt_memory"])
    report = _tuning().accept(held, backend, rec, split="held-out")
    rows = _check_pairs(report)
    assert len(rows) == 2  # overall + memory
    for row in rows:
        assert row["minus"] == 10 and row["plus"] == 0 and row["p_holm"] < 0.05
    assert report["verdict"]["no_regression"] is False
    assert report["verdict"]["improved"] is False


# --------------------------------------------------------------------------- 10 CLI


@pytest.fixture(scope="module")
def public_fit(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    out = tmp_path_factory.mktemp("tune")
    code, stdout, stderr = _run_cli(
        [
            "fit",
            "--bank",
            str(_BANK),
            "--arms",
            str(_ARMS),
            "--base",
            "l4-all",
            "--backend",
            "lexical",
            "--out",
            str(out),
        ]
    )
    return {"code": code, "stdout": stdout, "stderr": stderr, "out": out}


def test_cli_fit_writes_recommendation(public_fit: dict[str, Any]) -> None:
    assert public_fit["code"] == 0, public_fit["stderr"]
    path = public_fit["out"] / "recommendation.json"
    assert sorted(p.name for p in public_fit["out"].iterdir()) == ["recommendation.json"]
    rec = json.loads(path.read_text(encoding="utf-8"))
    assert json.loads(public_fit["stdout"]) == rec
    bank = load_bank(_BANK)
    assert _FIELDS <= set(rec)
    assert rec["schema"] == "fusion-tuning-v1"
    assert rec["bank_version"] == bank.manifest["bank_version"]
    assert rec["questions_sha256"] == bank.manifest["questions_sha256"]
    assert rec["split"] == "dev"
    assert rec["n"] == sum(1 for q in bank.questions if split_of(q["id"]) == "dev")
    assert rec["k"] == 10
    assert rec["base_arm"] == _base_arm()
    assert rec["grid"] == _tuning().DEFAULT_GRID
    assert rec["search"]["method"] == "grid" and rec["search"]["requested"] == "auto"
    assert rec["requires_source_weights"] is False
    assert rec["dev_pairs_selection_biased"] is True
    assert rec["dev_pairs"]
    assert rec["fingerprint"] == _fingerprint(rec)
    arm = rec["recommended"]["arm"]
    validate_arm(arm)
    assert arm["name"] == "tuned"
    for flag in ("memory", "bm25s", "qdrant", "multihop"):
        assert arm[flag] == _base_arm()[flag]
    text = path.read_text(encoding="utf-8")
    for question in bank.questions:
        assert question["id"] not in text
        assert question["query"] not in text
        for field in ("gt_memory", "gt_notes", "gt_conversations", "gt_old"):
            for gold in question[field]:
                assert gold not in text


def _accept_argv(rec: Path, ledger: Path, out: Path) -> list[str]:
    return [
        "accept",
        "--bank",
        str(_BANK),
        "--recommendation",
        str(rec),
        "--ledger",
        str(ledger),
        "--backend",
        "lexical",
        "--out",
        str(out),
    ]


def test_cli_accept_once_then_held_out_used(public_fit: dict[str, Any], tmp_path: Path) -> None:
    assert public_fit["code"] == 0
    rec_path = public_fit["out"] / "recommendation.json"
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    ledger = tmp_path / "ledger.jsonl"
    code, stdout, stderr = _run_cli(_accept_argv(rec_path, ledger, tmp_path / "accept"))
    assert code == 0, stderr
    report = json.loads((tmp_path / "accept" / "acceptance.json").read_text(encoding="utf-8"))
    assert json.loads(stdout) == report
    bank = load_bank(_BANK)
    assert report["schema"] == "fusion-tuning-v1-acceptance"
    assert report["fingerprint"] == rec["fingerprint"]
    assert report["questions_sha256"] == bank.manifest["questions_sha256"]
    assert report["bank_version"] == bank.manifest["bank_version"]
    assert report["split"] == "held-out"
    assert report["n"] == sum(1 for q in bank.questions if split_of(q["id"]) == "held-out")
    _check_pairs(report)
    assert isinstance(report["verdict"]["no_regression"], bool)
    assert isinstance(report["verdict"]["improved"], bool)
    text = json.dumps(report)
    for question in bank.questions:
        assert question["id"] not in text and question["query"] not in text
    lines = [line for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1

    # a different recommendation and a different out dir: still refused
    grid = tmp_path / "grid.json"
    grid.write_text(json.dumps({"weights": [1], "source_weights": [1], "memory_floor": [None]}))
    code, _out, stderr = _run_cli(
        [
            "fit",
            "--bank",
            str(_BANK),
            "--arms",
            str(_ARMS),
            "--base",
            "l4-all",
            "--grid",
            str(grid),
            "--backend",
            "lexical",
            "--out",
            str(tmp_path / "tune2"),
        ]
    )
    assert code == 0, stderr
    code, _out, stderr = _run_cli(
        _accept_argv(tmp_path / "tune2" / "recommendation.json", ledger, tmp_path / "accept2")
    )
    assert code == 2
    assert stderr.strip() == "held_out_used"


def test_cli_accept_requires_ledger(public_fit: dict[str, Any], tmp_path: Path) -> None:
    rec_path = public_fit["out"] / "recommendation.json"
    code, _out, _err = _run_cli(
        [
            "accept",
            "--bank",
            str(_BANK),
            "--recommendation",
            str(rec_path),
            "--backend",
            "lexical",
            "--out",
            str(tmp_path / "accept"),
        ]
    )
    assert code == 2


def test_cli_accept_refuses_tampered_file(public_fit: dict[str, Any], tmp_path: Path) -> None:
    rec = json.loads((public_fit["out"] / "recommendation.json").read_text(encoding="utf-8"))
    rec["n"] = rec["n"] + 1
    path = tmp_path / "rec.json"
    path.write_text(json.dumps(rec), encoding="utf-8")
    code, _out, stderr = _run_cli(_accept_argv(path, tmp_path / "ledger.jsonl", tmp_path / "a"))
    assert code == 2
    assert stderr.strip() == "fingerprint"


def test_cli_accept_refuses_other_bank(public_fit: dict[str, Any], tmp_path: Path) -> None:
    rec = json.loads((public_fit["out"] / "recommendation.json").read_text(encoding="utf-8"))
    rec["questions_sha256"] = "0" * 64
    rec["fingerprint"] = _fingerprint(rec)
    path = tmp_path / "rec.json"
    path.write_text(json.dumps(rec), encoding="utf-8")
    code, _out, stderr = _run_cli(_accept_argv(path, tmp_path / "ledger.jsonl", tmp_path / "a"))
    assert code == 2
    assert stderr.strip() == "bank_mismatch"


def test_cli_fit_refuses_invalid_grid(tmp_path: Path) -> None:
    grid = tmp_path / "grid.json"
    grid.write_text(json.dumps({"weights": [-1], "source_weights": [1], "memory_floor": [None]}))
    code, _out, stderr = _run_cli(
        [
            "fit",
            "--bank",
            str(_BANK),
            "--arms",
            str(_ARMS),
            "--base",
            "l4-all",
            "--grid",
            str(grid),
            "--backend",
            "lexical",
            "--out",
            str(tmp_path / "out"),
        ]
    )
    assert code == 2
    assert stderr.strip() == "invalid_grid"
    assert not (tmp_path / "out" / "recommendation.json").exists()


def test_cli_fit_refuses_grid_too_large(tmp_path: Path) -> None:
    grid = tmp_path / "grid.json"
    grid.write_text(json.dumps(_big_grid()))
    code, _out, stderr = _run_cli(
        [
            "fit",
            "--bank",
            str(_BANK),
            "--arms",
            str(_ARMS),
            "--base",
            "l4-all",
            "--grid",
            str(grid),
            "--search",
            "grid",
            "--backend",
            "lexical",
            "--out",
            str(tmp_path / "out"),
        ]
    )
    assert code == 2
    assert stderr.strip() == "grid_too_large"


# --------------------------------------------------------------------------- 11 review fixes


def _fit_argv(bank: Path, out: Path, *extra: str) -> list[str]:
    return [
        "fit",
        "--bank",
        str(bank),
        "--arms",
        str(_ARMS),
        "--base",
        "l4-all",
        "--backend",
        "lexical",
        "--out",
        str(out),
        *extra,
    ]


def _reordered_bank(tmp_path: Path) -> Path:
    import shutil

    root = tmp_path / "bank-reordered"
    shutil.copytree(_BANK, root)
    lines = (root / "questions.jsonl").read_bytes().decode("utf-8").splitlines()
    raw = ("\n".join(reversed(lines)) + "\n").encode("utf-8")
    (root / "questions.jsonl").write_bytes(raw)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    manifest["questions_sha256"] = hashlib.sha256(raw).hexdigest()
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


def test_cli_ledger_keys_on_the_held_out_set_not_the_file_bytes(
    public_fit: dict[str, Any], tmp_path: Path
) -> None:
    ledger = tmp_path / "ledger.jsonl"
    rec_path = public_fit["out"] / "recommendation.json"
    code, _out, stderr = _run_cli(_accept_argv(rec_path, ledger, tmp_path / "a1"))
    assert code == 0, stderr
    other = _reordered_bank(tmp_path)
    code, _out, stderr = _run_cli(_fit_argv(other, tmp_path / "fit2"))
    assert code == 0, stderr
    argv = _accept_argv(tmp_path / "fit2" / "recommendation.json", ledger, tmp_path / "a2")
    argv[argv.index("--bank") + 1] = str(other)
    code, _out, stderr = _run_cli(argv)
    assert code == 2
    assert stderr.strip() == "held_out_used"


def _resealed(public_fit: dict[str, Any], tmp_path: Path, change: Any) -> Path:
    rec = json.loads((public_fit["out"] / "recommendation.json").read_text(encoding="utf-8"))
    change(rec)
    rec["fingerprint"] = _fingerprint(rec)
    path = tmp_path / "rec.json"
    path.write_text(json.dumps(rec), encoding="utf-8")
    return path


def _bad_k(rec: dict[str, Any]) -> None:
    rec["k"] = "ten"


def _negative_source(rec: dict[str, Any]) -> None:
    rec["recommended"]["source_weights"]["notes"] = -1.0


def _flag_mismatch(rec: dict[str, Any]) -> None:
    rec["recommended"]["arm"]["bm25s"] = not rec["base_arm"]["bm25s"]


def _floor_over_k(rec: dict[str, Any]) -> None:
    rec["recommended"]["arm"]["memory_floor"] = rec["k"] + 1


@pytest.mark.parametrize("change", [_bad_k, _negative_source, _flag_mismatch, _floor_over_k])
def test_cli_accept_checks_the_whole_recommendation_before_the_ledger(
    public_fit: dict[str, Any], tmp_path: Path, change: Any
) -> None:
    path = _resealed(public_fit, tmp_path, change)
    ledger = tmp_path / "ledger.jsonl"
    code, _out, stderr = _run_cli(_accept_argv(path, ledger, tmp_path / "a"))
    assert code == 2
    assert stderr.strip() == "recommendation"
    assert not ledger.exists()


def test_cli_fit_small_k_drops_default_floors_above_k(tmp_path: Path) -> None:
    code, _out, stderr = _run_cli(_fit_argv(_BANK, tmp_path / "fit", "--k", "5"))
    assert code == 0, stderr
    rec = json.loads((tmp_path / "fit" / "recommendation.json").read_text(encoding="utf-8"))
    assert rec["k"] == 5
    assert rec["grid"]["memory_floor"] == [None, 1, 2, 3, 5]


def test_fit_backend_sees_only_dev_aliases() -> None:
    from eval.tool.lexical import LexicalIndex

    backend = LexicalIndex(_BANK)
    before = len(backend.aliases)
    _tuning().restrict_aliases(backend, "dev")
    kept = backend.aliases
    assert 0 < len(kept) < before
    assert all(split_of(str(item["question_id"])) == "dev" for item in kept)


def test_cli_fit_refuses_non_finite_grid_with_a_reason_code(tmp_path: Path) -> None:
    grid = tmp_path / "grid.json"
    grid.write_text('{"weights": [Infinity], "source_weights": [1], "memory_floor": [null]}')
    code, _out, stderr = _run_cli(_fit_argv(_BANK, tmp_path / "fit", "--grid", str(grid)))
    assert code == 2
    assert stderr.strip() == "invalid_grid"


def test_cli_argument_errors_print_only_a_reason_code(
    public_fit: dict[str, Any], tmp_path: Path
) -> None:
    code, _out, stderr = _run_cli(["accept", "--bank", str(_BANK)])
    assert code == 2
    assert stderr.strip() == "arguments"


# --------------------------------------------------------------------------- 12 recheck fixes


def _edited_bank(tmp_path: Path, edit: Any) -> Path:
    import shutil

    root = tmp_path / "bank-edited"
    shutil.copytree(_BANK, root)
    rows = [
        json.loads(line)
        for line in (root / "questions.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    rows = edit(rows)
    raw = ("\n".join(json.dumps(row, sort_keys=True) for row in rows) + "\n").encode("utf-8")
    (root / "questions.jsonl").write_bytes(raw)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    manifest["questions_sha256"] = hashlib.sha256(raw).hexdigest()
    manifest["bank_version"] = "edited-v1"
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


def _drop_one_held_out(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    first = next(row for row in rows if split_of(row["id"]) == "held-out")
    return [row for row in rows if row is not first]


def _rename_one_held_out(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Not an alias question: aliases.json names those by id.
    first = next(
        row for row in rows if split_of(row["id"]) == "held-out" and row["category"] != "alias"
    )
    number = 9000
    while split_of(f"{first['category']}-{number:04d}") != "held-out":
        number += 1
    first["id"] = f"{first['category']}-{number:04d}"
    return rows


@pytest.mark.parametrize("edit", [_drop_one_held_out, _rename_one_held_out])
def test_cli_ledger_refuses_any_overlap_with_a_used_held_out_set(
    public_fit: dict[str, Any], tmp_path: Path, edit: Any
) -> None:
    ledger = tmp_path / "ledger.jsonl"
    rec_path = public_fit["out"] / "recommendation.json"
    code, _out, stderr = _run_cli(_accept_argv(rec_path, ledger, tmp_path / "a1"))
    assert code == 0, stderr
    other = _edited_bank(tmp_path, edit)
    code, _out, stderr = _run_cli(_fit_argv(other, tmp_path / "fit2"))
    assert code == 0, stderr
    argv = _accept_argv(tmp_path / "fit2" / "recommendation.json", ledger, tmp_path / "a2")
    argv[argv.index("--bank") + 1] = str(other)
    code, _out, stderr = _run_cli(argv)
    assert code == 2
    assert stderr.strip() == "held_out_used"
    assert "stale-0000" not in ledger.read_text(encoding="utf-8")


def _nan_weight(rec: dict[str, Any]) -> None:
    rec["recommended"]["arm"]["fusion"] = "rrf"
    rec["recommended"]["arm"]["weights"] = {"memory": float("nan")}


def _fill_with_source_weights(rec: dict[str, Any]) -> None:
    rec["recommended"]["arm"]["fusion"] = "fill"
    rec["recommended"]["source_weights"]["memory"] = 4.0


def _fill_with_weights(rec: dict[str, Any]) -> None:
    rec["recommended"]["arm"]["fusion"] = "fill"
    rec["recommended"]["arm"]["weights"] = {"memory": 2.0}


@pytest.mark.parametrize("change", [_nan_weight, _fill_with_source_weights, _fill_with_weights])
def test_cli_accept_refuses_weights_that_would_not_be_applied(
    public_fit: dict[str, Any], tmp_path: Path, change: Any
) -> None:
    path = _resealed(public_fit, tmp_path, change)
    ledger = tmp_path / "ledger.jsonl"
    code, _out, stderr = _run_cli(_accept_argv(path, ledger, tmp_path / "a"))
    assert code == 2
    assert stderr.strip() == "recommendation"
    assert not ledger.exists()


def test_cli_fit_calls_restrict_aliases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from eval.tool import tune

    seen: list[str] = []
    real = tune.restrict_aliases
    monkeypatch.setattr(tune, "restrict_aliases", lambda b, s: (seen.append(s), real(b, s)))
    code, _out, stderr = _run_cli(_fit_argv(_BANK, tmp_path / "fit"))
    assert code == 0, stderr
    assert seen == ["dev"]

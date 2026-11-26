"""Acceptance tests for fusion tuning (`fusion-tuning-v1.md`, eval tool 0.8.0).

Black box: written from the contracts only (fusion-tuning-v1.md, eval-tool-v1.md
§2/§4, eval-ablation-v1.md §2, eval-bank-v1.md §4, stale-conflict-scoring-v1.md).
Product modules are imported inside the tests through ``_synthbank.require`` so
a ref without ``eval/tool`` yields failed tests, not collection errors.

The fake backends below return the channel shape observed from
``KernelIndex.retrieve`` on a fabricated bank: a list of
``{"name": <channel>, "hits": [{"id", "status"}, ...]}``.

``PYTHONWARNINGS=ignore::SyntaxWarning`` is set for CLI runs: on Python 3.14 a
third-party tokenizer dependency prints compile-time ``SyntaxWarning`` lines to
stderr at import.  That is not output of the tool; every other warning stays on.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import random
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

import _synthbank as sb
import pytest

CLI_ENV = {"PYTHONWARNINGS": "ignore::SyntaxWarning"}
SOURCES = ("memory", "notes", "conversations")


# --------------------------------------------------------------------------
# helpers (tester-written oracles; no product code)
# --------------------------------------------------------------------------

def T():
    return sb.require("eval.tool.tuning")


def F():
    return sb.require("eval.tool.fuse")


def validate_arm(arm):
    return sb.require_attr("eval.tool.arms", "validate_arm")(arm)


def canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def my_fingerprint(obj: dict) -> str:
    body = {k: v for k, v in obj.items() if k != "fingerprint"}
    return hashlib.sha256(canon(body).encode("utf-8")).hexdigest()


def refingerprint(rec: dict) -> dict:
    rec = dict(rec)
    rec["fingerprint"] = my_fingerprint(rec)
    return rec


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def norm_query(q: str) -> str:
    return " ".join(q.lower().split())


def mcnemar_ref(plus: int, minus: int) -> float:
    n = plus + minus
    if n == 0:
        return 1.0
    c_obs = math.comb(n, plus)
    total = sum(math.comb(n, k) for k in range(n + 1) if math.comb(n, k) <= c_obs)
    return float(Fraction(total, 2 ** n))


def holm_ref(ps: list[float]) -> list[float]:
    m = len(ps)
    order = sorted(range(m), key=lambda i: ps[i])
    out = [0.0] * m
    running = 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, (m - rank) * ps[i]))
        out[i] = running
    return out


def arm(name="base", *, memory=True, bm25s=True, qdrant=False, multihop=False,
        fusion="fill", weights=None, **extra) -> dict:
    a = {"name": name, "memory": memory, "bm25s": bm25s, "qdrant": qdrant,
         "multihop": multihop, "fusion": fusion, "weights": dict(weights or {}),
         "rerank": False}
    a.update(extra)
    return a


def ch(name: str, *items) -> dict:
    hits = []
    for it in items:
        if isinstance(it, tuple):
            hits.append({"id": it[0], "status": it[1]})
        else:
            hits.append({"id": it, "status": "current"})
    return {"name": name, "hits": hits}


def ids_of(hits) -> list[str]:
    return [h["id"] for h in hits]


def config(weights: dict, source_weights: dict | None = None, floor=None) -> dict:
    sw = {"memory": 1.0, "notes": 1.0, "conversations": 1.0}
    sw.update(source_weights or {})
    return {"fusion": "rrf", "weights": dict(weights), "source_weights": sw, "memory_floor": floor}


class FakeBackend:
    """Returns fixed channels per question id; counts every ``retrieve`` call."""

    def __init__(self, table: dict[str, list[dict]]):
        self.table = table
        self.calls: list[tuple[str, dict]] = []
        self.aliases: list = []

    def retrieve(self, question, arm_):
        self.calls.append((question["id"], dict(arm_)))
        return [copy.deepcopy(c) for c in self.table[question["id"]] if arm_.get(c["name"])]


class Recorder:
    """An iterable of questions that records how many items were taken."""

    def __init__(self, items):
        self.items = list(items)
        self.taken = 0

    def __iter__(self):
        for q in self.items:
            self.taken += 1
            yield q


def expect_value_error(fn, code: str):
    with pytest.raises(ValueError) as info:
        fn()
    assert info.value.args and info.value.args[0] == code, (
        f"expected ValueError({code!r}), got {info.value!r}"
    )


def cli(args, home: Path) -> subprocess.CompletedProcess:
    return sb.run_module("eval.tool.tune", [str(a) for a in args], home=home, extra_env=CLI_ENV)


def assert_fail(proc: subprocess.CompletedProcess, code: str):
    assert proc.returncode == 2, (
        f"rc={proc.returncode} stdout={proc.stdout[-300:]!r} stderr={proc.stderr[-500:]!r}"
    )
    assert proc.stderr.strip() == code, f"stderr must be exactly {code!r}, got {proc.stderr!r}"


def assert_ok(proc: subprocess.CompletedProcess):
    assert proc.returncode == 0, f"rc={proc.returncode} stderr={proc.stderr[-800:]!r}"


def dev_ids(prefix: str, n: int) -> list[str]:
    return sb.pick_ids(prefix, n, "dev")


def ho_ids(prefix: str, n: int) -> list[str]:
    return sb.pick_ids(prefix, n, "held-out")


def rec_weights(rec: dict) -> dict:
    return {k: float(v) for k, v in rec["recommended"]["arm"]["weights"].items()}


# --------------------------------------------------------------------------
# §2 score formula and tie-break
# --------------------------------------------------------------------------

def test_source_of_each_prefix():
    """fusion-tuning-v1.md §2: source by prefix mem:/kh:/conv:, else other (incl. note:)."""
    t = T()
    ids = [
        "mem:a",
        "kh:catalog/x.md#H",
        "conv:p:s@0",
        "note:x",
        "zz:q",
        "plain",
        "MEM:a",
        "",
    ]
    got = {i: t.source_of(i) for i in ids}
    assert got == {
        "mem:a": "memory",
        "kh:catalog/x.md#H": "notes",
        "conv:p:s@0": "conversations",
        "note:x": "other",
        "zz:q": "other",
        "plain": "other",
        "MEM:a": "other",
        "": "other",
    }, got


def test_neutral_config_shape():
    """fusion-tuning-v1.md §2: neutral config is rrf, weights 1, source_weights 1, floor null."""
    t = T()
    got = t.neutral_config(validate_arm(arm(qdrant=True, fusion="fill")))
    assert got == {"fusion": "rrf", "weights": {"memory": 1.0, "bm25s": 1.0, "qdrant": 1.0},
                   "source_weights": {"memory": 1.0, "notes": 1.0, "conversations": 1.0},
                   "memory_floor": None}, got
    got2 = t.neutral_config(validate_arm(arm(bm25s=False, fusion="rrf", weights={"memory": 2})))
    assert got2["weights"] == {"memory": 1.0} and got2["memory_floor"] is None, got2


def _source_of(item_id: str) -> str:
    if item_id.startswith("mem:"):
        return "memory"
    if item_id.startswith("kh:"):
        return "notes"
    if item_id.startswith("conv:"):
        return "conversations"
    return "other"


def _ref_scores(channels, weights, sw):
    scores: dict[str, Fraction] = {}
    for c in channels:
        seen = set()
        rank = 0
        for h in c["hits"]:
            if h["id"] in seen:
                continue
            seen.add(h["id"])
            rank += 1
            w = Fraction(weights.get(c["name"], 1.0))
            scores[h["id"]] = scores.get(h["id"], Fraction(0)) + w / (60 + rank)
    src = {"memory": "memory", "notes": "notes", "conversations": "conversations"}
    for i in scores:
        s = _source_of(i)
        scores[i] *= Fraction(sw[src[s]]) if s in src else 1
    return scores


def test_score_formula_random_layouts_without_ties():
    """fusion-tuning-v1.md §2: score = source_weight · Σ w/(60+rank), desc on distinct scores."""
    t = T()
    rng = random.Random(8008)
    pool = [f"{p}{i}" for p in ("mem:m", "kh:k", "conv:c", "zz:o") for i in range(6)]
    checked = 0
    for _ in range(300):
        names = ["memory", "bm25s", "qdrant"]
        channels = [ch(n, *rng.sample(pool, rng.randint(1, 8))) for n in names]
        weights = {n: rng.choice([0.5, 1.0, 2.0, 3.0]) for n in names}
        sw = {s: rng.choice([0.5, 1.0, 2.0, 4.0]) for s in SOURCES}
        scores = _ref_scores(channels, weights, sw)
        if len(set(scores.values())) != len(scores):
            continue
        expected = sorted(scores, key=lambda i: -scores[i])
        got = ids_of(t.fuse_tuned(channels, config(weights, sw), len(expected)))
        assert got == expected, (
            f"channels={channels} weights={weights} sw={sw} got={got} expected={expected}"
        )
        checked += 1
        if checked >= 40:
            break
    assert checked >= 40, checked


def test_tie_break_best_rank_then_channel_order():
    """fusion-tuning-v1.md §2: ties break by best rank, then memory/bm25s/qdrant."""
    t = T()
    filler = [f"kh:f{i:02d}" for i in range(61)]
    # mem:y = 2/122 (rank 62 in memory, w=2); mem:x = 1/61 (rank 1 in bm25s, w=1): exact tie.
    # best rank (1 < 62) must decide before channel order (memory before bm25s).
    chans = [ch("memory", *filler, "mem:y"), ch("bm25s", "mem:x")]
    got = ids_of(t.fuse_tuned(chans, config({"memory": 2, "bm25s": 1}), 100))
    assert got.index("mem:x") < got.index("mem:y"), got
    # equal score 1/61, same best rank 1 -> channel order, not id order
    chans = [ch("memory", "mem:z"), ch("bm25s", "kh:a"), ch("qdrant", "conv:0")]
    got = ids_of(t.fuse_tuned(chans, config({"memory": 1, "bm25s": 1, "qdrant": 1}), 3))
    assert got == ["mem:z", "kh:a", "conv:0"], got


LAYOUTS = {
    "simple": [ch("memory", "mem:a", "kh:b"), ch("bm25s", "kh:b", "conv:c")],
    "duplicates_in_channel": [
        ch("memory", "mem:a", "mem:a", "kh:b", "mem:a"),
        ch("bm25s", "conv:c", "conv:c", "mem:a"),
        ch("qdrant", "kh:b", "kh:b"),
    ],
    "score_ties_id_vs_channel": [ch("memory", "mem:b", "mem:a"), ch("bm25s", "mem:a", "mem:b")],
    "three_channels_overlap": [
        ch("memory", "mem:1", "mem:2", "mem:3"),
        ch("bm25s", "mem:3", "kh:4", "mem:1"),
        ch("qdrant", "conv:5", "mem:2", "zz:6"),
    ],
    "empty_channel": [ch("memory"), ch("bm25s", "kh:x", "kh:y")],
    "status_kept": [ch("memory", ("mem:old", "stale"), "mem:new"), ch("bm25s", "mem:new")],
}


@pytest.mark.parametrize("weights", [{"memory": 1.0, "bm25s": 1.0, "qdrant": 1.0},
                                     {"memory": 2.0, "bm25s": 1.0, "qdrant": 0.5},
                                     {"memory": 0.0, "bm25s": 1.0, "qdrant": 1.0}],
                         ids=["equal", "weighted", "zero_weight"])
@pytest.mark.parametrize("layout", sorted(LAYOUTS))
@pytest.mark.parametrize("limit", [2, 10])
def test_fuse_tuned_equals_fuse_hits_when_source_weights_are_one(layout, weights, limit):
    """fusion-tuning-v1.md §2: source_weights=1 matches eval.tool.fuse.fuse_hits rrf."""
    t, f = T(), F()
    chans = LAYOUTS[layout]
    present = {c["name"] for c in chans}
    w = {k: v for k, v in weights.items() if k in present}
    expected = f.fuse_hits(copy.deepcopy(chans), {"fusion": "rrf", "weights": dict(w)}, limit)
    got = t.fuse_tuned(copy.deepcopy(chans), config(w), limit)
    assert got == expected, (
        f"layout={layout} weights={w} limit={limit} fuse_tuned={got} fuse_hits={expected}"
    )


BASE_SW_LAYOUT = [ch("memory", "mem:a"), ch("bm25s", "kh:b", "conv:c", "zz:d")]


@pytest.mark.parametrize("sw,expected", [
    ({"memory": 0.5}, ["kh:b", "conv:c", "zz:d", "mem:a"]),
    ({"memory": 2.0}, ["mem:a", "kh:b", "conv:c", "zz:d"]),
    ({"notes": 0.5}, ["mem:a", "conv:c", "zz:d", "kh:b"]),
    ({"notes": 2.0}, ["kh:b", "mem:a", "conv:c", "zz:d"]),
    ({"conversations": 0.5}, ["mem:a", "kh:b", "zz:d", "conv:c"]),
    ({"conversations": 2.0}, ["conv:c", "mem:a", "kh:b", "zz:d"]),
    ({"memory": 3.0, "notes": 3.0, "conversations": 3.0}, ["mem:a", "kh:b", "conv:c", "zz:d"]),
    ({"memory": 0.01, "notes": 0.01, "conversations": 0.01}, ["zz:d", "mem:a", "kh:b", "conv:c"]),
], ids=[
    "mem_down", "mem_up", "kh_down", "kh_up", "conv_down", "conv_up",
    "other_not_scaled_up", "other_not_scaled_down",
])
def test_source_weight_scales_by_prefix(sw, expected):
    """fusion-tuning-v1.md §2: source weight scales RRF by prefix mem:/kh:/conv:; other is 1."""
    t = T()
    cfg = config({"memory": 1, "bm25s": 1}, sw)
    got = ids_of(t.fuse_tuned(copy.deepcopy(BASE_SW_LAYOUT), cfg, 4))
    assert got == expected, f"sw={sw} got={got}"


def test_note_prefix_is_other_for_source_weights():
    """fusion-tuning-v1.md §2: only kh: is notes; note: is other and keeps weight 1."""
    t = T()
    chans = [ch("memory", "kh:k"), ch("bm25s", "note:n")]
    got = ids_of(t.fuse_tuned(chans, config({"memory": 1, "bm25s": 1}, {"notes": 0.01}), 2))
    assert got == ["note:n", "kh:k"], got


def test_source_weight_applies_to_id_from_any_channel():
    """fusion-tuning-v1.md §2: source weight is by id prefix after summing channels."""
    t = T()
    chans = [ch("memory", "kh:x"), ch("bm25s", "mem:y")]
    got = ids_of(t.fuse_tuned(chans, config({"memory": 1, "bm25s": 1}, {"memory": 2.0}), 2))
    assert got == ["mem:y", "kh:x"], got


def test_weight_zero_is_zero_score_not_channel_off():
    """fusion-tuning-v1.md §2: weight 0 gives 0 score, ranked after scored items, fills top-k."""
    t = T()
    chans = [ch("memory", "mem:a", "mem:b"), ch("bm25s", "kh:c")]
    got3 = ids_of(t.fuse_tuned(copy.deepcopy(chans), config({"memory": 0.0, "bm25s": 1.0}), 3))
    assert got3 == ["kh:c", "mem:a", "mem:b"], got3
    got2 = ids_of(t.fuse_tuned(copy.deepcopy(chans), config({"memory": 0.0, "bm25s": 1.0}), 2))
    assert got2 == ["kh:c", "mem:a"], got2
    # an id in a zero channel AND a weighted channel keeps the weighted part
    chans = [ch("memory", "mem:z", "mem:q"), ch("bm25s", "kh:c", "mem:q")]
    got = ids_of(t.fuse_tuned(chans, config({"memory": 0.0, "bm25s": 1.0}), 3))
    assert got == ["kh:c", "mem:q", "mem:z"], got


@pytest.mark.parametrize("floor,limit", [(1, 3), (2, 4), (3, 4), (4, 4)])
def test_memory_floor_uses_apply_memory_floor(floor, limit):
    """fusion-tuning-v1.md §2 + eval-ablation-v1.md §2: uses eval.tool.fuse.apply_memory_floor."""
    t, f = T(), F()
    chans = [
        ch("memory", "mem:a", "mem:b", "mem:c", "mem:a"),
        ch("bm25s", "kh:x", "kh:y", "mem:b", "kh:z"),
    ]
    w = {"memory": 1.0, "bm25s": 4.0}
    unfloored = ids_of(t.fuse_tuned(copy.deepcopy(chans), config(w), 100))
    lists = [("memory", ["mem:a", "mem:b", "mem:c"]), ("bm25s", ["kh:x", "kh:y", "mem:b", "kh:z"])]
    expected = list(f.apply_memory_floor(lists, unfloored, floor, limit))
    got = ids_of(t.fuse_tuned(copy.deepcopy(chans), config(w, floor=floor), limit))
    assert got == expected, (
        f"floor={floor} limit={limit} got={got} apply_memory_floor={expected} unfloored={unfloored}"
    )
    mem_in = [i for i in got if i in ("mem:a", "mem:b", "mem:c")]
    assert len(mem_in) >= min(floor, 3), got


# --------------------------------------------------------------------------
# §2 grid validation
# --------------------------------------------------------------------------

DEFAULT_GRID = {
    "weights": [0, 0.5, 1, 2, 4],
    "source_weights": [1],
    "memory_floor": [None, 1, 2, 3, 5, 7],
}


def _num(grid):
    return {k: [None if v is None else float(v) for v in vals] for k, vals in grid.items()}


def test_default_grid_k10():
    """fusion-tuning-v1.md §2: default grid when no grid is given (k=10 keeps every floor)."""
    got = T().validate_grid(None, 10)
    assert _num(got) == _num(DEFAULT_GRID), got
    assert _num(T().validate_grid({}, 10)) == _num(DEFAULT_GRID), (
        "empty explicit grid -> every key defaulted"
    )


@pytest.mark.parametrize(
    "k,floors",
    [
        (7, [None, 1, 2, 3, 5, 7]),
        (6, [None, 1, 2, 3, 5]),
        (5, [None, 1, 2, 3, 5]),
        (4, [None, 1, 2, 3]),
        (3, [None, 1, 2, 3]),
        (2, [None, 1, 2]),
        (1, [None, 1]),
    ],
)
def test_default_grid_trims_floors_above_k(k, floors):
    """fusion-tuning-v1.md §2: default floors > k removed (--k 5 -> [null,1,2,3,5])."""
    got = T().validate_grid(None, k)
    assert _num(got)["memory_floor"] == _num({"f": floors})["f"], got
    assert _num(got)["weights"] == [0.0, 0.5, 1.0, 2.0, 4.0], got


def test_explicit_grid_not_trimmed_and_missing_keys_defaulted():
    """fusion-tuning-v1.md §2: explicit grid kept untrimmed; missing keys take defaults."""
    t = T()
    got = t.validate_grid({"memory_floor": [None, 1, 5]}, 5)
    assert _num(got)["memory_floor"] == [None, 1.0, 5.0], got
    assert (
        _num(got)["weights"] == [0.0, 0.5, 1.0, 2.0, 4.0]
        and _num(got)["source_weights"] == [1.0]
    ), got
    got = t.validate_grid({"weights": [3]}, 10)
    assert _num(got) == {
        "weights": [3.0],
        "source_weights": [1.0],
        "memory_floor": [None, 1.0, 2.0, 3.0, 5.0, 7.0],
    }, got
    got = t.validate_grid({"source_weights": [0.5, 2]}, 10)
    assert (
        _num(got)["source_weights"] == [0.5, 2.0]
        and _num(got)["weights"] == [0.0, 0.5, 1.0, 2.0, 4.0]
    ), got


BAD_GRIDS = {
    "weight_negative": {"weights": [1, -1]},
    "weight_negative_small": {"weights": [-0.5]},
    "weight_nan": {"weights": [float("nan")]},
    "weight_inf": {"weights": [float("inf")]},
    "weight_neg_inf": {"weights": [float("-inf")]},
    "weight_bool_true": {"weights": [True]},
    "weight_bool_false": {"weights": [False]},
    "weight_string": {"weights": ["1"]},
    "weight_null": {"weights": [None]},
    "weight_empty": {"weights": []},
    "weight_not_list_number": {"weights": 1},
    "weight_not_list_string": {"weights": "1"},
    "weight_not_list_dict": {"weights": {"memory": [1]}},
    "sw_zero": {"source_weights": [0]},
    "sw_negative": {"source_weights": [-1]},
    "sw_nan": {"source_weights": [float("nan")]},
    "sw_inf": {"source_weights": [float("inf")]},
    "sw_bool": {"source_weights": [True]},
    "sw_string": {"source_weights": ["2"]},
    "sw_empty": {"source_weights": []},
    "sw_not_list": {"source_weights": 1},
    "floor_zero": {"memory_floor": [0]},
    "floor_k_plus_1": {"memory_floor": [None, 11]},
    "floor_fraction": {"memory_floor": [1.5]},
    "floor_bool": {"memory_floor": [True]},
    "floor_bool_false": {"memory_floor": [False]},
    "floor_negative": {"memory_floor": [-1]},
    "floor_string": {"memory_floor": ["1"]},
    "floor_nan": {"memory_floor": [float("nan")]},
    "floor_empty": {"memory_floor": []},
    "floor_not_list": {"memory_floor": 3},
    "unknown_key": {"weights": [1], "fusion": ["rrf"]},
    "unknown_key_only": {"bogus": [1]},
    "grid_is_list": [1, 2],
    "grid_is_string": "weights",
    "grid_is_number": 3,
}


@pytest.mark.parametrize("name", sorted(BAD_GRIDS))
def test_invalid_grid_rejected(name):
    """fusion-tuning-v1.md §2: illegal grid values raise invalid_grid."""
    expect_value_error(
        lambda: T().validate_grid(copy.deepcopy(BAD_GRIDS[name]), 10),
        "invalid_grid",
    )


def test_invalid_grid_explicit_floor_above_k():
    """fusion-tuning-v1.md §2: explicit grid is untrimmed, so floor > k (k=5, 7) fails."""
    expect_value_error(lambda: T().validate_grid({"memory_floor": [None, 7]}, 5), "invalid_grid")


def test_fit_fusion_rejects_invalid_grid():
    """fusion-tuning-v1.md §2: fit_fusion rejects a bad grid with invalid_grid."""
    t = T()
    ids = dev_ids("gridq", 1)
    fk = FakeBackend({ids[0]: [ch("memory", "mem:a")]})
    qs = [sb.question(ids[0], "ordinary", "alpha", gt_memory=["mem:a"])]
    expect_value_error(
        lambda: t.fit_fusion(
            qs, fk, validate_arm(arm(bm25s=False)), split="dev", k=2, grid={"weights": [-1]}
        ),
        "invalid_grid",
    )


# --------------------------------------------------------------------------
# §3 objective (fake backend, small explicit grids)
# --------------------------------------------------------------------------

def _fit(table, questions, base, *, k, grid, search="auto", **kw):
    t = T()
    fk = FakeBackend(table)
    rec = t.fit_fusion(
        questions, fk, validate_arm(base), split="dev", k=k, grid=grid, search=search, **kw
    )
    return rec, fk


def test_fit_retrieves_each_question_once_with_base_arm():
    """fusion-tuning-v1.md §2: each question retrieved once with (normalised) base arm."""
    ids = dev_ids("onceq", 3)
    table = {i: [ch("memory", "mem:junk"), ch("bm25s", f"mem:g{n}")] for n, i in enumerate(ids)}
    qs = [sb.question(i, "ordinary", "alpha", gt_memory=[f"mem:g{n}"]) for n, i in enumerate(ids)]
    base = arm()
    rec, fk = _fit(table, qs, base, k=1, grid={"weights": [1, 2], "memory_floor": [None]})
    assert [c[0] for c in fk.calls] == ids, fk.calls
    assert all(c[1] == validate_arm(base) for c in fk.calls), fk.calls


def test_feasibility_no_source_may_lose_hits():
    """fusion-tuning-v1.md §3: higher macro with fewer hits for a source is infeasible."""
    ids = dev_ids("feasq", 3)
    table = {ids[0]: [ch("memory", "mem:a"), ch("bm25s", "kh:n1")],
             ids[1]: [ch("memory", "mem:m2"), ch("bm25s", "kh:b")],
             ids[2]: [ch("memory", "mem:m3"), ch("bm25s", "conv:c")]}
    qs = [sb.question(ids[0], "ordinary", "a", gt_memory=["mem:a"]),
          sb.question(ids[1], "ordinary", "b", gt_notes=["kh:b"]),
          sb.question(ids[2], "ordinary", "c", gt_conversations=["conv:c"])]
    rec, _ = _fit(table, qs, arm(), k=1, grid={"weights": [1, 2], "memory_floor": [None]})
    assert rec["changed"] is False, rec["recommended"]
    assert rec["recommended_scores"]["by_source"]["memory"]["hit"] == 1, rec["recommended_scores"]


def test_feasibility_overall_may_not_drop():
    """fusion-tuning-v1.md §3: H_o(c) >= H_o(b) required even when sources hold & macro rises."""
    ids = dev_ids("feaso", 3)
    table = {
        ids[0]: [
            ch("memory", "mem:g1", "mem:x1", "mem:x1b"),
            ch("bm25s", "kh:y1", "kh:z1", "kh:w1"),
        ],
        ids[1]: [
            ch("memory", "kh:g2", "mem:x2", "mem:x2b"),
            ch("bm25s", "conv:y2", "conv:z2", "conv:w2"),
        ],
        ids[2]: [
            ch("memory", "mem:x3", "mem:w3", "mem:v3"),
            ch("bm25s", "mem:g3", "kh:g3", "conv:g3"),
        ],
    }
    qs = [
        sb.question(ids[0], "ordinary", "a", gt_memory=["mem:g1"]),
        sb.question(ids[1], "ordinary", "b", gt_notes=["kh:g2"]),
        sb.question(
            ids[2],
            "ordinary",
            "c",
            gt_memory=["mem:g3"],
            gt_notes=["kh:g3"],
            gt_conversations=["conv:g3"],
        ),
    ]
    rec, _ = _fit(table, qs, arm(), k=3, grid={"weights": [1, 2], "memory_floor": [None]})
    # (memory 1, bm25s 2) has macro 2/3 but H_o 1 < 2: infeasible; (1,1) is feasible and wins
    assert rec_weights(rec) == {"memory": 1.0, "bm25s": 1.0}, rec["recommended"]
    assert (
        rec["recommended_scores"]["overall"]["hit"] >= rec["baseline"]["overall"]["hit"]
    ), rec["recommended_scores"]


def test_feasibility_remember_may_not_drop():
    """fusion-tuning-v1.md §3: R(c) >= R(b) required; fewer remember_correct is infeasible."""
    ids = dev_ids("feasr", 2)
    table = {ids[0]: [ch("memory", "mem:n1", ("mem:o1", "stale")), ch("bm25s", "mem:n1", "kh:z1")],
             ids[1]: [ch("memory", "mem:x2", "mem:y2"), ch("bm25s", "kh:z2", "kh:g2")]}
    qs = [sb.question(ids[0], "stale", "a", gt_memory=["mem:n1"], gt_old=["mem:o1"]),
          sb.question(ids[1], "ordinary", "b", gt_notes=["kh:g2"])]
    rec, _ = _fit(table, qs, arm(), k=2, grid={"weights": [1, 2], "memory_floor": [None]})
    assert rec["baseline"]["remember"] == {"n": 1, "hit": 1}, rec["baseline"]
    assert rec["changed"] is False, (rec["recommended"], rec["recommended_scores"])
    assert rec["recommended_scores"]["remember"]["hit"] == 1, rec["recommended_scores"]


def _three_channel_layout(prefix, notes_rows, conv_rows):
    """notes_rows / conv_rows: list of (bm25s_has_gold, qdrant_has_gold)."""
    table, qs = {}, []
    ids = dev_ids(prefix, len(notes_rows) + len(conv_rows))
    for n, (qid, (b, q)) in enumerate(zip(ids, notes_rows + conv_rows, strict=True)):
        is_note = n < len(notes_rows)
        gold = f"kh:g{n}" if is_note else f"conv:g{n}"
        table[qid] = [ch("memory", f"mem:j{n}"),
                      ch("bm25s", gold if b else f"zz:b{n}"),
                      ch("qdrant", gold if q else f"zz:q{n}")]
        extra = {"gt_notes": [gold]} if is_note else {"gt_conversations": [gold]}
        qs.append(sb.question(qid, "ordinary", f"q {n}", **extra))
    return table, qs


def test_key2_macro_is_equal_weight_across_sources():
    """fusion-tuning-v1.md §3 key 2: macro = equal-weight mean over sources with N_s > 0."""
    # notes N=4: bm25s boost wins 2 notes; conv N=1: qdrant boost wins 1 conv
    table, qs = _three_channel_layout(
        "macroq",
        [(True, False), (True, False), (False, False), (False, False)],
        [(False, True)],
    )
    rec, _ = _fit(
        table, qs, arm(qdrant=True), k=1, grid={"weights": [1, 2], "memory_floor": [None]}
    )
    assert rec_weights(rec) == {"memory": 1.0, "bm25s": 1.0, "qdrant": 2.0}, rec["recommended"]
    # (0/4 + 1/1)/2, memory N=0 excluded
    assert rec["recommended_scores"]["macro"] == pytest.approx(0.5), rec["recommended_scores"]


def test_key3_overall_breaks_macro_tie():
    """fusion-tuning-v1.md §3 key 3: equal macro -> larger H_o wins (beats key 7 preference)."""
    # notes N=1 via qdrant; conv N=2 via bm25s
    table, qs = _three_channel_layout("hoq", [(False, True)], [(True, False), (True, False)])
    rec, _ = _fit(
        table, qs, arm(qdrant=True), k=1, grid={"weights": [1, 2], "memory_floor": [None]}
    )
    assert rec_weights(rec) == {"memory": 1.0, "bm25s": 2.0, "qdrant": 1.0}, (
        rec["recommended"],
        rec["recommended_scores"],
    )
    assert rec["recommended_scores"]["overall"]["hit"] == 2, rec["recommended_scores"]


def test_key4_remember_breaks_tie():
    """fusion-tuning-v1.md §3 key 4: equal macro/H_o -> larger R wins over nearer neutral."""
    ids = dev_ids("remq", 1)
    table = {
        ids[0]: [
            ch("memory", "mem:junk"),
            ch("bm25s", "mem:new"),
            ch("qdrant", ("mem:old", "stale")),
        ]
    }
    qs = [sb.question(ids[0], "stale", "a", gt_memory=["mem:new"], gt_old=["mem:old"])]
    rec, _ = _fit(
        table, qs, arm(qdrant=True), k=2, grid={"weights": [1, 2], "memory_floor": [None]}
    )
    assert rec_weights(rec) == {"memory": 1.0, "bm25s": 2.0, "qdrant": 2.0}, (
        rec["recommended"],
        rec["recommended_scores"],
    )
    assert rec["recommended_scores"]["remember"] == {"n": 1, "hit": 1}, rec["recommended_scores"]
    assert rec["changed"] is True


def _mrr_layout(prefix):
    ids = dev_ids(prefix, 1)
    table = {ids[0]: [ch("memory", "mem:junk"), ch("bm25s", "mem:g")]}
    qs = [sb.question(ids[0], "ordinary", "a", gt_memory=["mem:g"])]
    return table, qs


def test_key5_mrr_breaks_tie():
    """fusion-tuning-v1.md §3 key 5: equal macro/H_o/R -> larger MRR wins; changed is true."""
    table, qs = _mrr_layout("mrrq")
    rec, _ = _fit(table, qs, arm(), k=2, grid={"weights": [1, 2], "memory_floor": [None]})
    assert rec_weights(rec) == {"memory": 1.0, "bm25s": 2.0}, rec["recommended"]
    assert (
        rec["baseline"]["mrr"] == pytest.approx(0.5)
        and rec["recommended_scores"]["mrr"] == pytest.approx(1.0)
    ), rec
    assert rec["changed"] is True


def test_key6_distance_to_neutral_weights():
    """fusion-tuning-v1.md §3 key 6: ties on 1-5 -> nearest to neutral (Σ|w-1|) wins."""
    table, qs = _mrr_layout("distq")
    rec, _ = _fit(table, qs, arm(), k=2, grid={"weights": [0, 0.5, 1], "memory_floor": [None]})
    assert rec_weights(rec) == {"memory": 0.5, "bm25s": 1.0}, rec["recommended"]


def test_key6_distance_counts_source_weights():
    """fusion-tuning-v1.md §3 key 6: Σ|source_weight-1| counts; unused stay 1."""
    table, qs = _mrr_layout("distsw")
    rec, _ = _fit(
        table,
        qs,
        arm(),
        k=2,
        grid={"weights": [1, 2], "source_weights": [0.5, 1], "memory_floor": [None]},
    )
    assert rec_weights(rec) == {"memory": 1.0, "bm25s": 2.0}, rec["recommended"]
    assert {k: float(v) for k, v in rec["recommended"]["source_weights"].items()} == {
        "memory": 1.0,
        "notes": 1.0,
        "conversations": 1.0,
    }, rec["recommended"]
    assert rec["requires_source_weights"] is False


def test_key6_distance_counts_memory_floor():
    """fusion-tuning-v1.md §3 key 6: memory_floor adds to distance (beats key 7 '1' < 'null')."""
    ids = dev_ids("distfl", 1)
    table = {ids[0]: [ch("memory", "mem:g"), ch("bm25s", "mem:x")]}
    qs = [sb.question(ids[0], "ordinary", "a", gt_memory=["mem:g"])]
    # baseline puts mem:x first (mrr 1/2)
    base = arm(fusion="rrf", weights={"memory": 0.5, "bm25s": 1})
    rec, _ = _fit(table, qs, base, k=2, grid={"weights": [1], "memory_floor": [None, 1]})
    arm_ = rec["recommended"]["arm"]
    assert rec["changed"] is True and rec_weights(rec) == {"memory": 1.0, "bm25s": 1.0}, arm_
    assert arm_.get("memory_floor") is None, arm_


def test_key7_canonical_json_breaks_distance_tie():
    """fusion-tuning-v1.md §3 key 7: equal distance -> smaller canonical JSON wins."""
    table, qs = _mrr_layout("lexq")
    rec, _ = _fit(table, qs, arm(), k=2, grid={"weights": [0.5, 1, 1.5], "memory_floor": [None]})
    assert rec_weights(rec) == {"memory": 0.5, "bm25s": 1.0}, rec["recommended"]


def test_grid_result_independent_of_value_order():
    """fusion-tuning-v1.md §4: full-grid result depends only on §3 keys, not value order."""
    table, qs = _mrr_layout("orderq")
    a, _ = _fit(
        table, qs, arm(), k=2, grid={"weights": [0.5, 1, 1.5, 4], "memory_floor": [None, 1]}
    )
    b, _ = _fit(
        table, qs, arm(), k=2, grid={"weights": [4, 1.5, 1, 0.5], "memory_floor": [1, None]}
    )
    assert a["recommended"] == b["recommended"], (a["recommended"], b["recommended"])


def test_macro_compared_as_fraction_not_float():
    """fusion-tuning-v1.md §3: macro compared as Fraction (1/10+2/10 == 3/10+0) -> key 7."""
    # qdrant boost: 3 notes; bm25s boost: 1 note
    notes = [(True, True)] + [(False, True)] * 2 + [(False, False)] * 7
    # bm25s boost: 2 conv; qdrant boost: 0
    conv = [(True, False)] * 2 + [(False, False)] * 8
    table, qs = _three_channel_layout("fracq", notes, conv)
    rec, _ = _fit(
        table, qs, arm(qdrant=True), k=1, grid={"weights": [1, 2], "memory_floor": [None]}
    )
    assert rec_weights(rec) == {"memory": 1.0, "bm25s": 1.0, "qdrant": 2.0}, (
        rec["recommended"],
        rec["recommended_scores"],
    )


def test_requires_source_weights_true_when_tuned():
    """fusion-tuning-v1.md §2/§6: explicit source-weight grid sets requires_source_weights."""
    ids = dev_ids("swq", 1)
    table = {ids[0]: [ch("memory", "mem:junk"), ch("bm25s", "kh:g")]}
    qs = [sb.question(ids[0], "ordinary", "a", gt_notes=["kh:g"])]
    rec, _ = _fit(
        table,
        qs,
        arm(),
        k=1,
        grid={"weights": [1], "source_weights": [1, 2], "memory_floor": [None]},
    )
    assert {k: float(v) for k, v in rec["recommended"]["source_weights"].items()} == {
        "memory": 1.0,
        "notes": 2.0,
        "conversations": 1.0,
    }, rec["recommended"]
    assert rec["requires_source_weights"] is True and rec["changed"] is True, rec


# --------------------------------------------------------------------------
# §4 search
# --------------------------------------------------------------------------

def _one_channel(prefix):
    ids = dev_ids(prefix, 2)
    table = {ids[0]: [ch("memory", "mem:x", "mem:a")], ids[1]: [ch("memory", "mem:b")]}
    qs = [sb.question(ids[0], "ordinary", "a", gt_memory=["mem:a"]),
          sb.question(ids[1], "ordinary", "b", gt_memory=["mem:b"])]
    return table, qs


def test_auto_uses_grid_at_limit():
    """fusion-tuning-v1.md §4: --search auto with candidates <= 20000 -> full grid."""
    table, qs = _one_channel("autog")
    grid = {"weights": [float(i) for i in range(20000)], "memory_floor": [None]}
    rec, _ = _fit(table, qs, arm(bm25s=False), k=2, grid=grid)
    assert (
        rec["search"]["method"] == "grid" and rec["search"]["requested"] == "auto"
    ), rec["search"]
    assert rec["search"]["evaluated"] == 20000, rec["search"]


def test_auto_falls_back_to_coordinate_above_limit():
    """fusion-tuning-v1.md §4: --search auto with > 20000 -> coordinate ascent, <= 10 passes."""
    table, qs = _one_channel("autoc")
    grid = {"weights": [float(i) for i in range(20001)], "memory_floor": [None]}
    rec, _ = _fit(table, qs, arm(bm25s=False), k=2, grid=grid)
    assert (
        rec["search"]["method"] == "coordinate" and rec["search"]["requested"] == "auto"
    ), rec["search"]
    assert 1 <= rec["search"]["passes"] <= 10, rec["search"]


def test_search_grid_too_large():
    """fusion-tuning-v1.md §4: --search grid with > 20000 candidates -> grid_too_large."""
    table, qs = _one_channel("bigg")
    t = T()
    grid = {"weights": [float(i) for i in range(20001)], "memory_floor": [None]}
    expect_value_error(
        lambda: t.fit_fusion(
            qs,
            FakeBackend(table),
            validate_arm(arm(bm25s=False)),
            split="dev",
            k=2,
            grid=grid,
            search="grid",
        ),
        "grid_too_large",
    )


def test_search_coordinate_finds_move_and_reports_method():
    """fusion-tuning-v1.md §4: explicit coordinate ascent from neutral; passes <= 10."""
    table, qs = _mrr_layout("coordq")
    rec, _ = _fit(
        table, qs, arm(), k=2, grid={"weights": [1, 2], "memory_floor": [None]}, search="coordinate"
    )
    assert (
        rec["search"]["method"] == "coordinate" and rec["search"]["requested"] == "coordinate"
    ), rec["search"]
    assert 1 <= rec["search"]["passes"] <= 10, rec["search"]
    assert rec_weights(rec) == {"memory": 1.0, "bm25s": 2.0}, rec["recommended"]


def test_search_grid_explicit_requested():
    """fusion-tuning-v1.md §4: --search grid -> method grid, requested grid, full product."""
    table, qs = _mrr_layout("gridexp")
    grid = {"weights": [0, 1, 2], "source_weights": [1, 2], "memory_floor": [None, 1]}
    rec, _ = _fit(table, qs, arm(), k=2, grid=grid, search="grid")
    assert rec["search"]["method"] == "grid" and rec["search"]["requested"] == "grid", rec["search"]
    assert rec["search"]["evaluated"] == 3 * 3 * 2 * 2 * 2 * 2, rec["search"]


def test_search_bad_value_rejected():
    """fusion-tuning-v1.md §4: search is auto|coordinate|grid; invalid value raises ValueError."""
    table, qs = _mrr_layout("badsearch")
    with pytest.raises(ValueError) as info:
        T().fit_fusion(
            qs,
            FakeBackend(table),
            validate_arm(arm()),
            split="dev",
            k=2,
            grid={"weights": [1]},
            search="random",
        )
    assert info.value.args, info.value


def test_recommend_baseline_when_nothing_strictly_better():
    """fusion-tuning-v1.md §4: not strictly better on keys 1-5 -> keep base renamed tuned."""
    ids = dev_ids("sameq", 2)
    table = {i: [ch("memory", f"mem:g{n}"), ch("bm25s", f"mem:g{n}")] for n, i in enumerate(ids)}
    qs = [sb.question(i, "ordinary", "a", gt_memory=[f"mem:g{n}"]) for n, i in enumerate(ids)]
    base = arm(fusion="rrf", weights={"memory": 2})
    grid = {"weights": [0.5, 1, 2], "source_weights": [0.5, 1], "memory_floor": [None, 1]}
    rec, _ = _fit(table, qs, base, k=1, grid=grid)
    want = dict(validate_arm(base))
    want["name"] = "tuned"
    assert rec["changed"] is False, rec["recommended"]
    assert rec["recommended"]["arm"] == want, rec["recommended"]
    assert {k: float(v) for k, v in rec["recommended"]["source_weights"].items()} == {
        "memory": 1.0,
        "notes": 1.0,
        "conversations": 1.0,
    }
    assert rec["requires_source_weights"] is False
    assert rec["recommended_scores"] == rec["baseline"], (
        rec["recommended_scores"],
        rec["baseline"],
    )


# --------------------------------------------------------------------------
# §5 dev only
# --------------------------------------------------------------------------

@pytest.mark.parametrize("split", ["held-out", "all", "", "DEV", " dev", None, 0])
def test_fit_split_guard_before_iterating(split):
    """fusion-tuning-v1.md §5 + eval-bank-v1.md §4: split != 'dev' -> ValueError('split')."""
    ids = dev_ids("splitq", 2)
    rec = Recorder([sb.question(i, "ordinary", "a", gt_memory=["mem:a"]) for i in ids])
    fk = FakeBackend({i: [ch("memory", "mem:a")] for i in ids})
    expect_value_error(
        lambda: T().fit_fusion(
            rec,
            fk,
            validate_arm(arm(bm25s=False)),
            split=split,
            k=2,
            grid={"weights": [1], "memory_floor": [None]},
        ),
        "split",
    )
    assert rec.taken == 0 and fk.calls == [], (rec.taken, fk.calls)


@pytest.mark.parametrize("position", ["first", "last"])
def test_fit_held_out_id_rejected_without_retrieval(position):
    """fusion-tuning-v1.md §5: any held-out id -> ValueError('held_out_id'), 0 retrieve calls."""
    d = dev_ids("hoguard", 3)
    h = ho_ids("hoguard", 1)
    order = h + d if position == "first" else d + h
    qs = [sb.question(i, "ordinary", "a", gt_memory=["mem:a"]) for i in order]
    fk = FakeBackend({i: [ch("memory", "mem:a")] for i in order})
    expect_value_error(
        lambda: T().fit_fusion(
            qs,
            fk,
            validate_arm(arm(bm25s=False)),
            split="dev",
            k=2,
            grid={"weights": [1], "memory_floor": [None]},
        ),
        "held_out_id",
    )
    assert fk.calls == [], fk.calls


@pytest.mark.parametrize("cls", ["KernelIndex", "LexicalIndex"])
def test_restrict_aliases_keeps_dev_and_unowned(tmp_path, cls):
    """fusion-tuning-v1.md §5: restrict_aliases keeps dev and unowned alias items only."""
    mod = sb.require("eval.tool.kernel" if cls == "KernelIndex" else "eval.tool.lexical")
    d = dev_ids("aliasq", 2)
    h = ho_ids("aliasq", 1)
    qs = [
        sb.question(
            d[0], "alias", "where is the zephyr gamma kept", gt_memory=["mem:violet-harbor"]
        ),
        sb.question(d[1], "ordinary", "copper kettle tea", gt_memory=["mem:copper-kettle"]),
        sb.question(h[0], "alias", "violet harbor timetable", gt_memory=["mem:violet-harbor"]),
    ]
    aliases = [
        {
            "question_id": h[0],
            "alias": "zephyr gamma",
            "canonical": "violet harbor",
            "memory_id": "mem:violet-harbor",
        },
        {
            "question_id": d[1],
            "alias": "kettle thing",
            "canonical": "copper kettle",
            "memory_id": "mem:copper-kettle",
        },
        {
            "alias": "harbor bell",
            "canonical": "violet harbor",
            "memory_id": "mem:violet-harbor",
        },
    ]
    memories = {
        "mem:violet-harbor": "The violet harbor keeps the ferry timetable.",
        "mem:copper-kettle": "The copper kettle brews amber tea.",
    }
    root = sb.write_bank(tmp_path / "bank", qs, memories=memories, aliases=aliases)
    ix = getattr(mod, cls)(root)
    T().restrict_aliases(ix, "dev")
    got = list(ix.aliases)
    assert got == aliases[1:], got


def _alias_leak_bank(root: Path, owner_split: str) -> Path:
    d = dev_ids("leakq", 2)
    h = ho_ids("leakq", 1)
    owner = h[0] if owner_split == "held-out" else d[0]
    # ordinary questions: eval-bank-v1 §3 rule 8 only binds alias questions
    qs = [
        sb.question(
            d[0], "ordinary", "where is the zephyr gamma kept", gt_memory=["mem:violet-harbor"]
        ),
        sb.question(d[1], "ordinary", "copper kettle tea", gt_memory=["mem:copper-kettle"]),
        sb.question(h[0], "ordinary", "violet harbor timetable", gt_memory=["mem:violet-harbor"]),
    ]
    aliases = [
        {
            "question_id": owner,
            "alias": "zephyr gamma",
            "canonical": "violet harbor",
            "memory_id": "mem:violet-harbor",
        }
    ]
    memories = {
        "mem:violet-harbor": "The violet harbor keeps the ferry timetable.",
        "mem:copper-kettle": "The copper kettle brews amber tea.",
    }
    return sb.write_bank(root, qs, memories=memories, aliases=aliases)


def test_cli_fit_restricts_aliases_to_dev(tmp_path):
    """fusion-tuning-v1.md §5: CLI fit restricts aliases to dev (held-out cannot help dev)."""
    arms = sb.write_arms(tmp_path / "arms.json", [arm("m", bm25s=False, multihop=True)])
    grid = tmp_path / "grid.json"
    grid.write_text(json.dumps({"weights": [1], "memory_floor": [None]}), encoding="utf-8")
    hits = {}
    for owner in ("held-out", "dev"):
        bank = _alias_leak_bank(tmp_path / f"bank-{owner}", owner)
        out = tmp_path / f"out-{owner}"
        proc = cli(
            [
                "fit", "--bank", bank, "--arms", arms, "--base", "m",
                "--grid", grid, "--k", "1", "--out", out,
            ],
            tmp_path,
        )
        assert_ok(proc)
        rec = json.loads((out / "recommendation.json").read_text(encoding="utf-8"))
        assert rec["n"] == 2, rec["n"]
        hits[owner] = rec["baseline"]["by_source"]["memory"]["hit"]
    assert hits == {"held-out": 1, "dev": 2}, hits


# --------------------------------------------------------------------------
# CLI fixtures
# --------------------------------------------------------------------------

@pytest.fixture(scope="module")
def bank_a(tmp_path_factory):
    """Fabricated bank + one CLI fit (small grid); tests assert on ``proc``."""
    base = tmp_path_factory.mktemp("bank_a")
    info = sb.default_bank(base / "bank")
    arms = sb.write_arms(
        base / "arms.json",
        [arm("l0-memory", bm25s=False), arm("l4-all", qdrant=True, multihop=True)],
    )
    grid = base / "grid.json"
    grid.write_text(json.dumps({"weights": [1, 2], "memory_floor": [None, 2]}), encoding="utf-8")
    snapshot = {
        p.relative_to(base / "bank"): p.read_bytes()
        for p in (base / "bank").rglob("*")
        if p.is_file()
    }
    out = base / "fit"
    proc = cli(
        ["fit", "--bank", info["root"], "--arms", arms, "--base", "l4-all", "--grid", grid,
         "--out", out],
        base,
    )
    manifest = json.loads((base / "bank" / "manifest.json").read_text(encoding="utf-8"))
    return {"base": base, "info": info, "arms": arms, "grid": grid, "out": out, "proc": proc,
            "manifest": manifest, "snapshot": snapshot}


def _rec_a(bank_a) -> dict:
    assert_ok(bank_a["proc"])
    return json.loads((bank_a["out"] / "recommendation.json").read_text(encoding="utf-8"))


def _strings_forbidden(info) -> list[str]:
    out = []
    for q in info["questions"]:
        out += [
            q["id"],
            q["query"],
            *q["gt_memory"],
            *q["gt_notes"],
            *q["gt_conversations"],
            *q["gt_old"],
        ]
    out += [a["alias"] for a in info["aliases"]]
    return out


# --------------------------------------------------------------------------
# §6 recommendation file
# --------------------------------------------------------------------------

REC_FIELDS = {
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


def _check_scores(s, label):
    assert set(s) >= {"overall", "by_source", "remember", "macro", "mrr"}, (label, s)
    for part in (s["overall"], s["remember"], *[s["by_source"][x] for x in SOURCES]):
        assert (
            set(part) >= {"n", "hit"} and all(type(part[x]) is int for x in ("n", "hit"))
        ), (label, part)
    assert set(s["by_source"]) == set(SOURCES), (label, s["by_source"])
    assert isinstance(s["macro"], float) and isinstance(s["mrr"], float), (label, s)
    rates = [
        Fraction(s["by_source"][x]["hit"], s["by_source"][x]["n"])
        for x in SOURCES
        if s["by_source"][x]["n"] > 0
    ]
    assert s["macro"] == pytest.approx(float(sum(rates) / len(rates))), (label, s)


def test_cli_fit_recommendation_fields(bank_a):
    """fusion-tuning-v1.md §6: recommendation.json fields, types, schema, dev n, provenance."""
    rec = _rec_a(bank_a)
    info, manifest = bank_a["info"], bank_a["manifest"]
    assert REC_FIELDS <= set(rec), sorted(REC_FIELDS - set(rec))
    assert rec["schema"] == "fusion-tuning-v1", rec["schema"]
    assert rec["split"] == "dev" and rec["dev_pairs_selection_biased"] is True, rec
    assert (
        rec["bank_version"] == manifest["bank_version"]
        and rec["questions_sha256"] == manifest["questions_sha256"]
    ), rec
    assert (
        type(rec["n"]) is int and rec["n"] == len(info["dev_ids"])
    ), (rec["n"], len(info["dev_ids"]))
    assert type(rec["k"]) is int and rec["k"] == 10, rec["k"]
    base = validate_arm(arm("l4-all", qdrant=True, multihop=True))
    assert rec["base_arm"] == base, rec["base_arm"]
    assert set(rec["grid"]) == {"weights", "source_weights", "memory_floor"}, rec["grid"]
    assert set(rec["search"]) >= {"method", "requested", "evaluated", "passes"}, rec["search"]
    assert rec["search"]["requested"] == "auto" and rec["search"]["method"] == "grid", rec["search"]
    assert rec["search"]["evaluated"] == 2 ** 3 * 2, rec["search"]
    _check_scores(rec["baseline"], "baseline")
    _check_scores(rec["recommended_scores"], "recommended_scores")
    dev = [q for q in info["questions"] if q["id"] in info["dev_ids"]]
    assert rec["baseline"]["overall"]["n"] == len(dev)
    assert (
        rec["baseline"]["by_source"]["notes"]["n"] == sum(1 for q in dev if q["gt_notes"])
    ), rec["baseline"]
    assert (
        rec["baseline"]["by_source"]["conversations"]["n"]
        == sum(1 for q in dev if q["gt_conversations"])
    ), rec["baseline"]
    assert rec["baseline"]["remember"]["n"] == sum(
        1 for q in dev if q["category"] in ("stale", "conflict", "superseded")
    )
    r = rec["recommended"]
    assert set(r) >= {"arm", "source_weights"} and r["arm"]["name"] == "tuned", r
    assert validate_arm(copy.deepcopy(r["arm"])) == r["arm"], r["arm"]
    for key in ("memory", "bm25s", "qdrant", "multihop", "rerank"):
        assert r["arm"][key] == base[key], (key, r["arm"])
    assert set(r["source_weights"]) == set(SOURCES), r["source_weights"]
    assert isinstance(rec["requires_source_weights"], bool) and isinstance(rec["changed"], bool)
    assert rec["requires_source_weights"] == any(
        float(v) != 1.0 for v in r["source_weights"].values()
    )
    for key in ("memfw_version", "git_branch", "git_commit"):
        assert isinstance(rec[key], str), (key, rec[key])


def test_cli_fit_dev_pairs(bank_a):
    """fusion-tuning-v1.md §6 + eval-tool-v1.md §4: five dev pair groups with exact McNemar p."""
    rec = _rec_a(bank_a)
    pairs = rec["dev_pairs"]
    assert len(pairs) == 5, pairs
    for p in pairs:
        assert all(type(p[x]) is int for x in ("plus", "minus", "n")), p
        if "p_exact" in p:
            assert p["p_exact"] == pytest.approx(mcnemar_ref(p["plus"], p["minus"])), p


def test_cli_fit_fingerprint_recomputed(bank_a):
    """fusion-tuning-v1.md §6: fingerprint = sha256 of canonical JSON without the field."""
    rec = _rec_a(bank_a)
    assert rec["fingerprint"] == my_fingerprint(rec), (rec["fingerprint"], my_fingerprint(rec))


def test_fingerprint_non_ascii_not_escaped():
    """fusion-tuning-v1.md §6: canonical JSON keeps non-ASCII (ensure_ascii=False)."""
    table, qs = _mrr_layout("fpq")
    rec, _ = _fit(
        table,
        qs,
        arm(),
        k=2,
        grid={"weights": [1, 2], "memory_floor": [None]},
        bank_version="版本-α",
    )
    assert rec["bank_version"] == "版本-α"
    assert rec["fingerprint"] == my_fingerprint(rec), (rec["fingerprint"], my_fingerprint(rec))
    body = {k: v for k, v in rec.items() if k != "fingerprint"}
    escaped = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert rec["fingerprint"] != escaped


def test_cli_fit_no_question_content(bank_a):
    """fusion-tuning-v1.md §6: no question ids, queries, gold or hit ids in recommendation.json."""
    _rec_a(bank_a)
    text = (bank_a["out"] / "recommendation.json").read_text(encoding="utf-8")
    leaked = [s for s in _strings_forbidden(bank_a["info"]) if s in text]
    leaked += [p for p in ("mem:", "kh:", "conv:") if p in text]
    assert leaked == [], leaked


def test_cli_fit_writes_only_out_and_stdout_matches(bank_a):
    """fusion-tuning-v1.md §6/§8: only <out>/recommendation.json written; stdout == file."""
    rec = _rec_a(bank_a)
    proc = bank_a["proc"]
    assert json.loads(proc.stdout) == rec, proc.stdout[:300]
    assert sorted(p.name for p in bank_a["out"].iterdir()) == ["recommendation.json"]
    now = {
        p.relative_to(bank_a["base"] / "bank"): p.read_bytes()
        for p in (bank_a["base"] / "bank").rglob("*")
        if p.is_file()
    }
    assert now == bank_a["snapshot"], sorted(set(now) ^ set(bank_a["snapshot"]))
    top = sorted(p.name for p in bank_a["base"].iterdir())
    extra = [
        n
        for n in top
        if n not in ("bank", "arms.json", "grid.json", "fit") and not n.startswith("acc")
    ]
    assert extra == [], top


def test_cli_fit_default_grid_k5(tmp_path, bank_a):
    """fusion-tuning-v1.md §2: CLI --k 5 without --grid trims floors to [null,1,2,3,5]."""
    out = tmp_path / "out"
    proc = cli(
        [
            "fit", "--bank", bank_a["info"]["root"], "--arms", bank_a["arms"],
            "--base", "l0-memory", "--k", "5", "--out", out,
        ],
        tmp_path,
    )
    assert_ok(proc)
    rec = json.loads((out / "recommendation.json").read_text(encoding="utf-8"))
    assert rec["k"] == 5 and rec["grid"]["memory_floor"] == [None, 1, 2, 3, 5], rec["grid"]
    assert [float(x) for x in rec["grid"]["weights"]] == [0.0, 0.5, 1.0, 2.0, 4.0], rec["grid"]
    assert [float(x) for x in rec["grid"]["source_weights"]] == [1.0], rec["grid"]


def test_cli_default_backend_is_kernel(tmp_path, bank_a):
    """fusion-tuning-v1.md §8: default backend is kernel (== --backend kernel, != lexical)."""
    outs = {}
    for name, extra in (
        ("default", []),
        ("kernel", ["--backend", "kernel"]),
        ("lexical", ["--backend", "lexical"]),
    ):
        out = tmp_path / name
        proc = cli(
            [
                "fit", "--bank", bank_a["info"]["root"], "--arms", bank_a["arms"],
                "--base", "l4-all", "--grid", bank_a["grid"], *extra, "--out", out,
            ],
            tmp_path,
        )
        assert_ok(proc)
        outs[name] = json.loads((out / "recommendation.json").read_text(encoding="utf-8"))
    assert outs["default"] == outs["kernel"], (
        outs["default"]["baseline"],
        outs["kernel"]["baseline"],
    )
    assert outs["default"]["baseline"] != outs["lexical"]["baseline"], (
        "fixture cannot tell kernel from lexical"
    )


def test_tool_runner_default_output_unchanged(tmp_path):
    """fusion-tuning-v1.md 前言/§6: `python -m eval.tool run` matches previous tool (no timing)."""
    sb.require("eval.tool.tuning")
    info = sb.default_bank(tmp_path / "bank")
    arms = sb.write_arms(
        tmp_path / "arms.json",
        [
            arm("l0-memory", bm25s=False),
            arm("l4-all", qdrant=True, multihop=True),
            arm("fuse-rrf", qdrant=True, multihop=True, fusion="rrf"),
        ],
    )
    tip = sb.export_ref("HEAD", tmp_path / "tip")
    prev = sb.export_ref(sb.PREVIOUS_TOOL, tmp_path / "prev")
    res = {}
    for name, tree in (("tip", tip), ("prev", prev)):
        out = tmp_path / f"out-{name}"
        proc = sb.run_module_at(
            tree,
            "eval.tool",
            ["run", "--bank", str(info["root"]), "--arms", str(arms), "--out", str(out)],
            home=tmp_path,
            extra_env=CLI_ENV,
        )
        assert proc.returncode == 0, (name, proc.stderr[-500:])
        files = {}
        for p in sorted(out.iterdir()):
            if p.suffix == ".json":
                files[p.name] = sb.strip_timing(json.loads(p.read_text(encoding="utf-8")))
            elif p.suffix == ".jsonl":
                files[p.name] = [sb.strip_timing(r) for r in sb.read_jsonl(p)]
            else:
                files[p.name] = p.read_bytes()
        res[name] = files
    assert sorted(res["tip"]) == sorted(res["prev"]), (sorted(res["tip"]), sorted(res["prev"]))
    for name in res["tip"]:
        assert res["tip"][name] == res["prev"][name], name


# --------------------------------------------------------------------------
# §7 accept (library)
# --------------------------------------------------------------------------

SHA_A = "a" * 64


def _boost_rec() -> dict:
    """Changed rec: base fill (memory, bm25s); recommended rrf memory 1 bm25s 2, k=1."""
    ids = dev_ids("recdev", 2)
    table = {i: [ch("memory", f"mem:j{n}"), ch("bm25s", f"mem:g{n}")] for n, i in enumerate(ids)}
    qs = [sb.question(i, "ordinary", "a", gt_memory=[f"mem:g{n}"]) for n, i in enumerate(ids)]
    rec, _ = _fit(table, qs, arm(), k=1, grid={"weights": [1, 2], "memory_floor": [None]},
                  bank_version="synthetic-accept", questions_sha256=SHA_A)
    assert (
        rec["changed"] is True and rec_weights(rec) == {"memory": 1.0, "bm25s": 2.0}
    ), rec["recommended"]
    return rec


def _unchanged_rec() -> dict:
    ids = dev_ids("recsame", 1)
    table = {ids[0]: [ch("memory", "mem:g"), ch("bm25s", "mem:g")]}
    qs = [sb.question(ids[0], "ordinary", "a", gt_memory=["mem:g"])]
    rec, _ = _fit(table, qs, arm(), k=1, grid={"weights": [1, 2], "memory_floor": [None]},
                  bank_version="synthetic-accept", questions_sha256=SHA_A)
    assert rec["changed"] is False, rec["recommended"]
    return rec


def _held_out(prefix, n, *, rec_wins: bool):
    ids = ho_ids(prefix, n)
    table, qs = {}, []
    for k_, i in enumerate(ids):
        if rec_wins:   # baseline fill takes memory junk; recommended (bm25s x2) takes the gold
            table[i] = [ch("memory", f"mem:j{k_}"), ch("bm25s", f"mem:g{k_}")]
        else:
            table[i] = [ch("memory", f"mem:g{k_}"), ch("bm25s", f"mem:j{k_}")]
        qs.append(sb.question(i, "ordinary", "a", gt_memory=[f"mem:g{k_}"]))
    return table, qs


def _pairs_by_source(res):
    return {p["source"]: p for p in res["pairs"]}


def _check_holm(res):
    pairs = [p for p in res["pairs"] if "p_holm" in p]
    ps = [p["p_exact"] for p in pairs]
    for p, want in zip(pairs, holm_ref(ps), strict=True):
        assert p["p_exact"] == pytest.approx(mcnemar_ref(p["plus"], p["minus"])), p
        assert p["p_holm"] == pytest.approx(want), (p, ps)


def test_accept_improved():
    """fusion-tuning-v1.md §7: +7/-0 on overall+memory (Holm m=2, p=0.03125) -> improved."""
    rec = _boost_rec()
    table, qs = _held_out("hoimp", 7, rec_wins=True)
    fk = FakeBackend(table)
    res = T().accept(qs, fk, rec, split="held-out", questions_sha256=SHA_A)
    assert len(fk.calls) == 7, fk.calls
    assert res["verdict"] == {
        "no_regression": True,
        "improved": True,
        "any_minus_gt_plus": False,
    }, res["verdict"]
    p = _pairs_by_source(res)
    assert (
        (p["overall"]["plus"], p["overall"]["minus"]) == (7, 0)
        and (p["memory"]["plus"], p["memory"]["minus"]) == (7, 0)
    ), res["pairs"]
    assert p["memory"]["p_holm"] == pytest.approx(0.03125), p["memory"]
    _check_holm(res)


def test_accept_significant_regression():
    """fusion-tuning-v1.md §7: -7/+0 -> no_regression false, improved false, minus > plus."""
    rec = _boost_rec()
    table, qs = _held_out("horeg", 7, rec_wins=False)
    res = T().accept(qs, FakeBackend(table), rec, split="held-out")
    assert res["verdict"] == {
        "no_regression": False,
        "improved": False,
        "any_minus_gt_plus": True,
    }, (res["verdict"], res["pairs"])
    _check_holm(res)


def test_accept_small_regression_is_not_significant():
    """fusion-tuning-v1.md §7: -4/+0 (p=0.125) -> no_regression true, any_minus_gt_plus true."""
    rec = _boost_rec()
    table, qs = _held_out("hosmall", 4, rec_wins=False)
    res = T().accept(qs, FakeBackend(table), rec, split="held-out")
    p = _pairs_by_source(res)
    assert p["memory"]["p_exact"] == pytest.approx(0.125), p["memory"]
    assert res["verdict"] == {
        "no_regression": True,
        "improved": False,
        "any_minus_gt_plus": True,
    }, res["verdict"]
    _check_holm(res)


def test_accept_unchanged_fill_recommendation_uses_fuse_hits():
    """fusion-tuning-v1.md §7: unchanged fill uses fuse_hits -> equal to baseline, pairs 0/0."""
    rec = _unchanged_rec()
    table, qs = _held_out("hofill", 5, rec_wins=True)
    res = T().accept(qs, FakeBackend(table), rec, split="held-out")
    assert all(p["plus"] == 0 and p["minus"] == 0 for p in res["pairs"]), res["pairs"]
    assert res["verdict"] == {
        "no_regression": True,
        "improved": False,
        "any_minus_gt_plus": False,
    }, res["verdict"]


def test_accept_result_fields_without_content():
    """fusion-tuning-v1.md §7: acceptance result fields and no leaked question/hit ids."""
    rec = _boost_rec()
    table, qs = _held_out("hofields", 3, rec_wins=True)
    res = T().accept(qs, FakeBackend(table), rec, split="held-out")
    want_keys = {
        "schema",
        "fingerprint",
        "bank_version",
        "questions_sha256",
        "split",
        "n",
        "pairs",
        "verdict",
    }
    assert set(res) >= want_keys, sorted(res)
    assert res["schema"] == "fusion-tuning-v1-acceptance", res["schema"]
    assert res["fingerprint"] == rec["fingerprint"] and res["bank_version"] == "synthetic-accept"
    assert res["split"] == "held-out" and res["n"] == 3, res
    srcs = [p["source"] for p in res["pairs"]]
    assert {"overall", "memory"} <= set(srcs) <= {"overall", *SOURCES, "remember_correct"}, srcs
    assert all(
        "p_exact" in p and "p_holm" in p
        for p in res["pairs"]
        if p["source"] in ("overall", "memory")
    ), res["pairs"]
    text = json.dumps(res, ensure_ascii=False)
    leaked = [s for q in qs for s in (q["id"], *q["gt_memory"])] + [
        p for p in ("mem:", "kh:", "conv:") if p in text
    ]
    assert [s for s in leaked if s in text] == [], [s for s in leaked if s in text]


@pytest.mark.parametrize("split", ["dev", "all", "", None, "held_out"])
def test_accept_split_guard_before_iterating(split):
    """fusion-tuning-v1.md §7: accept only split='held-out'; else ValueError('split')."""
    rec = _boost_rec()
    table, qs = _held_out("hosplit", 2, rec_wins=True)
    r = Recorder(qs)
    fk = FakeBackend(table)
    expect_value_error(lambda: T().accept(r, fk, rec, split=split), "split")
    assert r.taken == 0 and fk.calls == [], (r.taken, fk.calls)


def test_accept_dev_id_rejected():
    """fusion-tuning-v1.md §7: a dev id among the questions -> ValueError("dev_id")."""
    rec = _boost_rec()
    table, qs = _held_out("hodev", 2, rec_wins=True)
    d = dev_ids("hodev", 1)[0]
    table[d] = [ch("memory", "mem:j"), ch("bm25s", "mem:g")]
    qs = qs + [sb.question(d, "ordinary", "a", gt_memory=["mem:g"])]
    expect_value_error(lambda: T().accept(qs, FakeBackend(table), rec, split="held-out"), "dev_id")


def test_accept_fingerprint_mismatch_before_reading():
    """fusion-tuning-v1.md §7: tampered recommendation -> ValueError('fingerprint')."""
    rec = _boost_rec()
    rec["recommended"]["arm"]["weights"]["bm25s"] = 4.0
    table, qs = _held_out("hofp", 2, rec_wins=True)
    r, fk = Recorder(qs), FakeBackend(table)
    expect_value_error(lambda: T().accept(r, fk, rec, split="held-out"), "fingerprint")
    assert r.taken == 0 and fk.calls == []


def test_accept_bank_mismatch_before_reading():
    """fusion-tuning-v1.md §7: mismatched questions_sha256 -> bank_mismatch; None skips check."""
    rec = _boost_rec()
    table, qs = _held_out("hobank", 2, rec_wins=True)
    r, fk = Recorder(qs), FakeBackend(table)
    expect_value_error(
        lambda: T().accept(r, fk, rec, split="held-out", questions_sha256="b" * 64),
        "bank_mismatch",
    )
    assert r.taken == 0 and fk.calls == []
    res = T().accept(qs, FakeBackend(table), rec, split="held-out", questions_sha256=None)
    assert res["n"] == 2


def _set(path, value):
    def mut(rec):
        node = rec
        for p in path[:-1]:
            node = node[p]
        node[path[-1]] = value
    return mut


def _del(path):
    def mut(rec):
        node = rec
        for p in path[:-1]:
            node = node[p]
        del node[path[-1]]
    return mut


def _fill_like_base(extra=None, sw=None):
    def mut(rec):
        a = dict(rec["base_arm"])
        a["name"] = "tuned"
        a.update(extra or {})
        rec["recommended"]["arm"] = a
        if sw:
            rec["recommended"]["source_weights"].update(sw)
    return mut


RA = ("recommended", "arm")
BAD_RECS = {
    "k_zero": _set(("k",), 0),
    "k_negative": _set(("k",), -1),
    "k_fraction": _set(("k",), 1.5),
    "k_bool": _set(("k",), True),
    "k_string": _set(("k",), "1"),
    "k_null": _set(("k",), None),
    "k_missing": _del(("k",)),
    "base_arm_invalid_fusion": _set(("base_arm", "fusion"), "zip"),
    "base_arm_missing": _del(("base_arm",)),
    "rec_arm_invalid_fusion": _set(RA + ("fusion",), "zip"),
    "rec_arm_negative_weight": _set(RA + ("weights", "bm25s"), -1.0),
    "rec_arm_bad_name": _set(RA + ("name",), "Not A Name"),
    "rec_arm_missing": _del(RA),
    "switch_memory": _set(RA + ("memory",), False),
    "switch_bm25s": _set(RA + ("bm25s",), False),
    "switch_qdrant": _set(RA + ("qdrant",), True),
    "switch_multihop": _set(RA + ("multihop",), True),
    "switch_rerank": _set(RA + ("rerank",), True),
    "weight_key_not_open": _set(RA + ("weights", "qdrant"), 1.0),
    "floor_zero": _set(RA + ("memory_floor",), 0),
    "floor_above_k": _set(RA + ("memory_floor",), 2),
    "floor_fraction": _set(RA + ("memory_floor",), 1.5),
    "floor_bool": _set(RA + ("memory_floor",), True),
    "floor_string": _set(RA + ("memory_floor",), "1"),
    "weight_nan": _set(RA + ("weights", "bm25s"), float("nan")),
    "weight_inf": _set(RA + ("weights", "bm25s"), float("inf")),
    "sw_missing_key": _del(("recommended", "source_weights", "notes")),
    "sw_extra_key": _set(("recommended", "source_weights", "other"), 1.0),
    "sw_zero": _set(("recommended", "source_weights", "notes"), 0.0),
    "sw_negative": _set(("recommended", "source_weights", "memory"), -1.0),
    "sw_nan": _set(("recommended", "source_weights", "conversations"), float("nan")),
    "sw_inf": _set(("recommended", "source_weights", "conversations"), float("inf")),
    "sw_string": _set(("recommended", "source_weights", "notes"), "1"),
    "sw_null": _set(("recommended", "source_weights", "notes"), None),
    "sw_missing": _del(("recommended", "source_weights")),
    "fill_other_weights": _fill_like_base({"weights": {"memory": 2.0}}),
    "fill_other_floor": _fill_like_base({"memory_floor": 1}),
    "fill_other_switch": _fill_like_base({"multihop": True}),
    "fill_source_weights_not_one": _fill_like_base(sw={"notes": 2.0}),
}


@pytest.mark.parametrize("name", sorted(BAD_RECS))
def test_accept_structural_checks_before_reading(name):
    """fusion-tuning-v1.md §7: bad recommendation structure -> ValueError('recommendation')."""
    rec = _boost_rec()
    BAD_RECS[name](rec)
    rec = refingerprint(rec)
    table, qs = _held_out("hostruct", 2, rec_wins=True)
    r, fk = Recorder(qs), FakeBackend(table)
    expect_value_error(lambda: T().accept(r, fk, rec, split="held-out"), "recommendation")
    assert r.taken == 0 and fk.calls == [], (r.taken, len(fk.calls))


def test_accept_fill_identical_to_base_is_valid():
    """fusion-tuning-v1.md §7 (control): fill arm == base (except name) with sw=1 is valid."""
    rec = _boost_rec()
    _fill_like_base()(rec)
    for s in SOURCES:
        rec["recommended"]["source_weights"][s] = 1.0
    rec = refingerprint(rec)
    table, qs = _held_out("hofillok", 2, rec_wins=True)
    res = T().accept(qs, FakeBackend(table), rec, split="held-out")
    assert all(p["plus"] == 0 and p["minus"] == 0 for p in res["pairs"]), res["pairs"]


@pytest.mark.parametrize(
    "ps",
    [
        [],
        [0.01],
        [0.01, 0.04, 0.03],
        [0.5, 0.6],
        [0.01, 0.02, 0.03, 0.04],
        [0.2, 0.2, 0.01],
        [1.0, 0.001, 0.3, 0.049, 0.5],
    ],
)
def test_holm_matches_reference(ps):
    """fusion-tuning-v1.md §7: Holm step-down, monotone, capped at 1 (vs tester oracle)."""
    got = list(T().holm(ps))
    assert got == pytest.approx(holm_ref(ps)), (ps, got, holm_ref(ps))
    assert all(v <= 1.0 for v in got), got


# --------------------------------------------------------------------------
# §7 accept (CLI, ledger)
# --------------------------------------------------------------------------

def _accept(bank_root, rec_path, ledger, out, home):
    return cli(
        ["accept", "--bank", bank_root, "--recommendation", rec_path, "--ledger", ledger,
         "--out", out],
        home,
    )


def _write_rec(path: Path, rec: dict) -> Path:
    path.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    return path


def _rec_for_bank(rec: dict, bank_root: Path) -> dict:
    rec = copy.deepcopy(rec)
    manifest = json.loads((bank_root / "manifest.json").read_text(encoding="utf-8"))
    rec["questions_sha256"] = manifest["questions_sha256"]
    return refingerprint(rec)


def _ledger_row_a(bank_a) -> dict:
    info = bank_a["info"]
    ho = [q for q in info["questions"] if q["id"] in info["held_out_ids"]]
    ids = sorted({q["id"] for q in ho})
    return {"questions_sha256": bank_a["manifest"]["questions_sha256"],
            "held_out_sha256": sha("\n".join(ids)),
            "held_out_ids": sorted(sha(i) for i in ids),
            "held_out_queries": sorted(sha(norm_query(q["query"])) for q in ho)}


def test_cli_accept_writes_acceptance_and_ledger(tmp_path, bank_a):
    """fusion-tuning-v1.md §7/§8: CLI accept writes acceptance.json and hash-only ledger row."""
    rec = _rec_a(bank_a)
    ledger, out = tmp_path / "ledger.jsonl", tmp_path / "acc"
    proc = _accept(
        bank_a["info"]["root"], bank_a["out"] / "recommendation.json", ledger, out, tmp_path
    )
    assert_ok(proc)
    acc = json.loads((out / "acceptance.json").read_text(encoding="utf-8"))
    assert json.loads(proc.stdout) == acc
    assert acc["schema"] == "fusion-tuning-v1-acceptance" and acc["split"] == "held-out", acc
    assert (
        acc["fingerprint"] == rec["fingerprint"]
        and acc["n"] == len(bank_a["info"]["held_out_ids"])
    ), acc
    assert acc["questions_sha256"] == bank_a["manifest"]["questions_sha256"]
    assert acc["bank_version"] == bank_a["manifest"]["bank_version"]
    assert set(acc["verdict"]) == {"no_regression", "improved", "any_minus_gt_plus"}, acc["verdict"]
    _check_holm(acc)
    text = (out / "acceptance.json").read_text(encoding="utf-8")
    assert [s for s in _strings_forbidden(bank_a["info"]) if s in text] == []
    rows = sb.read_jsonl(ledger)
    assert len(rows) == 1, rows
    want = _ledger_row_a(bank_a)
    want.update(fingerprint=rec["fingerprint"], bank_version=bank_a["manifest"]["bank_version"])
    assert {k: rows[0].get(k) for k in want} == want, rows[0]
    ltext = ledger.read_text(encoding="utf-8")
    leaked = [s for s in _strings_forbidden(bank_a["info"]) if s in ltext]
    assert leaked == [], leaked


def test_cli_accept_requires_ledger(tmp_path, bank_a):
    """fusion-tuning-v1.md §7/§8: accept without --ledger -> exit 2, stderr 'arguments'."""
    proc = cli(
        [
            "accept", "--bank", bank_a["info"]["root"],
            "--recommendation", bank_a["out"] / "recommendation.json",
            "--out", tmp_path / "acc",
        ],
        tmp_path,
    )
    assert_fail(proc, "arguments")
    assert not (tmp_path / "acc" / "acceptance.json").exists()


def test_cli_accept_same_bank_twice_rejected(tmp_path, bank_a):
    """fusion-tuning-v1.md §7: second accept on same held-out -> held_out_used; 1 ledger row."""
    ledger = tmp_path / "ledger.jsonl"
    rec_path = bank_a["out"] / "recommendation.json"
    assert_ok(_accept(bank_a["info"]["root"], rec_path, ledger, tmp_path / "a1", tmp_path))
    proc = _accept(bank_a["info"]["root"], rec_path, ledger, tmp_path / "a2", tmp_path)
    assert_fail(proc, "held_out_used")
    assert len(sb.read_jsonl(ledger)) == 1


def _fake_row(**match) -> dict:
    row = {"questions_sha256": sha("q-other"), "held_out_sha256": sha("h-other"),
           "held_out_ids": [sha("id-other")], "held_out_queries": [sha("query other")],
           "fingerprint": sha("fp-other"), "bank_version": "other-bank"}
    row.update(match)
    return row


@pytest.mark.parametrize(
    "cond",
    ["questions_sha256", "held_out_sha256", "held_out_ids", "held_out_queries"],
)
def test_cli_accept_ledger_each_condition_alone(tmp_path, bank_a, cond):
    """fusion-tuning-v1.md §7: each reuse condition alone in ledger -> held_out_used."""
    _rec_a(bank_a)
    want = _ledger_row_a(bank_a)
    value = (
        want[cond]
        if cond in ("questions_sha256", "held_out_sha256")
        else sorted([sha("x"), want[cond][2]])
    )
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(json.dumps(_fake_row(**{cond: value})) + "\n", encoding="utf-8")
    proc = _accept(
        bank_a["info"]["root"], bank_a["out"] / "recommendation.json",
        ledger, tmp_path / "acc", tmp_path,
    )
    assert_fail(proc, "held_out_used")
    assert len(sb.read_jsonl(ledger)) == 1, ledger.read_text()
    assert not (tmp_path / "acc" / "acceptance.json").exists()


def test_cli_accept_unrelated_ledger_row_allows(tmp_path, bank_a):
    """fusion-tuning-v1.md §7 (control): unrelated ledger row -> accepted and appended."""
    _rec_a(bank_a)
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(json.dumps(_fake_row()) + "\n", encoding="utf-8")
    assert_ok(
        _accept(
            bank_a["info"]["root"], bank_a["out"] / "recommendation.json",
            ledger, tmp_path / "acc", tmp_path,
        )
    )
    assert len(sb.read_jsonl(ledger)) == 2


def _variant_bank(root: Path, bank_a, *, keep_ids: list[str], new_prefix: str, n_new: int,
                  query_of=None) -> Path:
    """Dev questions of bank A + kept held-out + new held-out questions, shuffled."""
    info = bank_a["info"]
    qmap = {q["id"]: q for q in info["questions"]}
    qs = [qmap[i] for i in info["dev_ids"]]
    for i in keep_ids:
        q = dict(qmap[i])
        if query_of:
            q["query"] = query_of(q)
        else:
            q["query"] = f"Fresh wording for record {i.split('-')[-1]} {new_prefix}"
        qs.append(q)
    memories = {}
    for n, qid in enumerate(ho_ids(new_prefix, n_new)):
        mid = f"mem:{new_prefix}-{n}"
        memories[mid] = f"The {new_prefix} record number {n} lists a lantern."
        qs.append(
            sb.question(qid, "ordinary", f"Which lantern record {new_prefix} {n}", gt_memory=[mid])
        )
    random.Random(7).shuffle(qs)
    for q in qs:
        for mid in q["gt_memory"] + q["gt_old"]:
            memories.setdefault(mid, f"Synthetic record {mid.split(':', 1)[1]}.")
    return sb.write_bank(root, qs, memories=memories, aliases=_aliases_for(info, qs))


def _aliases_for(info, qs):
    present = {q["id"] for q in qs}
    return [a for a in info["aliases"] if a["question_id"] in present]


def _consume_a(tmp_path, bank_a) -> Path:
    ledger = tmp_path / "ledger.jsonl"
    assert_ok(
        _accept(
            bank_a["info"]["root"], bank_a["out"] / "recommendation.json",
            ledger, tmp_path / "a1", tmp_path,
        )
    )
    return ledger


def test_cli_accept_overlapping_ids_after_reorder_delete_add(tmp_path, bank_a):
    """fusion-tuning-v1.md §7: same held-out id after reorder/delete/add -> held_out_used."""
    rec = _rec_a(bank_a)
    ledger = _consume_a(tmp_path, bank_a)
    keep = [bank_a["info"]["held_out_ids"][1]]
    bank_b = _variant_bank(tmp_path / "bank_b", bank_a, keep_ids=keep, new_prefix="addedq", n_new=2)
    rec_b = _write_rec(tmp_path / "rec_b.json", _rec_for_bank(rec, bank_b))
    proc = _accept(bank_b, rec_b, ledger, tmp_path / "a2", tmp_path)
    assert_fail(proc, "held_out_used")
    assert len(sb.read_jsonl(ledger)) == 1


def test_cli_accept_overlapping_queries_with_renamed_ids(tmp_path, bank_a):
    """fusion-tuning-v1.md §7: renamed id with matching normalised query -> held_out_used."""
    rec = _rec_a(bank_a)
    ledger = _consume_a(tmp_path, bank_a)
    info = bank_a["info"]
    old = [q for q in info["questions"] if q["id"] in info["held_out_ids"]][0]
    qs = [q for q in info["questions"] if q["id"] in info["dev_ids"]]
    new_id = ho_ids("renamedq", 1)[0]
    normed = old["query"].upper().replace(" ", "   ")
    qs.append(sb.question(new_id, "ordinary", normed, gt_memory=["mem:renamed"]))
    memories = {
        "mem:renamed": "A renamed synthetic record.",
        **{m: "x" for q in qs for m in q["gt_memory"] + q["gt_old"] if m != "mem:renamed"},
    }
    bank_c = sb.write_bank(
        tmp_path / "bank_c", qs, memories=memories, aliases=_aliases_for(info, qs)
    )
    rec_c = _write_rec(tmp_path / "rec_c.json", _rec_for_bank(rec, bank_c))
    proc = _accept(bank_c, rec_c, ledger, tmp_path / "a2", tmp_path)
    assert_fail(proc, "held_out_used")


def test_cli_accept_new_ids_and_new_queries_allowed(tmp_path, bank_a):
    """fusion-tuning-v1.md §7: changing both id and query makes a new question -> accepted."""
    rec = _rec_a(bank_a)
    ledger = _consume_a(tmp_path, bank_a)
    bank_d = _variant_bank(tmp_path / "bank_d", bank_a, keep_ids=[], new_prefix="freshq", n_new=3)
    rec_d = _write_rec(tmp_path / "rec_d.json", _rec_for_bank(rec, bank_d))
    assert_ok(_accept(bank_d, rec_d, ledger, tmp_path / "a2", tmp_path))
    assert len(sb.read_jsonl(ledger)) == 2


@pytest.mark.parametrize(
    "kind,code",
    [("tamper", "fingerprint"), ("structure", "recommendation"), ("bank", "bank_mismatch")],
)
def test_cli_bad_recommendation_does_not_consume_ledger(tmp_path, bank_a, kind, code):
    """fusion-tuning-v1.md §7: bad recommendation is checked before ledger write."""
    rec = _rec_a(bank_a)
    bad = copy.deepcopy(rec)
    if kind == "tamper":
        bad["k"] = 9
    elif kind == "structure":
        bad["k"] = 0
        bad = refingerprint(bad)
    else:
        bad["questions_sha256"] = "0" * 64
        bad = refingerprint(bad)
    ledger = tmp_path / "ledger.jsonl"
    proc = _accept(
        bank_a["info"]["root"], _write_rec(tmp_path / "bad.json", bad),
        ledger, tmp_path / "bad", tmp_path,
    )
    assert_fail(proc, code)
    assert not ledger.exists() or sb.read_jsonl(ledger) == [], ledger.read_text()
    assert_ok(
        _accept(
            bank_a["info"]["root"], bank_a["out"] / "recommendation.json",
            ledger, tmp_path / "good", tmp_path,
        )
    )


DRIVER = """
import sys
import eval.tool.kernel as K
def boom(self, *a, **k):
    raise RuntimeError("synthetic scoring failure")
K.KernelIndex.retrieve = boom
from eval.tool import tune
sys.exit(tune.main(sys.argv[1:]))
"""


def test_cli_ledger_row_written_before_scoring(tmp_path, bank_a):
    """fusion-tuning-v1.md §7/§8: ledger row appended before scoring; crash still consumes."""
    _rec_a(bank_a)
    sb.require("eval.tool.kernel")
    ledger = tmp_path / "ledger.jsonl"
    rec_path = bank_a["out"] / "recommendation.json"
    args = [
        "accept", "--bank", str(bank_a["info"]["root"]), "--recommendation", str(rec_path),
        "--ledger", str(ledger), "--out", str(tmp_path / "acc"),
    ]
    proc = subprocess.run(
        [sys.executable, "-c", DRIVER, *args],
        cwd=str(sb.REPO),
        env=sb.clean_env(tmp_path, CLI_ENV),
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert_fail(proc, "RuntimeError")
    assert len(sb.read_jsonl(ledger)) == 1, ledger.read_text() if ledger.exists() else "no ledger"
    again = _accept(bank_a["info"]["root"], rec_path, ledger, tmp_path / "acc2", tmp_path)
    assert_fail(again, "held_out_used")


# --------------------------------------------------------------------------
# §8 CLI exit codes and reason codes
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "case",
    [
        "no_subcommand",
        "unknown_subcommand",
        "fit_missing_out",
        "fit_missing_base",
        "fit_bad_search",
        "fit_bad_backend",
        "fit_bad_k",
        "accept_missing_recommendation",
    ],
)
def test_cli_argument_errors(tmp_path, bank_a, case):
    """fusion-tuning-v1.md §8: argparse errors -> exit 2, stderr exactly 'arguments'."""
    b, a = str(bank_a["info"]["root"]), str(bank_a["arms"])
    out = str(tmp_path / "o")
    args = {
        "no_subcommand": [],
        "unknown_subcommand": ["tune"],
        "fit_missing_out": ["fit", "--bank", b, "--arms", a, "--base", "l4-all"],
        "fit_missing_base": ["fit", "--bank", b, "--arms", a, "--out", out],
        "fit_bad_search": [
            "fit", "--bank", b, "--arms", a, "--base", "l4-all", "--search", "random", "--out", out,
        ],
        "fit_bad_backend": [
            "fit", "--bank", b, "--arms", a, "--base", "l4-all", "--backend", "fleet", "--out", out,
        ],
        "fit_bad_k": [
            "fit", "--bank", b, "--arms", a, "--base", "l4-all", "--k", "ten", "--out", out,
        ],
        "accept_missing_recommendation": [
            "accept", "--bank", b, "--ledger", str(tmp_path / "l.jsonl"), "--out", out,
        ],
    }[case]
    assert_fail(cli(args, tmp_path), "arguments")
    assert not (tmp_path / "o").exists() or list((tmp_path / "o").iterdir()) == []


@pytest.mark.parametrize(
    "grid",
    [
        {"weights": [-1]},
        {"source_weights": [0]},
        {"memory_floor": [0]},
        {"bogus": [1]},
        {"weights": []},
        {"memory_floor": [None, 7]},
        [1],
    ],
    ids=["neg", "sw0", "floor0", "unknown", "empty", "floor_above_k5", "not_object"],
)
def test_cli_invalid_grid(tmp_path, bank_a, grid):
    """fusion-tuning-v1.md §2/§8: bad --grid -> exit 2, 'invalid_grid' (untrimmed at --k 5)."""
    g = tmp_path / "grid.json"
    g.write_text(json.dumps(grid), encoding="utf-8")
    proc = cli(
        [
            "fit", "--bank", bank_a["info"]["root"], "--arms", bank_a["arms"],
            "--base", "l0-memory", "--grid", g, "--k", "5", "--out", tmp_path / "o",
        ],
        tmp_path,
    )
    assert_fail(proc, "invalid_grid")
    assert not (tmp_path / "o" / "recommendation.json").exists()


def test_cli_invalid_grid_nan_token(tmp_path, bank_a):
    """fusion-tuning-v1.md §2/§8: non-finite weight in the grid file (NaN token) -> invalid_grid."""
    g = tmp_path / "grid.json"
    g.write_text('{"weights": [1, NaN]}', encoding="utf-8")
    proc = cli(
        [
            "fit", "--bank", bank_a["info"]["root"], "--arms", bank_a["arms"],
            "--base", "l0-memory", "--grid", g, "--out", tmp_path / "o",
        ],
        tmp_path,
    )
    assert_fail(proc, "invalid_grid")


def test_cli_grid_too_large(tmp_path, bank_a):
    """fusion-tuning-v1.md §4/§8: --search grid > 20000 -> exit 2, 'grid_too_large'."""
    g = tmp_path / "grid.json"
    g.write_text(
        json.dumps({"weights": list(range(20001)), "memory_floor": [None]}),
        encoding="utf-8",
    )
    proc = cli(
        [
            "fit", "--bank", bank_a["info"]["root"], "--arms", bank_a["arms"],
            "--base", "l0-memory", "--grid", g, "--search", "grid", "--out", tmp_path / "o",
        ],
        tmp_path,
    )
    assert_fail(proc, "grid_too_large")


def test_cli_other_failure_single_reason_line(tmp_path, bank_a):
    """fusion-tuning-v1.md §8: other failures (unknown --base, missing bank) -> exit 2, 1 token."""
    import re
    cases = (
        [
            "fit", "--bank", bank_a["info"]["root"], "--arms", bank_a["arms"],
            "--base", "no-such-arm", "--out", tmp_path / "o1",
        ],
        [
            "fit", "--bank", tmp_path / "missing", "--arms", bank_a["arms"],
            "--base", "l4-all", "--out", tmp_path / "o2",
        ],
    )
    for args in cases:
        proc = cli(args, tmp_path)
        assert proc.returncode == 2, (args, proc.returncode, proc.stderr[-300:])
        assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", proc.stderr.strip() or "-"), proc.stderr
        assert "Traceback" not in proc.stderr, proc.stderr

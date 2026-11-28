"""Black-box acceptance tests for fusion tuning (`fusion-tuning-v1.md`, eval tool 0.8.0).

Written strictly from the contracts (`fusion-tuning-v1.md`, `eval-tool-v1.md`,
`eval-bank-v1.md`, `stale-conflict-scoring-v1.md`, `eval-ablation-v1.md`).

* Pre-retrieval contract guards call ``eval.tool.tuning.fit_fusion`` and
  ``eval.tool.tuning.accept`` only, with a ``FailBackend`` whose ``retrieve``
  method immediately raises ``AssertionError("must not retrieve")``.
* All search, fusion, scoring, schema, ledger, and CLI checks drive the public
  CLIs (``python -m eval.tool.tune`` and ``python -m eval.tool run``) on
  fabricated ``eval-bank-v1`` banks built via ``_synthbank``.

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
import re
import subprocess
import sys
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

import _synthbank as sb
import pytest

CLI_ENV = {"PYTHONWARNINGS": "ignore::SyntaxWarning"}
SOURCES = ("memory", "notes", "conversations")
PAIR_GROUPS = ("overall", "memory", "notes", "conversations", "remember_correct")
SHA_A = "a" * 64


# --------------------------------------------------------------------------
# Contract-derived helpers and reference oracles (no internal product code)
# --------------------------------------------------------------------------

def fit_fusion_fn():
    return sb.require_attr("eval.tool.tuning", "fit_fusion")


def accept_fn():
    return sb.require_attr("eval.tool.tuning", "accept")


def canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def my_fingerprint(obj: dict[str, Any]) -> str:
    body = {k: v for k, v in obj.items() if k != "fingerprint"}
    return hashlib.sha256(canon(body).encode("utf-8")).hexdigest()


def refingerprint(rec: dict[str, Any]) -> dict[str, Any]:
    rec = copy.deepcopy(rec)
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


def arm(
    name: str = "base",
    *,
    memory: bool = True,
    bm25s: bool = True,
    qdrant: bool = False,
    multihop: bool = False,
    fusion: str = "fill",
    weights: dict[str, float] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    a: dict[str, Any] = {
        "name": name,
        "memory": memory,
        "bm25s": bm25s,
        "qdrant": qdrant,
        "multihop": multihop,
        "fusion": fusion,
        "weights": dict(weights or {}),
        "rerank": False,
    }
    a.update(extra)
    return a


class FailBackend:
    """Backend whose retrieve must never be reached during pre-retrieval guards."""

    def __init__(self) -> None:
        self.aliases: list[dict[str, str]] = []

    def retrieve(self, question: dict[str, Any], arm_: dict[str, Any]) -> Any:
        raise AssertionError("must not retrieve")


class Recorder:
    """An iterable of questions that records how many items were taken."""

    def __init__(self, items: list[dict[str, Any]]) -> None:
        self.items = list(items)
        self.taken = 0

    def __iter__(self):
        for q in self.items:
            self.taken += 1
            yield q


def expect_value_error(fn, code: str) -> None:
    with pytest.raises(ValueError) as info:
        fn()
    assert info.value.args and info.value.args[0] == code, (
        f"expected ValueError({code!r}), got {info.value!r}"
    )


def cli(args: list[Any], home: Path) -> subprocess.CompletedProcess:
    return sb.run_module("eval.tool.tune", [str(a) for a in args], home=home, extra_env=CLI_ENV)


def run_tool(args: list[Any], home: Path) -> subprocess.CompletedProcess:
    return sb.run_module("eval.tool", [str(a) for a in args], home=home, extra_env=CLI_ENV)


def assert_fail(proc: subprocess.CompletedProcess, code: str) -> None:
    assert proc.returncode == 2, (
        f"rc={proc.returncode} stdout={proc.stdout[-300:]!r} stderr={proc.stderr[-500:]!r}"
    )
    assert proc.stderr.strip() == code, f"stderr must be exactly {code!r}, got {proc.stderr!r}"


def assert_ok(proc: subprocess.CompletedProcess) -> None:
    assert proc.returncode == 0, f"rc={proc.returncode} stderr={proc.stderr[-800:]!r}"


def dev_ids(prefix: str, n: int) -> list[str]:
    return sb.pick_ids(prefix, n, "dev")


def ho_ids(prefix: str, n: int) -> list[str]:
    return sb.pick_ids(prefix, n, "held-out")


def rec_weights(rec: dict[str, Any]) -> dict[str, float]:
    return {k: float(v) for k, v in rec["recommended"]["arm"]["weights"].items()}


def rec_source_weights(rec: dict[str, Any]) -> dict[str, float]:
    return {k: float(v) for k, v in rec["recommended"]["source_weights"].items()}


def _iter_pair_groups(pairs: Any) -> list[tuple[str, dict[str, Any]]]:
    """Iterate pair groups whether encoded as list-of-dicts or dict-by-group."""
    if isinstance(pairs, dict):
        out: list[tuple[str, dict[str, Any]]] = []
        for k, v in pairs.items():
            assert isinstance(v, dict), (k, v)
            out.append((str(k), v))
        return out
    if isinstance(pairs, list):
        out = []
        for idx, item in enumerate(pairs):
            assert isinstance(item, dict), item
            name = item.get("source") or item.get("group") or item.get("metric") or f"group_{idx}"
            out.append((str(name), item))
        return out
    raise AssertionError(f"unexpected pairs container: {type(pairs).__name__}: {pairs!r}")


def _pairs_map(pairs: Any) -> dict[str, dict[str, Any]]:
    return dict(_iter_pair_groups(pairs))


def _check_holm(res: dict[str, Any]) -> None:
    groups = _iter_pair_groups(res["pairs"])
    assert 1 <= len(groups) <= 5, groups
    assert {name for name, _ in groups} <= set(PAIR_GROUPS), groups
    included = []
    for name, p in groups:
        if p["n"] == 0:
            assert p.get("p_holm") is None, (name, p)
        else:
            assert "p_exact" in p and p.get("p_holm") is not None, (name, p)
            assert p["p_exact"] == pytest.approx(mcnemar_ref(p["plus"], p["minus"])), (name, p)
            included.append((name, p))
    ps = [p["p_exact"] for _, p in included]
    for (name, p), want in zip(included, holm_ref(ps), strict=True):
        assert p["p_holm"] == pytest.approx(want), (name, p, ps)


def _fit_cli(
    tmp_path: Path,
    name: str,
    questions: list[dict[str, Any]],
    *,
    base_arm: dict[str, Any],
    grid: Any = None,
    k: int | None = None,
    search: str | None = None,
    backend: str | None = None,
    memories: dict[str, str] | None = None,
    notes: dict[str, tuple[str, str]] | None = None,
    conversations: dict[str, str] | None = None,
    aliases: list[dict[str, str]] = (),
    bank_version: str = "accept-synthetic-080",
    extra_vault: dict[str, str] | None = None,
    extra_convs: dict[str, list[dict[str, Any]]] | None = None,
) -> tuple[subprocess.CompletedProcess, dict[str, Any] | None, Path, Path]:
    work = tmp_path / name
    bank = sb.write_bank(
        work / "bank",
        questions,
        memories=memories,
        notes=notes,
        conversations=conversations,
        aliases=aliases,
        bank_version=bank_version,
    )
    for rel, content in (extra_vault or {}).items():
        (bank / "vault" / rel).write_text(content, encoding="utf-8")
    for sess, rows in (extra_convs or {}).items():
        (bank / "conversations" / f"{sess}.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
            encoding="utf-8",
        )
    arms_path = sb.write_arms(work / "arms.json", [base_arm])
    out = work / "out"
    args: list[Any] = [
        "fit", "--bank", bank, "--arms", arms_path, "--base", base_arm["name"], "--out", out,
    ]
    if grid is not None:
        grid_path = work / "grid.json"
        if isinstance(grid, str):
            grid_path.write_text(grid, encoding="utf-8")
        else:
            grid_path.write_text(json.dumps(grid), encoding="utf-8")
        args += ["--grid", grid_path]
    if k is not None:
        args += ["--k", str(k)]
    if search is not None:
        args += ["--search", search]
    if backend is not None:
        args += ["--backend", backend]
    proc = cli(args, work)
    rec = None
    rec_path = out / "recommendation.json"
    if proc.returncode == 0 and rec_path.exists():
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
    return proc, rec, bank, out


def _make_rec(
    *,
    k: int = 1,
    n: int = 2,
    questions_sha256: str = SHA_A,
    bank_version: str = "synthetic-accept",
    base_arm: dict[str, Any] | None = None,
    rec_arm: dict[str, Any] | None = None,
    source_weights: dict[str, Any] | None = None,
    changed: bool = True,
) -> dict[str, Any]:
    """Construct a contract-valid §6 recommendation dict without internal helpers."""
    b_arm = copy.deepcopy(base_arm) if base_arm is not None else arm(
        "base", memory=True, bm25s=True, qdrant=False, multihop=False, fusion="fill", weights={},
    )
    r_arm = copy.deepcopy(rec_arm) if rec_arm is not None else arm(
        "tuned",
        memory=bool(b_arm["memory"]),
        bm25s=bool(b_arm["bm25s"]),
        qdrant=bool(b_arm["qdrant"]),
        multihop=bool(b_arm["multihop"]),
        fusion="rrf",
        weights={"memory": 1.0, "bm25s": 2.0},
        memory_floor=None,
    )
    sw = (
        dict(source_weights)
        if source_weights is not None
        else {"memory": 1.0, "notes": 1.0, "conversations": 1.0}
    )
    scores = {
        "overall": {"n": n, "hit": 0},
        "by_source": {
            "memory": {"n": n, "hit": 0},
            "notes": {"n": 0, "hit": 0},
            "conversations": {"n": 0, "hit": 0},
        },
        "remember": {"n": 0, "hit": 0},
        "macro": 0.0,
        "mrr": 0.0,
    }
    rec_scores = copy.deepcopy(scores)
    rec_scores["overall"]["hit"] = n
    rec_scores["by_source"]["memory"]["hit"] = n
    rec_scores["macro"] = 1.0
    rec_scores["mrr"] = float(n)
    rec: dict[str, Any] = {
        "schema": "fusion-tuning-v1",
        "bank_version": bank_version,
        "questions_sha256": questions_sha256,
        "split": "dev",
        "n": n,
        "k": k,
        "base_arm": b_arm,
        "grid": {"weights": [1, 2], "source_weights": [1], "memory_floor": [None]},
        "search": {"method": "grid", "requested": "auto", "evaluated": 4, "passes": 1},
        "baseline": scores,
        "recommended_scores": rec_scores,
        "recommended": {"arm": r_arm, "source_weights": sw},
        "requires_source_weights": any(float(v) != 1.0 for v in sw.values()),
        "changed": changed,
        "dev_pairs": [
            {
                "source": s,
                "plus": 0,
                "minus": 0,
                "n": n if s in ("overall", "memory") else 0,
                "p_exact": 1.0,
            }
            for s in PAIR_GROUPS
        ],
        "dev_pairs_selection_biased": True,
        "memfw_version": "0.8.0",
        "git_branch": "main",
        "git_commit": "0" * 40,
    }
    return refingerprint(rec)


# --------------------------------------------------------------------------
# §5 & §7 pre-retrieval contract guards (fit_fusion & accept + FailBackend)
# --------------------------------------------------------------------------

@pytest.mark.parametrize("split", ["held-out", "all", "", "DEV", " dev", None, 0])
def test_fit_split_guard_before_iterating(split):
    """fusion-tuning-v1.md §5: fit_fusion rejects split != 'dev' before iterating."""
    ids = dev_ids("splitq", 2)
    rec = Recorder([sb.question(i, "ordinary", "alpha topic", gt_memory=["mem:a"]) for i in ids])
    expect_value_error(
        lambda: fit_fusion_fn()(
            rec,
            FailBackend(),
            arm(bm25s=False),
            split=split,
            k=2,
            grid={"weights": [1], "memory_floor": [None]},
        ),
        "split",
    )
    assert rec.taken == 0, rec.taken


@pytest.mark.parametrize("position", ["first", "last"])
def test_fit_held_out_id_rejected_without_retrieval(position):
    """fusion-tuning-v1.md §5: any held-out id -> ValueError('held_out_id'), 0 retrieves."""
    d = dev_ids("hoguard", 3)
    h = ho_ids("hoguard", 1)
    order = h + d if position == "first" else d + h
    qs = [sb.question(i, "ordinary", "alpha topic", gt_memory=["mem:a"]) for i in order]
    expect_value_error(
        lambda: fit_fusion_fn()(
            qs,
            FailBackend(),
            arm(bm25s=False),
            split="dev",
            k=2,
            grid={"weights": [1], "memory_floor": [None]},
        ),
        "held_out_id",
    )


@pytest.mark.parametrize(
    "grid",
    [
        {"weights": [-1]},
        {"source_weights": [0]},
        {"memory_floor": [0]},
        {"memory_floor": [None, 7]},
        {"unknown": [1]},
        {"weights": []},
        [1],
    ],
)
def test_fit_fusion_rejects_invalid_grid_without_retrieval(grid):
    """fusion-tuning-v1.md §2: fit_fusion rejects bad grids before retrieval."""
    ids = dev_ids("gridguard", 1)
    qs = [sb.question(ids[0], "ordinary", "alpha", gt_memory=["mem:a"])]
    expect_value_error(
        lambda: fit_fusion_fn()(
            qs,
            FailBackend(),
            arm(bm25s=False),
            split="dev",
            k=2,
            grid=grid,
        ),
        "invalid_grid",
    )


@pytest.mark.parametrize("split", ["dev", "all", "", None, "held_out"])
def test_accept_split_guard_before_iterating(split):
    """fusion-tuning-v1.md §7: accept rejects split != 'held-out' before iterating."""
    rec = _make_rec()
    ids = ho_ids("hosplit", 2)
    r = Recorder([sb.question(i, "ordinary", "alpha", gt_memory=["mem:a"]) for i in ids])
    expect_value_error(
        lambda: accept_fn()(r, FailBackend(), rec, split=split),
        "split",
    )
    assert r.taken == 0, r.taken


@pytest.mark.parametrize("position", ["first", "last"])
def test_accept_dev_id_rejected_without_retrieval(position):
    """fusion-tuning-v1.md §7: any dev id -> ValueError('dev_id'), 0 retrieves."""
    rec = _make_rec()
    h = ho_ids("hodev", 2)
    d = dev_ids("hodev", 1)
    order = d + h if position == "first" else h + d
    qs = [sb.question(i, "ordinary", "alpha", gt_memory=["mem:a"]) for i in order]
    expect_value_error(
        lambda: accept_fn()(qs, FailBackend(), rec, split="held-out"),
        "dev_id",
    )


def test_accept_fingerprint_mismatch_before_reading():
    """fusion-tuning-v1.md §7: tampered recommendation -> ValueError('fingerprint')."""
    rec = _make_rec()
    rec["recommended"]["arm"]["weights"]["bm25s"] = 4.0
    ids = ho_ids("hofp", 2)
    r = Recorder([sb.question(i, "ordinary", "alpha", gt_memory=["mem:a"]) for i in ids])
    expect_value_error(
        lambda: accept_fn()(r, FailBackend(), rec, split="held-out"),
        "fingerprint",
    )
    assert r.taken == 0, r.taken


def test_accept_bank_mismatch_before_reading():
    """fusion-tuning-v1.md §7: mismatched questions_sha256 -> bank_mismatch; None skips check."""
    rec = _make_rec()
    ids = ho_ids("hobank", 2)
    qs = [sb.question(i, "ordinary", "alpha", gt_memory=["mem:a"]) for i in ids]
    r = Recorder(qs)
    expect_value_error(
        lambda: accept_fn()(r, FailBackend(), rec, split="held-out", questions_sha256="b" * 64),
        "bank_mismatch",
    )
    assert r.taken == 0, r.taken
    # With questions_sha256=None, all pre-retrieval guards pass and reach backend.retrieve.
    with pytest.raises(AssertionError, match="must not retrieve"):
        accept_fn()(qs, FailBackend(), rec, split="held-out", questions_sha256=None)


def _set(path: tuple[str, ...], value: Any):
    def mut(rec: dict[str, Any]) -> None:
        node: Any = rec
        for p in path[:-1]:
            node = node[p]
        node[path[-1]] = value
    return mut


def _del(path: tuple[str, ...]):
    def mut(rec: dict[str, Any]) -> None:
        node: Any = rec
        for p in path[:-1]:
            node = node[p]
        del node[path[-1]]
    return mut


def _fill_like_base(extra: dict[str, Any] | None = None, sw: dict[str, Any] | None = None):
    def mut(rec: dict[str, Any]) -> None:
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
    "floor_negative": _set(RA + ("memory_floor",), -1),
    "floor_above_k": _set(RA + ("memory_floor",), 2),
    "floor_fraction": _set(RA + ("memory_floor",), 1.5),
    "floor_bool": _set(RA + ("memory_floor",), True),
    "floor_string": _set(RA + ("memory_floor",), "1"),
    "weight_nan": _set(RA + ("weights", "bm25s"), float("nan")),
    "weight_inf": _set(RA + ("weights", "bm25s"), float("inf")),
    "weight_neg_inf": _set(RA + ("weights", "bm25s"), float("-inf")),
    "weight_bool": _set(RA + ("weights", "bm25s"), True),
    "weight_string": _set(RA + ("weights", "bm25s"), "1"),
    "sw_missing_key": _del(("recommended", "source_weights", "notes")),
    "sw_extra_key": _set(("recommended", "source_weights", "other"), 1.0),
    "sw_zero": _set(("recommended", "source_weights", "notes"), 0.0),
    "sw_negative": _set(("recommended", "source_weights", "memory"), -1.0),
    "sw_nan": _set(("recommended", "source_weights", "conversations"), float("nan")),
    "sw_inf": _set(("recommended", "source_weights", "conversations"), float("inf")),
    "sw_bool": _set(("recommended", "source_weights", "notes"), True),
    "sw_string": _set(("recommended", "source_weights", "notes"), "1"),
    "sw_null": _set(("recommended", "source_weights", "notes"), None),
    "sw_missing": _del(("recommended", "source_weights")),
    "fill_other_weights": _fill_like_base({"weights": {"memory": 2.0}}),
    "fill_other_floor": _fill_like_base({"memory_floor": 1}),
    "fill_other_switch": _fill_like_base({"multihop": True}),
    "fill_source_weights_not_one": _fill_like_base(sw={"notes": 2.0}),
}


def _make_rrf_base_rec_turned_fill() -> dict[str, Any]:
    r_arm = arm("base", fusion="rrf", weights={"memory": 1.0, "bm25s": 1.0})
    rec = _make_rec(base_arm=r_arm)
    rec["recommended"]["arm"] = arm("tuned", fusion="fill", weights={})
    return rec


BAD_RECS["fill_base_was_rrf"] = lambda rec: rec.update(_make_rrf_base_rec_turned_fill())


@pytest.mark.parametrize("name", sorted(BAD_RECS))
def test_accept_structural_checks_before_reading(name):
    """fusion-tuning-v1.md §7: bad recommendation structure -> ValueError('recommendation')."""
    rec = _make_rec()
    BAD_RECS[name](rec)
    rec = refingerprint(rec)
    ids = ho_ids("hostruct", 2)
    r = Recorder([sb.question(i, "ordinary", "alpha", gt_memory=["mem:a"]) for i in ids])
    expect_value_error(
        lambda: accept_fn()(r, FailBackend(), rec, split="held-out"),
        "recommendation",
    )
    assert r.taken == 0, r.taken


def test_accept_fill_identical_to_base_is_valid():
    """fusion-tuning-v1.md §7 (control): fill arm == base (except name) with sw=1 passes guards."""
    rec = _make_rec()
    _fill_like_base()(rec)
    for s in SOURCES:
        rec["recommended"]["source_weights"][s] = 1.0
    rec = refingerprint(rec)
    ids = ho_ids("hofillok", 2)
    qs = [sb.question(i, "ordinary", "alpha", gt_memory=["mem:a"]) for i in ids]
    with pytest.raises(AssertionError, match="must not retrieve"):
        accept_fn()(qs, FailBackend(), rec, split="held-out")


# --------------------------------------------------------------------------
# §2 grid rules, RRF, source_weights, weight=0, memory_floor (via CLI)
# --------------------------------------------------------------------------

def test_cli_default_grid_k10(tmp_path):
    """fusion-tuning-v1.md §2: default grid at k=10 keeps all floors [null,1,2,3,5,7]."""
    q = sb.question(dev_ids("defg", 1)[0], "ordinary", "amber kettle", gt_memory=["mem:amber"])
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "defg10",
        [q],
        base_arm=arm("m", bm25s=False),
        memories={"mem:amber": "The amber kettle brews tea."},
    )
    assert_ok(proc)
    assert rec["k"] == 10
    assert rec["grid"]["memory_floor"] == [None, 1, 2, 3, 5, 7], rec["grid"]
    assert [float(x) for x in rec["grid"]["weights"]] == [0.0, 0.5, 1.0, 2.0, 4.0], rec["grid"]
    assert [float(x) for x in rec["grid"]["source_weights"]] == [1.0], rec["grid"]


@pytest.mark.parametrize(
    "k,floors",
    [
        (7, [None, 1, 2, 3, 5, 7]),
        (5, [None, 1, 2, 3, 5]),
        (3, [None, 1, 2, 3]),
        (1, [None, 1]),
    ],
)
def test_cli_default_grid_trims_floors_above_k(tmp_path, k, floors):
    """fusion-tuning-v1.md §2: default floors > k removed (--k 5 -> [null,1,2,3,5])."""
    q = sb.question(dev_ids("trimk", 1)[0], "ordinary", "amber kettle", gt_memory=["mem:amber"])
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        f"trim-{k}",
        [q],
        base_arm=arm("m", bm25s=False),
        k=k,
        memories={"mem:amber": "The amber kettle brews tea."},
    )
    assert_ok(proc)
    assert rec["k"] == k and rec["grid"]["memory_floor"] == floors, rec["grid"]


def test_cli_explicit_grid_not_trimmed_and_missing_keys_defaulted(tmp_path):
    """fusion-tuning-v1.md §2: explicit grid untrimmed; omitted keys take defaults."""
    q = sb.question(dev_ids("expgrid", 1)[0], "ordinary", "amber kettle", gt_memory=["mem:amber"])
    mem = {"mem:amber": "The amber kettle brews tea."}

    proc1, rec1, _, _ = _fit_cli(
        tmp_path, "part1", [q], base_arm=arm("m", bm25s=False),
        k=5, grid={"memory_floor": [None, 1, 5]}, memories=mem,
    )
    assert_ok(proc1)
    assert rec1["grid"]["memory_floor"] == [None, 1, 5], rec1["grid"]
    assert [float(x) for x in rec1["grid"]["weights"]] == [0.0, 0.5, 1.0, 2.0, 4.0]
    assert [float(x) for x in rec1["grid"]["source_weights"]] == [1.0]

    proc2, rec2, _, _ = _fit_cli(
        tmp_path, "part2", [q], base_arm=arm("m", bm25s=False),
        k=10, grid={"weights": [3]}, memories=mem,
    )
    assert_ok(proc2)
    assert [float(x) for x in rec2["grid"]["weights"]] == [3.0]
    assert [float(x) for x in rec2["grid"]["source_weights"]] == [1.0]
    assert rec2["grid"]["memory_floor"] == [None, 1, 2, 3, 5, 7]

    proc3, rec3, _, _ = _fit_cli(
        tmp_path, "part3", [q], base_arm=arm("m", bm25s=False),
        k=10, grid={"source_weights": [0.5, 2]}, memories=mem,
    )
    assert_ok(proc3)
    assert [float(x) for x in rec3["grid"]["source_weights"]] == [0.5, 2.0]
    assert [float(x) for x in rec3["grid"]["weights"]] == [0.0, 0.5, 1.0, 2.0, 4.0]

    proc4, rec4, _, _ = _fit_cli(
        tmp_path, "empty", [q], base_arm=arm("m", bm25s=False),
        k=10, grid={}, memories=mem,
    )
    assert_ok(proc4)
    assert rec4["grid"]["memory_floor"] == [None, 1, 2, 3, 5, 7]
    assert [float(x) for x in rec4["grid"]["weights"]] == [0.0, 0.5, 1.0, 2.0, 4.0]
    assert [float(x) for x in rec4["grid"]["source_weights"]] == [1.0]


BAD_GRIDS_CLI: dict[str, tuple[int, Any]] = {
    "weight_negative": (10, {"weights": [1, -1]}),
    "weight_negative_small": (10, {"weights": [-0.5]}),
    "weight_nan_token": (10, '{"weights": [1, NaN]}'),
    "weight_inf_token": (10, '{"weights": [Infinity]}'),
    "weight_neg_inf_token": (10, '{"weights": [-Infinity]}'),
    "weight_bool_true": (10, {"weights": [True]}),
    "weight_bool_false": (10, {"weights": [False]}),
    "weight_string": (10, {"weights": ["1"]}),
    "weight_null": (10, {"weights": [None]}),
    "weight_empty": (10, {"weights": []}),
    "weight_not_list_num": (10, {"weights": 1}),
    "weight_not_list_dict": (10, {"weights": {"memory": [1]}}),
    "sw_zero": (10, {"source_weights": [0]}),
    "sw_negative": (10, {"source_weights": [-1]}),
    "sw_nan_token": (10, '{"source_weights": [NaN]}'),
    "sw_inf_token": (10, '{"source_weights": [Infinity]}'),
    "sw_bool": (10, {"source_weights": [True]}),
    "sw_string": (10, {"source_weights": ["2"]}),
    "sw_empty": (10, {"source_weights": []}),
    "sw_not_list": (10, {"source_weights": 1}),
    "floor_zero": (10, {"memory_floor": [0]}),
    "floor_k_plus_1": (10, {"memory_floor": [None, 11]}),
    "floor_above_k5": (5, {"memory_floor": [None, 7]}),
    "floor_fraction": (10, {"memory_floor": [1.5]}),
    "floor_bool": (10, {"memory_floor": [True]}),
    "floor_negative": (10, {"memory_floor": [-1]}),
    "floor_string": (10, {"memory_floor": ["1"]}),
    "floor_nan_token": (10, '{"memory_floor": [NaN]}'),
    "floor_empty": (10, {"memory_floor": []}),
    "floor_not_list": (10, {"memory_floor": 3}),
    "unknown_key": (10, {"weights": [1], "fusion": ["rrf"]}),
    "unknown_key_only": (10, {"bogus": [1]}),
    "not_object_list": (10, [1]),
    "not_object_str": (10, '"weights"'),
    "not_object_num": (10, 3),
}


@pytest.mark.parametrize("name", sorted(BAD_GRIDS_CLI))
def test_cli_invalid_grid(tmp_path, name):
    """fusion-tuning-v1.md §2/§8: bad --grid -> exit 2, 'invalid_grid', nothing written."""
    k_val, grid_spec = BAD_GRIDS_CLI[name]
    q = sb.question(dev_ids("badg", 1)[0], "ordinary", "amber kettle", gt_memory=["mem:amber"])
    proc, _, _, out = _fit_cli(
        tmp_path,
        name,
        [q],
        base_arm=arm("m", bm25s=False),
        k=k_val,
        grid=grid_spec,
        memories={"mem:amber": "The amber kettle brews tea."},
    )
    assert_fail(proc, "invalid_grid")
    assert not (out / "recommendation.json").exists()


def _pad_memories(count: int = 8, prefix: str = "pad") -> dict[str, str]:
    return {
        f"mem:{prefix}-{i}": f"unrelated {prefix} token {i} meadow"
        for i in range(count)
    }


def test_cli_rrf_channel_weights_and_tie_break(tmp_path):
    """fusion-tuning-v1.md §2: RRF channel weights and channel-order tie-break via CLI."""
    ids = dev_ids("rrfw", 2)
    qs = [
        sb.question(
            ids[0],
            "ordinary",
            "cobalt lantern",
            gt_conversations=["conv:paper-lantern:c0@0"],
        ),
        sb.question(
            ids[1],
            "ordinary",
            "amber compass",
            gt_memory=["mem:m1-gold"],
        ),
    ]
    filler = " ".join(f"padtok{i}" for i in range(50))
    memories = {
        **_pad_memories(120, "rw"),
        "mem:c0-decoy": f"cobalt lantern {filler}",
        "mem:m1-gold": "amber compass",
    }
    convs = {
        # q0: high TF on "cobalt" puts conv:c0@0 #1 in bm25s; note:c0-pad-* take ranks 2..31,
        # pushing mem:c0-decoy to >=32 so w_bm25s=4 beats (memory, bm25s) on q0.
        "conv:paper-lantern:c0@0": " ".join(["cobalt"] * 8),
        # q1: conv:m1-d has high TF on "amber" (#1 bm25s); mem:m1-gold is #2 bm25s + #1 mem.
        "conv:paper-lantern:m1-d@0": "amber amber amber",
    }
    extra_convs = {
        "rrfw-pads": [
            *[
                {
                    "id": f"note:c0-pad-{i}",
                    "role": "user",
                    "text": "cobalt cobalt cobalt",
                    "content": "cobalt cobalt cobalt",
                }
                for i in range(30)
            ],
            *[
                {
                    "id": f"note:lan-pad-{i}",
                    "role": "user",
                    "text": "lantern",
                    "content": "lantern",
                }
                for i in range(45)
            ],
            *[
                {
                    "id": f"note:cmp-pad-{i}",
                    "role": "user",
                    "text": "compass",
                    "content": "compass",
                }
                for i in range(10)
            ],
        ]
    }
    # Under fill: q0 misses (mem:c0-decoy), q1 hits (mem:m1-gold) -> 1/2.
    # Under (1, 1): on q0 mem:c0-decoy ties/beats conv:c0 (memory before bm25s) -> 1/2.
    # Under (1, 4): q0 conv:c0 wins (4/61 > 1/61+4/92), q1 mem:m1-gold wins (1/61+4/62 > 4/61).
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "rrfw",
        qs,
        base_arm=arm("b", fusion="fill"),
        k=1,
        grid={"weights": [1, 4], "memory_floor": [None]},
        memories=memories,
        conversations=convs,
        extra_convs=extra_convs,
    )
    assert_ok(proc)
    assert rec["baseline"]["overall"]["hit"] == 1, rec["baseline"]
    assert rec["recommended_scores"]["overall"]["hit"] == 2, rec["recommended_scores"]
    assert rec_weights(rec) == {"memory": 1.0, "bm25s": 4.0}, rec["recommended"]


def test_cli_source_weights_prefix_mem_conv_and_other_unboosted(tmp_path):
    """fusion-tuning-v1.md §2/§6: source_weights scales by prefix, sets flag."""
    ids = dev_ids("swpfx", 2)
    qs = [
        sb.question(
            ids[0],
            "ordinary",
            "cobalt harbor prism",
            gt_conversations=["conv:paper-lantern:s1@0"],
        ),
        sb.question(ids[1], "ordinary", "saffron lantern bell", gt_memory=["mem:saffron-gold"]),
    ]
    filler = " ".join(f"fillw{i}" for i in range(30))
    memories = {
        **_pad_memories(10, "swp"),
        "mem:saffron-gold": f"saffron lantern bell {filler}",
    }
    extra_convs = {
        "mix": [
            {
                "id": "note:cobalt-decoy",
                "role": "user",
                "text": "cobalt harbor prism cobalt harbor prism cobalt harbor prism",
                "content": "cobalt harbor prism cobalt harbor prism cobalt harbor prism",
            },
            {
                "id": "conv:paper-lantern:s1@0",
                "role": "user",
                "text": f"cobalt harbor prism {filler}",
                "content": f"cobalt harbor prism {filler}",
            },
            {
                "id": "note:saffron-decoy",
                "role": "user",
                "text": "saffron lantern bell saffron lantern bell saffron lantern bell",
                "content": "saffron lantern bell saffron lantern bell saffron lantern bell",
            },
        ],
    }
    # note:* is 'other' (always weight 1); boosting memory=2 and conversations=2 beats both decoys!
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "sw",
        qs,
        base_arm=arm("b", fusion="rrf", weights={"memory": 1, "bm25s": 1}),
        k=1,
        grid={"weights": [1], "source_weights": [1, 2], "memory_floor": [None]},
        memories=memories,
        extra_convs=extra_convs,
    )
    assert_ok(proc)
    assert rec["baseline"]["overall"]["hit"] == 0, rec["baseline"]
    assert rec["recommended_scores"]["overall"]["hit"] == 2, rec["recommended_scores"]
    assert rec_source_weights(rec) == {
        "memory": 2.0,
        "notes": 1.0,
        "conversations": 2.0,
    }, rec["recommended"]
    assert rec["requires_source_weights"] is True and rec["changed"] is True, rec


def test_cli_source_weights_other_prefix_unboosted(tmp_path):
    """fusion-tuning-v1.md §2: non-mem/kh/conv prefix (e.g. note:) stays unboosted (weight 1)."""
    ids = dev_ids("swother", 1)
    qs = [
        sb.question(ids[0], "ordinary", "velvet sundial crane", gt_memory=["mem:velvet-gold"]),
    ]
    filler = " ".join(f"fillw{i}" for i in range(30))
    memories = {
        **_pad_memories(8, "swo"),
        "mem:velvet-gold": f"velvet sundial crane {filler}",
    }
    extra_convs = {
        "other": [
            {
                "id": "note:velvet-decoy",
                "role": "user",
                "text": "velvet sundial crane velvet sundial crane velvet sundial crane",
                "content": "velvet sundial crane velvet sundial crane velvet sundial crane",
            }
        ],
    }
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "swother",
        qs,
        base_arm=arm("b", fusion="rrf", weights={"memory": 1, "bm25s": 1}),
        k=1,
        grid={"weights": [1], "source_weights": [1, 2], "memory_floor": [None]},
        memories=memories,
        extra_convs=extra_convs,
    )
    assert_ok(proc)
    assert rec["baseline"]["overall"]["hit"] == 0, rec["baseline"]
    assert rec["recommended_scores"]["overall"]["hit"] == 1, rec["recommended_scores"]
    assert rec_source_weights(rec) == {
        "memory": 2.0,
        "notes": 1.0,
        "conversations": 1.0,
    }, rec["recommended"]


def test_cli_weight_zero_keeps_zero_score_in_open_tail_slots(tmp_path):
    """fusion-tuning-v1.md §2: weight=0 ranks after scored items and still fills open tail slots."""
    ids = dev_ids("wzero", 2)
    qs = [
        sb.question(
            ids[0],
            "ordinary",
            "plum compass",
            gt_conversations=["conv:paper-lantern:plum-gold@0"],
        ),
        sb.question(ids[1], "ordinary", "quartz ferry", gt_memory=["mem:quartz-gold"]),
    ]
    filler = " ".join(f"pad{i}" for i in range(40))
    memories = {
        "mem:plum-d1": "plum compass plum compass plum compass",
        "mem:plum-d2": "plum compass plum compass",
        "mem:plum-d3": "plum compass",
        "mem:quartz-gold": f"quartz ferry {filler}",
    }
    convs = {
        "conv:paper-lantern:plum-decoy@0": "plum compass plum compass plum compass plum compass",
        "conv:paper-lantern:plum-gold@0": "plum compass plum compass plum compass",
        "conv:paper-lantern:quartz-decoy@0": "quartz ferry quartz ferry quartz ferry",
    }
    # At k=3: base fill takes 3 memory decoys on q0 (miss) and quartz-gold on q1 (hit).
    # At (memory=0, bm25s=1): bm25s puts [plum-decoy, plum-gold, ...] on q0 (hit!)
    # and quartz-decoy at rank 1 on q1, leaving mem:quartz-gold (score 0) in open tail
    # slot 2 (hit!).
    proc, rec, bank, _ = _fit_cli(
        tmp_path,
        "wzero3",
        qs,
        base_arm=arm("b", fusion="fill"),
        k=3,
        grid={"weights": [0, 1], "memory_floor": [None]},
        memories=memories,
        conversations=convs,
    )
    assert_ok(proc)
    assert rec_weights(rec) == {"memory": 0.0, "bm25s": 1.0}, rec["recommended"]
    assert rec["recommended_scores"]["overall"]["hit"] == 2, rec["recommended_scores"]
    assert rec["recommended_scores"]["by_source"]["memory"]["hit"] == 1, rec["recommended_scores"]
    assert (
        rec["recommended_scores"]["by_source"]["conversations"]["hit"] == 1
    ), rec["recommended_scores"]

    # Control at k=1 with weight=0: conv:quartz-decoy fills slot 1, pushing zero-score
    # mem:quartz-gold out.
    arms_zero = sb.write_arms(
        tmp_path / "arms_zero.json",
        [arm("z", fusion="rrf", weights={"memory": 0, "bm25s": 1})],
    )
    grid_zero = tmp_path / "grid_zero.json"
    grid_zero.write_text(json.dumps({"weights": [0, 1], "memory_floor": [None]}), encoding="utf-8")
    proc_k1 = cli(
        ["fit", "--bank", bank, "--arms", arms_zero, "--base", "z", "--grid", grid_zero,
         "--k", "1", "--out", tmp_path / "out_k1"],
        tmp_path,
    )
    assert_ok(proc_k1)
    rec_k1 = json.loads((tmp_path / "out_k1" / "recommendation.json").read_text(encoding="utf-8"))
    assert rec_k1["baseline"]["by_source"]["memory"]["hit"] == 0, rec_k1["baseline"]


def test_cli_memory_floor_preserves_head_positions(tmp_path):
    """fusion-tuning-v1.md §2 + eval-ablation-v1.md §2:
    memory_floor reserves head slots for memory."""
    ids = dev_ids("mfloor", 2)
    qs = [
        sb.question(ids[0], "ordinary", "amber kiln", gt_memory=["mem:kiln-gold"]),
        sb.question(
            ids[1],
            "ordinary",
            "tidal barge",
            gt_conversations=["conv:paper-lantern:barge-gold@0"],
        ),
    ]
    filler = " ".join(f"pad{i}" for i in range(30))
    memories = {
        **{f"mem:mf-{i}": f"kiln barge unrelated token {i}" for i in range(10)},
        "mem:kiln-d1": "amber kiln amber kiln amber kiln",
        "mem:kiln-d2": "amber kiln amber kiln",
        "mem:kiln-gold": f"amber kiln {filler}",
        "mem:barge-d1": "tidal barge tidal barge tidal barge",
        "mem:barge-d2": "tidal barge tidal barge",
        "mem:barge-d3": "tidal barge",
        "mem:barge-d4": "tidal barge tidal",
    }
    convs = {
        # Match "amber" only (high IDF) so RecallKernel skips them and bm25s ranks them 1..3.
        "conv:paper-lantern:kiln-c1@0": "amber amber amber amber",
        "conv:paper-lantern:kiln-c2@0": "amber amber amber",
        "conv:paper-lantern:kiln-c3@0": "amber amber",
        # Matches "tidal" only (high IDF) so RecallKernel skips it and bm25s ranks it 1.
        "conv:paper-lantern:barge-gold@0": "tidal tidal tidal tidal",
    }
    # At k=4 with grid weights=[1], source_weights=[1, 4], memory_floor=[None, 3]:
    # - floor=None, conv=1: mem:barge-d1..d4 beat conv:barge-gold -> q1 misses!
    # - floor=None, conv=4, mem=1: conv:k1..k3 push mem:kiln-gold out -> q0 misses!
    # - floor=3, conv=4, mem=1: q0 reserves 1..3 for [kiln-d1, kiln-d2, kiln-gold] -> hit!
    #                            q1 reserves 1..3 for [barge-d1..d3], slot 4 gets barge-gold -> hit!
    proc, rec, bank, _ = _fit_cli(
        tmp_path,
        "mfloor",
        qs,
        base_arm=arm("b", fusion="rrf", weights={"memory": 1, "bm25s": 1}),
        k=4,
        grid={"weights": [1], "source_weights": [1, 4], "memory_floor": [None, 3]},
        memories=memories,
        conversations=convs,
    )
    assert_ok(proc)
    assert rec["recommended"]["arm"].get("memory_floor") == 3, rec["recommended"]
    assert rec["recommended_scores"]["overall"]["hit"] == 2, rec["recommended_scores"]

    # Also verify python -m eval.tool run accepts the floor-3 tuned arm.
    run_arms = sb.write_arms(
        tmp_path / "run_arms.json",
        [rec["base_arm"], rec["recommended"]["arm"]],
    )
    run_out = tmp_path / "run_out"
    rproc = run_tool(
        ["run", "--bank", bank, "--arms", run_arms, "--split", "dev", "--out", run_out],
        tmp_path,
    )
    assert_ok(rproc)


# --------------------------------------------------------------------------
# §3 feasibility, objective precedence, value-order independence (via CLI)
# --------------------------------------------------------------------------

def test_cli_feasibility_no_source_may_lose_hits(tmp_path):
    """fusion-tuning-v1.md §3: higher macro with fewer hits for a source is infeasible."""
    ids = dev_ids("feas", 3)
    qs = [
        sb.question(ids[0], "ordinary", "amber alpha", gt_memory=["mem:alpha"]),
        sb.question(
            ids[1],
            "ordinary",
            "cobalt bravo",
            gt_conversations=["conv:paper-lantern:b1@0"],
        ),
        sb.question(
            ids[2],
            "ordinary",
            "saffron charlie",
            gt_conversations=["conv:paper-lantern:c1@0"],
        ),
    ]
    filler = " ".join(f"pad{i}" for i in range(30))
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "feas",
        qs,
        base_arm=arm("b", fusion="fill"),
        k=1,
        grid={"weights": [1], "source_weights": [1, 2], "memory_floor": [None]},
        memories={
            **_pad_memories(10, "fe"),
            "mem:alpha": "amber alpha",
            "mem:bravo-d": "cobalt bravo cobalt bravo cobalt bravo",
            "mem:charlie-d": "saffron charlie saffron charlie saffron charlie",
        },
        conversations={
            "conv:paper-lantern:alpha-d@0": "amber alpha amber alpha",
            "conv:paper-lantern:b1@0": f"cobalt bravo {filler}",
            "conv:paper-lantern:c1@0": f"saffron charlie {filler}",
        },
    )
    assert_ok(proc)
    # Under fill: q0 hits mem:alpha (1/1 mem), q1 & q2 get mem decoys (0/2 conv) -> macro=0.5.
    # Boosting conversations=2 wins q1 & q2 (2/2 conv) but loses q0 (0/1 mem): infeasible!
    assert rec["changed"] is False, rec["recommended"]
    assert rec["recommended_scores"]["by_source"]["memory"]["hit"] == 1, rec["recommended_scores"]


def test_cli_feasibility_overall_may_not_drop(tmp_path):
    """fusion-tuning-v1.md §3: H_o(c) >= H_o(b) required even when all H_s hold."""
    ids = dev_ids("feaso", 3)
    qs = [
        sb.question(ids[0], "ordinary", "granite owl", gt_memory=["mem:g0"]),
        sb.question(
            ids[1],
            "ordinary",
            "maple compass",
            gt_conversations=["conv:paper-lantern:g1@0"],
        ),
        sb.question(
            ids[2],
            "ordinary",
            "indigo ferry",
            gt_memory=["mem:g2"],
            gt_conversations=["conv:paper-lantern:g2@0"],
        ),
    ]
    memories = {
        **{
            f"mem:fo-{i}": f"owl compass ferry unrelated token {i}"
            for i in range(10)
        },
        "mem:g0": "granite owl",
        "mem:d1": "maple compass maple compass",
        "mem:d2a": "indigo ferry indigo ferry",
        "mem:d2b": "indigo ferry",
        # Matches "indigo" only -> RecallKernel skips it; bm25s ranks mem:g2 & conv:g2 top 2.
        "mem:g2": "indigo indigo indigo indigo",
    }
    extra_convs = {
        "mix": [
            {
                "id": "conv:paper-lantern:d0a@0",
                "role": "user",
                "text": "granite granite granite",
                "content": "granite granite granite",
            },
            {
                "id": "conv:paper-lantern:d0b@0",
                "role": "user",
                "text": "granite granite",
                "content": "granite granite",
            },
            {
                "id": "note:d1a",
                "role": "user",
                "text": "maple maple maple",
                "content": "maple maple maple",
            },
            {
                "id": "note:d1b",
                "role": "user",
                "text": "maple maple",
                "content": "maple maple",
            },
            {
                "id": "conv:paper-lantern:g1@0",
                "role": "user",
                "text": "maple compass",
                "content": "maple compass",
            },
            {
                "id": "conv:paper-lantern:g2@0",
                "role": "user",
                "text": "indigo indigo indigo",
                "content": "indigo indigo indigo",
            },
        ],
    }
    # At k=2:
    # - base fill: q0 hits mem:g0, q1 hits conv:g1, q2 misses -> H_mem=1/2, H_conv=1/2, H_o=2.
    # - (0, 1): q0 misses, q1 misses, q2 hits BOTH mem:g2 + conv:g2 -> H_mem=1/2, H_conv=1/2, H_o=1!
    # Rejected because H_o dropped (1 < 2); changed must stay False.
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "feaso",
        qs,
        base_arm=arm("b", fusion="fill"),
        k=2,
        grid={"weights": [0, 1], "memory_floor": [None]},
        memories=memories,
        extra_convs=extra_convs,
    )
    assert_ok(proc)
    assert rec["baseline"]["overall"]["hit"] == 2, rec["baseline"]
    assert rec["changed"] is False, (rec["recommended"], rec["recommended_scores"])
    assert rec["recommended_scores"]["overall"]["hit"] >= rec["baseline"]["overall"]["hit"], rec


def test_cli_feasibility_remember_may_not_drop(tmp_path):
    """fusion-tuning-v1.md §3: R(c) >= R(b) required on stale/conflict/superseded questions."""
    ids = dev_ids("feasr", 2)
    qs = [
        sb.question(
            ids[0],
            "stale",
            "lantern pier fog",
            gt_memory=["mem:new-lantern"],
            gt_old=["mem:old-lantern"],
        ),
        sb.question(
            ids[1],
            "ordinary",
            "copper kettle tea",
            gt_conversations=["conv:paper-lantern:c1@0"],
        ),
    ]
    filler = " ".join(f"pad{i}" for i in range(30))
    memories = {
        **{f"mem:fr-{i}": f"pier fog unrelated token {i}" for i in range(10)},
        "mem:new-lantern": "lantern pier fog lantern pier fog lantern pier fog",
        "mem:decoy-kettle1": "copper kettle tea copper kettle tea",
        "mem:decoy-kettle2": "copper kettle tea",
    }
    extra_vault = {
        "old-lantern.md": (
            "---\nid: mem:old-lantern\ntitle: old lantern\nstatus: stale\n---\n\n"
            "lantern pier fog\n"
        ),
    }
    convs = {
        # Matches "lantern" only -> RecallKernel skips it, bm25s ranks d1..d2 ahead of old-lantern.
        "conv:paper-lantern:d1@0": "lantern lantern lantern lantern",
        "conv:paper-lantern:d2@0": "lantern lantern lantern",
        "conv:paper-lantern:c1@0": f"copper kettle tea {filler}",
    }
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "feasr",
        qs,
        base_arm=arm("b", fusion="fill"),
        k=2,
        grid={"weights": [1], "source_weights": [1, 4], "memory_floor": [None]},
        memories=memories,
        conversations=convs,
        extra_vault=extra_vault,
    )
    assert_ok(proc)
    assert rec["baseline"]["remember"] == {"n": 1, "hit": 1}, rec["baseline"]
    assert rec["changed"] is False, (rec["recommended"], rec["recommended_scores"])
    assert rec["recommended_scores"]["remember"]["hit"] == 1, rec["recommended_scores"]


def test_cli_key2_macro_is_equal_weight_across_sources(tmp_path):
    """fusion-tuning-v1.md §3 key 2: macro (equal-weight mean) beats higher H_o."""
    m_ids = dev_ids("macm", 4)
    c_ids = dev_ids("macc", 1)
    qs = [
        sb.question(m_ids[0], "ordinary", "quartz tone zero", gt_memory=["mem:q0"]),
        sb.question(m_ids[1], "ordinary", "quartz tone one", gt_memory=["mem:q1"]),
        sb.question(m_ids[2], "ordinary", "quartz tone two", gt_memory=["mem:q2"]),
        sb.question(m_ids[3], "ordinary", "quartz tone three", gt_memory=["mem:q3"]),
        sb.question(
            c_ids[0],
            "ordinary",
            "velvet river four",
            gt_conversations=["conv:paper-lantern:v4@0"],
        ),
    ]
    filler = " ".join(f"pad{i}" for i in range(30))
    memories = {
        **_pad_memories(10, "mk"),
        "mem:q0": f"quartz tone zero {filler}",
        "mem:q1": f"quartz tone one {filler}",
        "mem:d2": "quartz tone two",
        "mem:d3": "quartz tone three",
        "mem:v4-d": "velvet river four velvet river four velvet river four",
    }
    extra_convs = {
        "all": [
            {
                "id": "note:q0-d",
                "role": "user",
                "text": "quartz tone zero quartz tone zero quartz tone zero",
                "content": "quartz tone zero quartz tone zero quartz tone zero",
            },
            {
                "id": "note:q1-d",
                "role": "user",
                "text": "quartz tone one quartz tone one quartz tone one",
                "content": "quartz tone one quartz tone one quartz tone one",
            },
            {
                "id": "conv:paper-lantern:v4@0",
                "role": "user",
                "text": f"velvet river four {filler}",
                "content": f"velvet river four {filler}",
            },
        ],
    }
    # At k=1 under rrf(1, 1): note:q0-d/q1-d beat mem:q0/q1 (0/4 mem),
    # and mem:v4-d beats conv:v4 (0/1 conv).
    # - (memory=2, conv=1): q0,q1 hit (2/4 mem, 0/1 conv) -> macro=0.25, H_o=2
    # - (memory=1, conv=2): q4 hits (0/4 mem, 1/1 conv) -> macro=0.50, H_o=1
    # - (memory=2, conv=2): q0,q1 hit, q4 loses to mem:v4-d (3x vs 1x) -> macro=0.25, H_o=2
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "macro",
        qs,
        base_arm=arm("b", fusion="rrf", weights={"memory": 1, "bm25s": 1}),
        k=1,
        grid={"weights": [1], "source_weights": [1, 2], "memory_floor": [None]},
        memories=memories,
        extra_convs=extra_convs,
    )
    assert_ok(proc)
    assert rec_source_weights(rec) == {
        "memory": 1.0,
        "notes": 1.0,
        "conversations": 2.0,
    }, rec["recommended"]
    assert rec["recommended_scores"]["macro"] == pytest.approx(0.5), rec["recommended_scores"]


def test_cli_key3_overall_breaks_macro_tie(tmp_path):
    """fusion-tuning-v1.md §3 key 3: equal macro -> larger H_o wins."""
    m_ids = dev_ids("hom", 1)
    c_ids = dev_ids("hoc", 2)
    qs = [
        sb.question(m_ids[0], "ordinary", "amber kiln zero", gt_memory=["mem:k0"]),
        sb.question(
            c_ids[0],
            "ordinary",
            "maple bridge one",
            gt_conversations=["conv:paper-lantern:m1@0"],
        ),
        sb.question(
            c_ids[1],
            "ordinary",
            "tidal shelf two",
            gt_conversations=["conv:paper-lantern:t2@0"],
        ),
    ]
    filler = " ".join(f"pad{i}" for i in range(30))
    memories = {
        **_pad_memories(10, "ho"),
        "mem:k0": f"amber kiln zero {filler}",
        "mem:m1-d": "maple bridge one maple bridge one maple bridge one",
        "mem:t2-d": "tidal shelf two tidal shelf two tidal shelf two",
    }
    extra_convs = {
        "all": [
            {
                "id": "note:k0-d",
                "role": "user",
                "text": "amber kiln zero amber kiln zero amber kiln zero",
                "content": "amber kiln zero amber kiln zero amber kiln zero",
            },
            {
                "id": "conv:paper-lantern:m1@0",
                "role": "user",
                "text": f"maple bridge one {filler}",
                "content": f"maple bridge one {filler}",
            },
            {
                "id": "conv:paper-lantern:t2@0",
                "role": "user",
                "text": f"tidal shelf two {filler}",
                "content": f"tidal shelf two {filler}",
            },
        ],
    }
    # - (memory=2, conv=1): 1/1 mem, 0/2 conv -> macro=0.5, H_o=1
    # - (memory=1, conv=2): 0/1 mem, 2/2 conv -> macro=0.5, H_o=2
    # - (memory=2, conv=2): 1/1 mem, 0/2 conv -> macro=0.5, H_o=1
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "ho",
        qs,
        base_arm=arm("b", fusion="rrf", weights={"memory": 1, "bm25s": 1}),
        k=1,
        grid={"weights": [1], "source_weights": [1, 2], "memory_floor": [None]},
        memories=memories,
        extra_convs=extra_convs,
    )
    assert_ok(proc)
    assert rec_source_weights(rec) == {
        "memory": 1.0,
        "notes": 1.0,
        "conversations": 2.0,
    }, rec["recommended"]
    assert rec["recommended_scores"]["overall"]["hit"] == 2, rec["recommended_scores"]


def test_cli_key4_remember_breaks_tie(tmp_path):
    """fusion-tuning-v1.md §3 key 4: equal macro/H_o -> larger R beats MRR and distance."""
    ids = dev_ids("remk", 1)
    qs = [
        sb.question(
            ids[0],
            "stale",
            "lantern harbor fog",
            gt_memory=["mem:new-harbor"],
            gt_old=["mem:old-harbor"],
        ),
    ]
    filler = " ".join(f"pad{i}" for i in range(30))
    memories = {
        **_pad_memories(10, "rem"),
        "mem:new-harbor": "lantern harbor fog lantern harbor fog lantern harbor fog",
    }
    extra_vault = {
        "old-harbor.md": (
            "---\nid: mem:old-harbor\ntitle: old harbor\nstatus: stale\n---\n\n"
            f"lantern harbor fog {filler}\n"
        ),
    }
    convs = {
        "conv:paper-lantern:decoy@0": "lantern harbor fog lantern harbor fog",
    }
    # At k=2 under base rrf(1, 4): [mem:new-harbor, conv:decoy] -> H_o=1, R=0.
    # At weights=(1, 1), sw=(1, 1, 1): conv:decoy (2x) beats mem:old-harbor (1x+filler) -> R=0.
    # At weights=(1, 1), sw=(memory=2, 1, 1): mem:old-harbor moves to rank 2 -> R=1!
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "remk",
        qs,
        base_arm=arm("b", fusion="rrf", weights={"memory": 1, "bm25s": 4}),
        k=2,
        grid={"weights": [1], "source_weights": [1, 2], "memory_floor": [None]},
        memories=memories,
        conversations=convs,
        extra_vault=extra_vault,
    )
    assert_ok(proc)
    assert rec_source_weights(rec) == {
        "memory": 2.0,
        "notes": 1.0,
        "conversations": 1.0,
    }, rec["recommended"]
    assert rec["recommended_scores"]["remember"] == {"n": 1, "hit": 1}, rec["recommended_scores"]
    assert rec["changed"] is True


def _mrr_bank(prefix: str):
    ids = dev_ids(prefix, 1)
    qs = [
        sb.question(
            ids[0],
            "ordinary",
            "obsidian lantern",
            gt_conversations=["conv:paper-lantern:obs-gold@0"],
        )
    ]
    memories = {"mem:obs-decoy": "obsidian lantern obsidian lantern"}
    convs = {"conv:paper-lantern:obs-gold@0": "obsidian lantern"}
    return qs, memories, convs


def test_cli_key5_mrr_breaks_tie(tmp_path):
    """fusion-tuning-v1.md §3 key 5: equal macro/H_o/R -> larger MRR wins; changed is true."""
    qs, mem, convs = _mrr_bank("mrrk")
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "mrrk",
        qs,
        base_arm=arm("b", fusion="fill"),
        k=2,
        grid={"weights": [1], "source_weights": [1, 2], "memory_floor": [None]},
        memories=mem,
        conversations=convs,
    )
    assert_ok(proc)
    assert rec_source_weights(rec) == {
        "memory": 1.0,
        "notes": 1.0,
        "conversations": 2.0,
    }, rec["recommended"]
    assert rec["baseline"]["mrr"] == pytest.approx(0.5)
    assert rec["recommended_scores"]["mrr"] == pytest.approx(1.0)
    assert rec["changed"] is True


def test_cli_key6_distance_to_neutral_weights_and_source_weights(tmp_path):
    """fusion-tuning-v1.md §3 key 6: nearest to neutral wins across weights & source_weights."""
    qs, mem, convs = _mrr_bank("distw")
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "distw",
        qs,
        base_arm=arm("b", fusion="fill"),
        k=2,
        grid={"weights": [1], "source_weights": [0.5, 1, 2], "memory_floor": [None]},
        memories=mem,
        conversations=convs,
    )
    assert_ok(proc)
    # memory=0.5 has distance 0.5 < conversations=2.0 distance 1.0;
    # unused notes/conversations stay 1.0.
    assert rec_source_weights(rec) == {
        "memory": 0.5,
        "notes": 1.0,
        "conversations": 1.0,
    }, rec["recommended"]

    # When channel weights or smaller sw=0.75 vs sw=2.0 is available:
    # 0.75 (dist 0.25) beats 2.0 (dist 1.0).
    proc2, rec2, _, _ = _fit_cli(
        tmp_path,
        "distsw",
        qs,
        base_arm=arm("b", fusion="fill"),
        k=2,
        grid={"weights": [1], "source_weights": [0.75, 1, 2], "memory_floor": [None]},
        memories=mem,
        conversations=convs,
    )
    assert_ok(proc2)
    assert rec_source_weights(rec2) == {"memory": 0.75, "notes": 1.0, "conversations": 1.0}


def test_cli_key6_distance_counts_memory_floor(tmp_path):
    """fusion-tuning-v1.md §3 key 6: memory_floor adds to distance (beats key 7 '1' < 'null')."""
    ids = dev_ids("distfl", 1)
    qs = [sb.question(ids[0], "ordinary", "amber bell", gt_memory=["mem:bell-gold"])]
    filler = " ".join(f"pad{i}" for i in range(30))
    memories = {
        **{f"mem:df-{i}": f"bell unrelated token {i} meadow" for i in range(10)},
        "mem:bell-gold": f"amber bell {filler}",
    }
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "distfl",
        qs,
        base_arm=arm("b", fusion="rrf", weights={"memory": 0, "bm25s": 1}),
        k=2,
        grid={"weights": [1], "memory_floor": [None, 1]},
        memories=memories,
        conversations={
            # Low IDF on "bell" (present in 10 pads) + high IDF & TF on "amber"
            # -> bm25s ranks d1, d2 first!
            "conv:paper-lantern:bell-d1@0": "amber amber amber amber",
            "conv:paper-lantern:bell-d2@0": "amber amber amber",
        },
    )
    assert_ok(proc)
    assert rec["changed"] is True and rec_weights(rec) == {"memory": 1.0, "bm25s": 1.0}
    assert rec["recommended"]["arm"].get("memory_floor") is None, rec["recommended"]


def test_cli_key7_canonical_json_breaks_distance_tie(tmp_path):
    """fusion-tuning-v1.md §3 key 7: equal distance -> smaller canonical JSON wins."""
    qs, mem, convs = _mrr_bank("lexk")
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "lexk",
        qs,
        base_arm=arm("b", fusion="fill"),
        k=2,
        grid={"weights": [1], "source_weights": [0.5, 1, 1.5], "memory_floor": [None]},
        memories=mem,
        conversations=convs,
    )
    assert_ok(proc)
    # Both (memory=0.5, conv=1) and (memory=1, conv=1.5) achieve mrr=1.0 and dist=0.5.
    # Canonical JSON: "conversations":1,"memory":0.5 < "conversations":1.5,"memory":1.
    assert rec_source_weights(rec) == {
        "memory": 0.5,
        "notes": 1.0,
        "conversations": 1.0,
    }, rec["recommended"]


def test_cli_macro_compared_as_fraction_not_float(tmp_path):
    """fusion-tuning-v1.md §3: macro compared as Fraction (1/10+2/10 == 3/10+0) -> key 7."""
    m_ids = dev_ids("fracm", 10)
    c_ids = dev_ids("fracc", 10)
    qs = []
    memories: dict[str, str] = {}
    extra_rows: list[dict[str, Any]] = []
    # q0 (mem): always hits (no decoy) -> +1/10 in both (memory=2,conv=1) and (memory=1,conv=2)
    qs.append(sb.question(m_ids[0], "ordinary", "tango token zero", gt_memory=["mem:fm0"]))
    memories["mem:fm0"] = "tango token zero"
    # q1, q2 (mem): hit when memory=2, miss when memory=1 (against note: decoy which stays sw=1)
    for idx in (1, 2):
        tok = f"memboxx {idx}"
        qs.append(sb.question(m_ids[idx], "ordinary", tok, gt_memory=[f"mem:fm{idx}"]))
        memories[f"mem:fm{idx}"] = tok
        extra_rows.append(
            {
                "id": f"note:fm-d{idx}",
                "role": "user",
                "text": f"{tok} {tok}",
                "content": f"{tok} {tok}",
            }
        )
    # q3..q9 (mem): always miss (decoy note: only)
    for idx in range(3, 10):
        tok = f"missmemx {idx}"
        qs.append(sb.question(m_ids[idx], "ordinary", tok, gt_memory=[f"mem:fm{idx}"]))
        extra_rows.append({"id": f"note:fm-m{idx}", "role": "user", "text": tok, "content": tok})
    # q10, q11 (conv): hit ONLY when memory=1, conv=2 (against mem decoy at rank 1)
    for idx in (0, 1):
        tok = f"convboxx {idx}"
        qs.append(
            sb.question(
                c_ids[idx],
                "ordinary",
                tok,
                gt_conversations=[f"conv:paper-lantern:fc{idx}@0"],
            )
        )
        memories[f"mem:fc-d{idx}"] = f"{tok} {tok}"
        extra_rows.append(
            {
                "id": f"conv:paper-lantern:fc{idx}@0",
                "role": "user",
                "text": tok,
                "content": tok,
            }
        )
    # q12..q19 (conv): always miss
    for idx in range(2, 10):
        tok = f"missconvx {idx}"
        qs.append(
            sb.question(
                c_ids[idx],
                "ordinary",
                tok,
                gt_conversations=[f"conv:paper-lantern:fc{idx}@0"],
            )
        )
        memories[f"mem:fc-m{idx}"] = tok

    # (memory=2, conv=1): 3/10 + 0/10 = Fraction(3, 20) (float 0.15)
    # (memory=1, conv=2): 1/10 + 2/10 = Fraction(3, 20) (float 0.15000000000000002)
    # Equal macro, H_o=3, R=0, mrr=3.0, dist=1 -> canonical JSON chooses memory=2, conv=1
    # ("conversations":1,"memory":2 < "conversations":2,"memory":1).
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "frac",
        qs,
        base_arm=arm("b", fusion="fill"),
        k=1,
        grid={"weights": [1], "source_weights": [1, 2], "memory_floor": [None]},
        memories=memories,
        extra_convs={"all": extra_rows},
    )
    assert_ok(proc)
    assert rec_source_weights(rec) == {"memory": 2.0, "notes": 1.0, "conversations": 1.0}, (
        rec["recommended"],
        rec["recommended_scores"],
    )


def test_cli_grid_result_independent_of_value_order(tmp_path):
    """fusion-tuning-v1.md §4: full-grid result depends only on §3 keys, not value order."""
    qs, mem, convs = _mrr_bank("orderk")
    _, rec_a, _, _ = _fit_cli(
        tmp_path,
        "order_a",
        qs,
        base_arm=arm("b", fusion="fill"),
        k=2,
        grid={
            "weights": [0.5, 1, 1.5, 4],
            "source_weights": [0.5, 1, 2],
            "memory_floor": [None, 1],
        },
        memories=mem,
        conversations=convs,
    )
    _, rec_b, _, _ = _fit_cli(
        tmp_path,
        "order_b",
        qs,
        base_arm=arm("b", fusion="fill"),
        k=2,
        grid={
            "weights": [4, 1.5, 1, 0.5],
            "source_weights": [2, 1, 0.5],
            "memory_floor": [1, None],
        },
        memories=mem,
        conversations=convs,
    )
    assert rec_a is not None and rec_b is not None
    assert rec_a["recommended"] == rec_b["recommended"], (
        rec_a["recommended"],
        rec_b["recommended"],
    )


def test_cli_recommend_baseline_when_nothing_strictly_better(tmp_path):
    """fusion-tuning-v1.md §4: not strictly better on keys 1-5 -> keep base renamed tuned."""
    ids = dev_ids("samek", 2)
    qs = [
        sb.question(ids[0], "ordinary", "amber kettle", gt_memory=["mem:g0"]),
        sb.question(ids[1], "ordinary", "violet harbor", gt_memory=["mem:g1"]),
    ]
    base = arm("b", fusion="rrf", weights={"memory": 2})
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "same",
        qs,
        base_arm=base,
        k=1,
        grid={"weights": [0.5, 1, 2], "source_weights": [0.5, 1], "memory_floor": [None, 1]},
        memories={"mem:g0": "amber kettle", "mem:g1": "violet harbor"},
    )
    assert_ok(proc)
    assert rec["changed"] is False, rec["recommended"]
    assert rec["recommended"]["arm"]["name"] == "tuned"
    for key in ("memory", "bm25s", "qdrant", "multihop", "fusion", "weights", "rerank"):
        assert rec["recommended"]["arm"][key] == rec["base_arm"][key], (
            key,
            rec["recommended"]["arm"],
            rec["base_arm"],
        )
    assert rec_source_weights(rec) == {"memory": 1.0, "notes": 1.0, "conversations": 1.0}
    assert rec["requires_source_weights"] is False
    assert rec["recommended_scores"] == rec["baseline"]


# --------------------------------------------------------------------------
# §4 search methods & limits (via CLI)
# --------------------------------------------------------------------------

def _auto_limit_bank(prefix: str):
    ids = dev_ids(prefix, 1)
    qs = [sb.question(ids[0], "ordinary", "amber kettle", gt_memory=["mem:amber"])]
    memories = {"mem:amber": "amber kettle"}
    return qs, memories


def test_cli_search_auto_uses_grid_at_exact_20000(tmp_path):
    """fusion-tuning-v1.md §4: --search auto with 20000 candidates (4^2 * 5^3 * 10) -> grid."""
    qs, mem = _auto_limit_bank("autoeq")
    grid = {
        "weights": [0.5, 1, 2, 4],
        "source_weights": [0.5, 1, 2, 4, 8],
        "memory_floor": [None, 1, 2, 3, 4, 5, 6, 7, 8, 9],
    }
    proc, rec, _, _ = _fit_cli(
        tmp_path, "auto20k", qs, base_arm=arm("b", fusion="fill"), k=10, grid=grid, memories=mem,
    )
    assert_ok(proc)
    assert rec["search"]["method"] == "grid" and rec["search"]["requested"] == "auto", rec["search"]
    assert rec["search"]["evaluated"] == 20000, rec["search"]


def test_cli_search_auto_falls_back_to_coordinate_above_20000(tmp_path):
    """fusion-tuning-v1.md §4: --search auto with 22000 candidates -> coordinate, passes <= 10."""
    qs, mem = _auto_limit_bank("autogt")
    grid = {
        "weights": [0.5, 1, 2, 4],
        "source_weights": [0.5, 1, 2, 4, 8],
        "memory_floor": [None, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
    }
    proc, rec, _, _ = _fit_cli(
        tmp_path, "auto22k", qs, base_arm=arm("b", fusion="fill"), k=10, grid=grid, memories=mem,
    )
    assert_ok(proc)
    assert (
        rec["search"]["method"] == "coordinate" and rec["search"]["requested"] == "auto"
    ), rec["search"]
    assert 1 <= rec["search"]["passes"] <= 10, rec["search"]


def test_cli_search_grid_too_large(tmp_path):
    """fusion-tuning-v1.md §4/§8: --search grid > 20000 -> exit 2, 'grid_too_large'."""
    qs, mem = _auto_limit_bank("biggrid")
    grid = {
        "weights": [0.5, 1, 2, 4],
        "source_weights": [0.5, 1, 2, 4, 8],
        "memory_floor": [None, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
    }
    proc, _, _, out = _fit_cli(
        tmp_path,
        "biggrid",
        qs,
        base_arm=arm("b", fusion="fill"),
        k=10,
        grid=grid,
        search="grid",
        memories=mem,
    )
    assert_fail(proc, "grid_too_large")
    assert not (out / "recommendation.json").exists()


def test_cli_search_coordinate_finds_move_and_reports_method(tmp_path):
    """fusion-tuning-v1.md §4: --search coordinate finds improvement; passes <= 10."""
    qs, mem, convs = _mrr_bank("coordk")
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "coordk",
        qs,
        base_arm=arm("b", fusion="fill"),
        k=2,
        grid={"weights": [1], "source_weights": [1, 2], "memory_floor": [None]},
        search="coordinate",
        memories=mem,
        conversations=convs,
    )
    assert_ok(proc)
    assert (
        rec["search"]["method"] == "coordinate"
        and rec["search"]["requested"] == "coordinate"
    ), rec["search"]
    assert 1 <= rec["search"]["passes"] <= 10, rec["search"]
    assert rec_source_weights(rec) == {
        "memory": 1.0,
        "notes": 1.0,
        "conversations": 2.0,
    }, rec["recommended"]


def test_cli_search_grid_explicit_requested(tmp_path):
    """fusion-tuning-v1.md §4: --search grid -> method grid, requested grid, full product."""
    qs, mem, convs = _mrr_bank("gridexp")
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "gridexp",
        qs,
        base_arm=arm("b", fusion="fill"),
        k=2,
        grid={"weights": [0, 1, 2], "source_weights": [1, 2], "memory_floor": [None, 1]},
        search="grid",
        memories=mem,
        conversations=convs,
    )
    assert_ok(proc)
    assert rec["search"]["method"] == "grid" and rec["search"]["requested"] == "grid", rec["search"]
    assert rec["search"]["evaluated"] == (3 ** 2) * (2 ** 3) * 2, rec["search"]


# --------------------------------------------------------------------------
# §5 dev-only & alias restriction on both kernel and lexical backends (via CLI)
# --------------------------------------------------------------------------

def _alias_leak_bank(root: Path, owner_split: str) -> Path:
    d = dev_ids("leakq", 3)
    h = ho_ids("leakq", 1)
    owner = h[0] if owner_split == "held-out" else d[0]
    qs = [
        sb.question(
            d[0],
            "ordinary",
            "where is the zephyr gamma kept",
            gt_memory=["mem:violet-harbor"],
        ),
        sb.question(
            d[1],
            "ordinary",
            "where is the crimson prism kept",
            gt_memory=["mem:copper-kettle"],
        ),
        sb.question(d[2], "ordinary", "maple compass ridge", gt_memory=["mem:maple-compass"]),
        sb.question(h[0], "ordinary", "violet harbor timetable", gt_memory=["mem:violet-harbor"]),
    ]
    aliases = [
        {
            "question_id": owner,
            "alias": "zephyr gamma",
            "canonical": "violet harbor",
            "memory_id": "mem:violet-harbor",
        },
        {
            # Unowned alias (question_id=None): kept per eval-bank-v1 §5 + fusion-tuning-v1 §5.
            "question_id": None,
            "alias": "crimson prism",
            "canonical": "copper kettle",
            "memory_id": "mem:copper-kettle",
        },
    ]
    memories = {
        "mem:violet-harbor": "The violet harbor keeps the ferry timetable.",
        "mem:copper-kettle": "The copper kettle brews green tea.",
        "mem:maple-compass": "The maple compass points toward the ridge.",
    }
    return sb.write_bank(root, qs, memories=memories, aliases=aliases)


@pytest.mark.parametrize("backend", ["kernel", "lexical"])
def test_cli_fit_restricts_aliases_to_dev_and_unowned(tmp_path, backend):
    """fusion-tuning-v1.md §5:
    CLI fit keeps dev + unowned aliases and strips held-out on both backends."""
    arms = sb.write_arms(tmp_path / f"arms-{backend}.json", [arm("m", bm25s=False, multihop=True)])
    grid = tmp_path / f"grid-{backend}.json"
    grid.write_text(json.dumps({"weights": [1], "memory_floor": [None]}), encoding="utf-8")
    hits = {}
    for owner in ("held-out", "dev"):
        bank = _alias_leak_bank(tmp_path / f"bank-{backend}-{owner}", owner)
        out = tmp_path / f"out-{backend}-{owner}"
        proc = cli(
            [
                "fit", "--bank", bank, "--arms", arms, "--base", "m",
                "--grid", grid, "--backend", backend, "--k", "1", "--out", out,
            ],
            tmp_path,
        )
        assert_ok(proc)
        rec = json.loads((out / "recommendation.json").read_text(encoding="utf-8"))
        assert rec["n"] == 3, rec["n"]
        hits[owner] = rec["baseline"]["by_source"]["memory"]["hit"]
    # held-out owner: unowned (d[1]) + direct (d[2]) = 2 hits; dev owner: all 3 hit.
    assert hits == {"held-out": 2, "dev": 3}, (backend, hits)


# --------------------------------------------------------------------------
# Shared module fixture for §6 recommendation + §7 ledger CLI suites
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
        [
            "fit",
            "--bank",
            info["root"],
            "--arms",
            arms,
            "--base",
            "l4-all",
            "--grid",
            grid,
            "--out",
            out,
        ],
        base,
    )
    manifest = json.loads((base / "bank" / "manifest.json").read_text(encoding="utf-8"))
    return {
        "base": base,
        "info": info,
        "arms": arms,
        "grid": grid,
        "out": out,
        "proc": proc,
        "manifest": manifest,
        "snapshot": snapshot,
    }


def _rec_a(bank_a) -> dict[str, Any]:
    assert_ok(bank_a["proc"])
    return json.loads((bank_a["out"] / "recommendation.json").read_text(encoding="utf-8"))


def _strings_forbidden(info: dict[str, Any]) -> list[str]:
    out: list[str] = []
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
# §6 recommendation file (via CLI)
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


def _check_scores(s: dict[str, Any], label: str) -> None:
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


def test_cli_fit_recommendation_fields(tmp_path, bank_a):
    """fusion-tuning-v1.md §6:
    recommendation.json fields, contract base_arm, eval.tool run compat."""
    rec = _rec_a(bank_a)
    info, manifest = bank_a["info"], bank_a["manifest"]
    assert REC_FIELDS <= set(rec), sorted(REC_FIELDS - set(rec))
    assert rec["schema"] == "fusion-tuning-v1", rec["schema"]
    assert rec["split"] == "dev" and rec["dev_pairs_selection_biased"] is True, rec
    assert (
        rec["bank_version"] == manifest["bank_version"]
        and rec["questions_sha256"] == manifest["questions_sha256"]
    ), rec
    assert type(rec["n"]) is int and rec["n"] == len(info["dev_ids"])
    assert type(rec["k"]) is int and rec["k"] == 10

    # Contract-derived expected base_arm (no internal arm-validator oracle).
    expected_base = {
        "name": "l4-all",
        "memory": True,
        "bm25s": True,
        "qdrant": True,
        "multihop": True,
        "fusion": "fill",
        "weights": {},
        "rerank": False,
    }
    if "query_shape" in rec["base_arm"]:
        expected_base["query_shape"] = "raw"
    if "memory_floor" in rec["base_arm"]:
        expected_base["memory_floor"] = None
    assert rec["base_arm"] == expected_base, rec["base_arm"]

    assert set(rec["grid"]) == {"weights", "source_weights", "memory_floor"}, rec["grid"]
    assert set(rec["search"]) >= {"method", "requested", "evaluated", "passes"}, rec["search"]
    assert rec["search"]["requested"] == "auto" and rec["search"]["method"] == "grid", rec["search"]
    assert rec["search"]["evaluated"] == (2 ** 3) * 2, rec["search"]
    _check_scores(rec["baseline"], "baseline")
    _check_scores(rec["recommended_scores"], "recommended_scores")

    dev = [q for q in info["questions"] if q["id"] in info["dev_ids"]]
    assert rec["baseline"]["overall"]["n"] == len(dev)
    assert rec["baseline"]["by_source"]["notes"]["n"] == sum(1 for q in dev if q["gt_notes"])
    assert rec["baseline"]["by_source"]["conversations"]["n"] == sum(
        1 for q in dev if q["gt_conversations"]
    )
    assert rec["baseline"]["remember"]["n"] == sum(
        1 for q in dev if q["category"] in ("stale", "conflict", "superseded")
    )

    r = rec["recommended"]
    assert set(r) >= {"arm", "source_weights"} and r["arm"]["name"] == "tuned", r
    for key in ("memory", "bm25s", "qdrant", "multihop", "rerank"):
        assert r["arm"][key] == expected_base[key], (key, r["arm"])
    assert set(r["source_weights"]) == set(SOURCES), r["source_weights"]
    assert isinstance(rec["requires_source_weights"], bool) and isinstance(rec["changed"], bool)
    assert rec["requires_source_weights"] == any(
        float(v) != 1.0 for v in r["source_weights"].values()
    )
    for key in ("memfw_version", "git_branch", "git_commit"):
        assert isinstance(rec[key], str), (key, rec[key])

    # Public-CLI contract verification: recommended["arm"] is accepted by python -m eval.tool run.
    arms_file = sb.write_arms(tmp_path / "rec-arms.json", [rec["base_arm"], r["arm"]])
    rproc = run_tool(
        [
            "run",
            "--bank",
            info["root"],
            "--arms",
            arms_file,
            "--split",
            "dev",
            "--out",
            tmp_path / "run-out",
        ],
        tmp_path,
    )
    assert_ok(rproc)
    assert (tmp_path / "run-out" / "summary.json").is_file()


def test_cli_fit_dev_pairs(bank_a):
    """fusion-tuning-v1.md §6 + eval-tool-v1.md §4: five dev pair groups with exact McNemar p."""
    rec = _rec_a(bank_a)
    groups = _iter_pair_groups(rec["dev_pairs"])
    assert len(groups) == 5, groups
    for name, p in groups:
        assert all(type(p[x]) is int for x in ("plus", "minus", "n")), (name, p)
        if "p_exact" in p and p["p_exact"] is not None:
            assert p["p_exact"] == pytest.approx(mcnemar_ref(p["plus"], p["minus"])), (name, p)


def test_cli_fit_fingerprint_recomputed(bank_a):
    """fusion-tuning-v1.md §6: fingerprint = sha256 of canonical JSON without the field."""
    rec = _rec_a(bank_a)
    assert rec["fingerprint"] == my_fingerprint(rec), (rec["fingerprint"], my_fingerprint(rec))


def test_cli_fit_fingerprint_non_ascii_not_escaped(tmp_path):
    """fusion-tuning-v1.md §6: canonical JSON keeps non-ASCII (ensure_ascii=False)."""
    qs, mem, convs = _mrr_bank("fpq")
    proc, rec, _, _ = _fit_cli(
        tmp_path,
        "nonascii",
        qs,
        base_arm=arm("b", fusion="fill"),
        k=2,
        grid={"weights": [1, 2], "memory_floor": [None]},
        memories=mem,
        conversations=convs,
        bank_version="版本-α",
    )
    assert_ok(proc)
    assert rec["bank_version"] == "版本-α"
    assert rec["fingerprint"] == my_fingerprint(rec), (rec["fingerprint"], my_fingerprint(rec))
    body = {k: v for k, v in rec.items() if k != "fingerprint"}
    escaped = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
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


# --------------------------------------------------------------------------
# §7 accept CLI: verdicts, Holm, schema, leaks, ledger
# --------------------------------------------------------------------------

def _accept(
    bank_root: Path,
    rec_path: Path,
    ledger: Path,
    out: Path,
    home: Path,
) -> subprocess.CompletedProcess:
    return cli(
        [
            "accept",
            "--bank",
            bank_root,
            "--recommendation",
            rec_path,
            "--ledger",
            ledger,
            "--out",
            out,
        ],
        home,
    )


DISTINCT_WORDS = [
    ("almond", "barge"),
    ("velvet", "compass"),
    ("saffron", "lantern"),
    ("granite", "thimble"),
    ("cobalt", "harbor"),
    ("copper", "kettle"),
    ("indigo", "ferry"),
    ("quartz", "meadow"),
    ("maple", "sundial"),
    ("obsidian", "beacon"),
    ("cedar", "anchor"),
    ("amber", "abacus"),
]


def _craft_fit_and_accept_bank(
    tmp_path: Path,
    name: str,
    *,
    n_ho: int,
    dev_prefers_conv: bool,
    base_arm: dict[str, Any],
    grid: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Fit on dev then accept on n_ho held-out ordinary gt_memory questions via CLI."""
    d_ids = dev_ids(f"{name}d", 2)
    h_ids = ho_ids(f"{name}h", n_ho)
    qs: list[dict[str, Any]] = []
    memories: dict[str, str] = _pad_memories(12, name)
    convs: dict[str, str] = {}
    filler = " ".join(f"fill{i}" for i in range(30))

    for idx, qid in enumerate(d_ids):
        w1, w2 = DISTINCT_WORDS[idx]
        tok = f"{w1} {w2}"
        if dev_prefers_conv:
            cid = f"conv:paper-lantern:d-{idx}@0"
            qs.append(sb.question(qid, "ordinary", tok, gt_conversations=[cid]))
            convs[cid] = f"{tok} {filler}"
            memories[f"mem:d-decoy-{idx}-a"] = f"{tok} {tok} {tok}"
            memories[f"mem:d-decoy-{idx}-b"] = f"{tok} {tok}"
        else:
            mid = f"mem:d-gold-{idx}"
            qs.append(sb.question(qid, "ordinary", tok, gt_memory=[mid]))
            memories[mid] = f"{tok} {filler}"
            convs[f"conv:paper-lantern:d-decoy-{idx}a@0"] = f"{tok} {tok} {tok}"
            convs[f"conv:paper-lantern:d-decoy-{idx}b@0"] = f"{tok} {tok}"

    ho_qs: list[dict[str, Any]] = []
    for idx, qid in enumerate(h_ids):
        w1, w2 = DISTINCT_WORDS[2 + idx]
        tok = f"{w1} {w2}"
        mid = f"mem:h-gold-{idx}"
        q = sb.question(qid, "ordinary", tok, gt_memory=[mid])
        qs.append(q)
        ho_qs.append(q)
        if dev_prefers_conv:
            # Under base fill (memory first), mem gold (3x) beats conv decoy (1x+filler) -> 100%.
            # Under sw={"conversations": 2}, conv decoy (2 * 2/62) beats mem gold (1 * 2/61) -> 0%!
            memories[mid] = f"{tok} {tok} {tok}"
            convs[f"conv:paper-lantern:h-decoy-{idx}@0"] = f"{tok} {filler}"
        else:
            # Under base rrf(1, 1), conv decoys put mem gold at rank 3 in bm25s -> 0% baseline.
            # Under sw={"memory": 2}, mem gold beats conv decoys -> 100% recommended!
            memories[mid] = f"{tok} {filler}"
            convs[f"conv:paper-lantern:h-decoy-{idx}a@0"] = f"{tok} {tok} {tok}"
            convs[f"conv:paper-lantern:h-decoy-{idx}b@0"] = f"{tok} {tok}"

    proc, rec, bank, fit_out = _fit_cli(
        tmp_path,
        name,
        qs,
        base_arm=base_arm,
        k=1,
        grid=grid or {"weights": [1], "source_weights": [1, 2], "memory_floor": [None]},
        memories=memories,
        conversations=convs,
    )
    assert_ok(proc)
    assert rec is not None
    ledger = tmp_path / f"{name}-ledger.jsonl"
    acc_out = tmp_path / f"{name}-acc"
    aproc = _accept(bank, fit_out / "recommendation.json", ledger, acc_out, tmp_path)
    assert_ok(aproc)
    acc = json.loads((acc_out / "acceptance.json").read_text(encoding="utf-8"))
    assert json.loads(aproc.stdout) == acc
    return rec, acc, ho_qs


def test_cli_accept_improved_verdict(tmp_path):
    """fusion-tuning-v1.md §7: +7/-0 on overall+memory (Holm m=2, p=0.03125) -> improved."""
    _, acc, ho_qs = _craft_fit_and_accept_bank(
        tmp_path,
        "hoimp",
        n_ho=7,
        dev_prefers_conv=False,
        base_arm=arm("b", fusion="rrf", weights={"memory": 1, "bm25s": 1}),
    )
    assert acc["verdict"] == {
        "no_regression": True,
        "improved": True,
        "any_minus_gt_plus": False,
    }, acc["verdict"]
    p = _pairs_map(acc["pairs"])
    assert (p["overall"]["plus"], p["overall"]["minus"]) == (7, 0), p
    assert (p["memory"]["plus"], p["memory"]["minus"]) == (7, 0), p
    assert p["memory"]["p_holm"] == pytest.approx(0.03125), p["memory"]
    _check_holm(acc)
    text = json.dumps(acc, ensure_ascii=False)
    leaked = [s for q in ho_qs for s in (q["id"], q["query"], *q["gt_memory"])] + [
        pfx for pfx in ("mem:", "kh:", "conv:") if pfx in text
    ]
    assert [s for s in leaked if s in text] == [], leaked


def test_cli_accept_significant_regression_verdict(tmp_path):
    """fusion-tuning-v1.md §7: -7/+0 -> no_regression false, improved false, any_minus_gt_plus."""
    _, acc, _ = _craft_fit_and_accept_bank(
        tmp_path,
        "horeg",
        n_ho=7,
        dev_prefers_conv=True,
        base_arm=arm("b", fusion="fill"),
    )
    assert acc["verdict"] == {
        "no_regression": False,
        "improved": False,
        "any_minus_gt_plus": True,
    }, (acc["verdict"], acc["pairs"])
    p = _pairs_map(acc["pairs"])
    assert (p["overall"]["plus"], p["overall"]["minus"]) == (0, 7), p
    assert (p["memory"]["plus"], p["memory"]["minus"]) == (0, 7), p
    _check_holm(acc)


def test_cli_accept_small_regression_is_not_significant_verdict(tmp_path):
    """fusion-tuning-v1.md §7: -4/+0 (p=0.125) -> no_regression true, any_minus_gt_plus true."""
    _, acc, _ = _craft_fit_and_accept_bank(
        tmp_path,
        "hosmall",
        n_ho=4,
        dev_prefers_conv=True,
        base_arm=arm("b", fusion="fill"),
    )
    p = _pairs_map(acc["pairs"])
    assert (p["memory"]["plus"], p["memory"]["minus"]) == (0, 4), p
    assert p["memory"]["p_exact"] == pytest.approx(0.125), p["memory"]
    assert acc["verdict"] == {
        "no_regression": True,
        "improved": False,
        "any_minus_gt_plus": True,
    }, acc["verdict"]
    _check_holm(acc)


def test_cli_accept_unchanged_fill_verdict(tmp_path):
    """fusion-tuning-v1.md §7: unchanged fill uses fill -> equal to baseline, pairs +0/-0."""
    rec, acc, _ = _craft_fit_and_accept_bank(
        tmp_path,
        "hofill",
        n_ho=5,
        dev_prefers_conv=False,
        base_arm=arm("b", fusion="fill"),
        grid={"weights": [1], "memory_floor": [None]},
    )
    assert rec["changed"] is False, rec["recommended"]
    for _, p in _iter_pair_groups(acc["pairs"]):
        assert p["plus"] == 0 and p["minus"] == 0, p
    assert acc["verdict"] == {
        "no_regression": True,
        "improved": False,
        "any_minus_gt_plus": False,
    }, acc["verdict"]
    _check_holm(acc)


def _write_rec(path: Path, rec: dict[str, Any]) -> Path:
    path.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    return path


def _rec_for_bank(rec: dict[str, Any], bank_root: Path) -> dict[str, Any]:
    rec = copy.deepcopy(rec)
    manifest = json.loads((bank_root / "manifest.json").read_text(encoding="utf-8"))
    rec["questions_sha256"] = manifest["questions_sha256"]
    return refingerprint(rec)


def _ledger_row_a(bank_a) -> dict[str, Any]:
    info = bank_a["info"]
    ho = [q for q in info["questions"] if q["id"] in info["held_out_ids"]]
    ids = sorted({q["id"] for q in ho})
    return {
        "questions_sha256": bank_a["manifest"]["questions_sha256"],
        "held_out_sha256": sha("\n".join(ids)),
        "held_out_ids": sorted(sha(i) for i in ids),
        "held_out_queries": sorted(sha(norm_query(q["query"])) for q in ho),
    }


def test_cli_accept_writes_acceptance_and_ledger(tmp_path, bank_a):
    """fusion-tuning-v1.md §7/§8: CLI accept writes acceptance.json and hash-only ledger row."""
    rec = _rec_a(bank_a)
    ledger, out = tmp_path / "ledger.jsonl", tmp_path / "acc"
    proc = _accept(
        bank_a["info"]["root"],
        bank_a["out"] / "recommendation.json",
        ledger,
        out,
        tmp_path,
    )
    assert_ok(proc)
    acc = json.loads((out / "acceptance.json").read_text(encoding="utf-8"))
    assert json.loads(proc.stdout) == acc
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
    assert set(acc) >= want_keys, sorted(acc)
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
    assert [p for p in ("mem:", "kh:", "conv:") if p in text] == []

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


def _fake_row(**match: Any) -> dict[str, Any]:
    row = {
        "questions_sha256": sha("q-other"),
        "held_out_sha256": sha("h-other"),
        "held_out_ids": [sha("id-other")],
        "held_out_queries": [sha("query other")],
        "fingerprint": sha("fp-other"),
        "bank_version": "other-bank",
    }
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


def _aliases_for(info: dict[str, Any], qs: list[dict[str, Any]]) -> list[dict[str, str]]:
    present = {q["id"] for q in qs}
    return [a for a in info["aliases"] if a["question_id"] in present]


def _variant_bank(root: Path, bank_a, *, keep_ids: list[str], new_prefix: str, n_new: int) -> Path:
    info = bank_a["info"]
    qmap = {q["id"]: q for q in info["questions"]}
    qs = [qmap[i] for i in info["dev_ids"]]
    for i in keep_ids:
        q = dict(qmap[i])
        q["query"] = f"Fresh wording for record {i.split('-')[-1]} {new_prefix}"
        qs.append(q)
    memories: dict[str, str] = {}
    for n, qid in enumerate(ho_ids(new_prefix, n_new)):
        mid = f"mem:{new_prefix}-{n}"
        memories[mid] = f"The {new_prefix} record number {n} lists a lantern."
        qs.append(
            sb.question(
                qid,
                "ordinary",
                f"Which lantern record {new_prefix} {n}",
                gt_memory=[mid],
            )
        )
    random.Random(7).shuffle(qs)
    for q in qs:
        for mid in q["gt_memory"] + q["gt_old"]:
            memories.setdefault(mid, f"Synthetic record {mid.split(':', 1)[1]}.")
    return sb.write_bank(root, qs, memories=memories, aliases=_aliases_for(info, qs))


def _consume_a(tmp_path: Path, bank_a) -> Path:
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
        tmp_path / "bank_c",
        qs,
        memories=memories,
        aliases=_aliases_for(info, qs),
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


def test_cli_ledger_row_written_before_scoring(tmp_path):
    """fusion-tuning-v1.md §7/§8: the CLI appends the ledger row before it
    scores the held-out questions, so a run that dies mid-scoring still
    consumes the held-out set.

    Black-box observation: a bank with 800 held-out questions makes scoring
    take long enough that the ledger row can be seen while the process is
    still running and no acceptance.json exists yet.  The run is then killed
    mid-scoring; the row survives and a second accept on the same held-out
    set is refused with ``held_out_used``.
    """
    base = tmp_path / "big-bank"
    dev = sb.pick_ids("ordinary", 5, "dev")
    held = sb.pick_ids("heldout", 800, "held-out")
    questions = [
        sb.question(qid, "ordinary", "alpha beta", gt_memory=["mem:a"]) for qid in dev + held
    ]
    bank = sb.write_bank(base, questions, memories={"mem:a": "alpha beta record"})
    arms = sb.write_arms(
        tmp_path / "arms.json",
        [arm("l0-memory", bm25s=False), arm("l4-all", bm25s=False)],
    )
    grid = tmp_path / "grid.json"
    grid.write_text(json.dumps({"weights": [1]}), encoding="utf-8")
    fit = cli(
        [
            "fit", "--bank", bank, "--arms", arms, "--base", "l4-all",
            "--grid", grid, "--out", tmp_path / "fit",
        ],
        tmp_path,
    )
    assert_ok(fit)
    rec_path = tmp_path / "fit" / "recommendation.json"
    ledger = tmp_path / "ledger.jsonl"
    out_dir = tmp_path / "acc"
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "eval.tool.tune", "accept",
            "--bank", str(bank), "--recommendation", str(rec_path),
            "--ledger", str(ledger), "--out", str(out_dir),
        ],
        cwd=str(sb.REPO),
        env=sb.clean_env(tmp_path, CLI_ENV),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            if ledger.exists() and ledger.stat().st_size > 0:
                break
            rc = proc.poll()
            if rc is not None:
                _, err = proc.communicate()
                pytest.fail(
                    f"accept exited rc={rc} before the ledger row was observable: {err[-400:]!r}"
                )
            time.sleep(0.005)
        else:
            pytest.fail("no ledger row appeared within 120s")
        assert proc.poll() is None, "process finished; ledger could not be observed mid-run"
        assert not (out_dir / "acceptance.json").exists(), (
            "acceptance.json existed while the ledger row was first observable"
        )
        proc.kill()
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)
    assert proc.returncode != 0, "the killed run must not report success"
    rows = sb.read_jsonl(ledger)
    assert len(rows) == 1, ledger.read_text(encoding="utf-8")
    questions_sha256 = json.loads((bank / "manifest.json").read_text(encoding="utf-8"))[
        "questions_sha256"
    ]
    assert rows[0]["questions_sha256"] == questions_sha256, rows[0]
    again = _accept(bank, rec_path, ledger, tmp_path / "acc2", tmp_path)
    assert_fail(again, "held_out_used")


# --------------------------------------------------------------------------
# §8 CLI exit codes, reason codes, and backward compatibility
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


def test_cli_other_failure_single_reason_line(tmp_path, bank_a):
    """fusion-tuning-v1.md §8: other failures -> exit 2, single-line exception/reason token."""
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
        lines = proc.stderr.strip().splitlines()
        assert len(lines) == 1, proc.stderr
        assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", lines[0]), proc.stderr
        assert "Traceback" not in proc.stderr, proc.stderr


def _strip_additive_080(obj: Any) -> Any:
    """Strip additive 0.8.0 fields (by_source, query_shape) for PREVIOUS_TOOL comparison."""
    if isinstance(obj, dict):
        return {
            k: _strip_additive_080(v)
            for k, v in obj.items()
            if k not in ("by_source", "query_shape")
        }
    if isinstance(obj, list):
        return [_strip_additive_080(v) for v in obj]
    return obj


def test_tool_runner_default_output_unchanged(tmp_path):
    """fusion-tuning-v1.md 前言/§6:
    `python -m eval.tool run` matches previous tool (no timing/additive 0.8.0 fields)."""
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
        files: dict[str, Any] = {}
        for p in sorted(out.iterdir()):
            if p.suffix == ".json":
                files[p.name] = _strip_additive_080(
                    sb.strip_timing(json.loads(p.read_text(encoding="utf-8")))
                )
            elif p.suffix == ".jsonl":
                files[p.name] = [
                    _strip_additive_080(sb.strip_timing(r)) for r in sb.read_jsonl(p)
                ]
            else:
                files[p.name] = p.read_bytes()
        res[name] = files
    assert sorted(res["tip"]) == sorted(res["prev"]), (sorted(res["tip"]), sorted(res["prev"]))
    for name in res["tip"]:
        assert res["tip"][name] == res["prev"][name], name

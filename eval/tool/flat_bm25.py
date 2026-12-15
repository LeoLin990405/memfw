"""Flat BM25 baseline over one public eval bank.

One BM25 index holds every bank document: vault memories, notes and
conversation rows. There is no layering, no fusion, no rerank, no multihop
expansion and no admission filter, so a retired or superseded document can be
returned next to the current one. The arm exists to show what the retrieval
stack looks like before any of those steps run.

Documents are loaded by ``eval.tool.lexical.LexicalIndex`` so the front
matter and the JSONL rows are parsed in exactly one place. The BM25 score
comes from the pinned ``bm25s`` release, never from a local formula.

Metrics
-------
``hit@10`` is ``eval.scoring.score.hit_at_k`` over the fused ids and the
current gold ids (``gt_memory + gt_notes + gt_conversations``).

``MRR@10`` is the reciprocal rank of the first current-gold id inside the
top-10 unique ids. The rank starts at 1 and the value is 0.0 when no
current-gold id is in the top 10. That is the same value
``eval.tool.sources._rank`` reports as ``rr`` when it is handed a
k-capped id list, which is the list the runner hands it.

Only counts and rates leave this module: no query text, no question id, no
gold id, no hit id and no file path.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn

from eval.banks.load import load_bank
from eval.banks.split import split_of
from eval.scoring.score import hit_at_k
from eval.tool.arms import validate_arm
from eval.tool.fuse import fuse_hits
from eval.tool.lexical import LexicalIndex
from eval.tool.runner import run_questions

FLAT_ARM: dict[str, Any] = {
    "name": "flat-bm25",
    "memory": False,
    "bm25s": True,
    "qdrant": False,
    "multihop": False,
    "fusion": "fill",
    "weights": {},
    "rerank": False,
}

CATEGORIES: tuple[str, ...] = ("alias", "stale", "conflict", "superseded", "ordinary")
SOURCE_FIELDS: tuple[tuple[str, str], ...] = (
    ("memory", "gt_memory"),
    ("notes", "gt_notes"),
    ("conversations", "gt_conversations"),
)
METRIC_SCHEMA = "flat-bm25-metrics-v1"
_COMMIT = re.compile(r"[0-9a-f]{40}")
_BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,80}")


class FlatBM25Index:
    """One BM25 index over every document of one bank.

    The backend is flat on purpose: one channel, no admission, no filter.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        lexical = LexicalIndex(self.root)
        self.docs: list[dict[str, str]] = list(lexical.docs)
        self.by_id: dict[str, dict[str, str]] = dict(lexical.by_id)
        self.bm25s_version = lexical.bm25s_version
        self._bm25: Any = None
        self._build()
        self._branch, self._commit = _git_identity()

    def _build(self) -> None:
        """Index every document with bm25s. No local scoring is written here."""

        try:
            import bm25s
        except ImportError:
            raise ValueError("bm25s_unavailable") from None
        if not self.docs:
            return
        tokens = bm25s.tokenize(
            [doc["text"] for doc in self.docs],
            stopwords=[],
            show_progress=False,
        )
        model = bm25s.BM25()
        model.index(tokens, show_progress=False)
        self._bm25 = model

    def retrieve(self, question: Mapping[str, Any], arm: Mapping[str, Any]) -> list[dict[str, Any]]:
        """One channel, every positive-scoring document, no admission."""

        require_flat_arm(arm)
        return [{"name": "bm25s", "hits": self._search(str(question["query"]))}]

    def _search(self, query: str) -> list[dict[str, str]]:
        if self._bm25 is None:
            return []
        import bm25s

        tokens = bm25s.tokenize(
            [query],
            stopwords=[],
            show_progress=False,
            return_ids=False,
        )[0]
        if not tokens:
            return []
        scores = self._bm25.get_scores(tokens)
        ranked = sorted(
            range(len(self.docs)),
            key=lambda index: (-float(scores[index]), self.docs[index]["id"]),
        )
        hits: list[dict[str, str]] = []
        for index in ranked:
            if float(scores[index]) <= 0.0:
                break
            doc = self.docs[index]
            hits.append({"id": doc["id"], "status": doc["status"]})
        return hits

    def adapters(self) -> list[dict[str, str]]:
        projection = f"bm25s-{self.bm25s_version}" if self.bm25s_version else ""
        return [
            {
                "name": "bm25s",
                "projection_version": projection,
                "embed_fingerprint": "none",
            }
        ]

    def provenance(self) -> dict[str, str]:
        return {"git_branch": self._branch, "git_commit": self._commit}


def require_flat_arm(arm: Mapping[str, Any]) -> None:
    """Refuse an arm that is not flat. The reason code names the first breach."""

    if arm.get("memory"):
        raise ValueError("flat_arm_memory")
    if arm.get("qdrant"):
        raise ValueError("flat_arm_qdrant")
    if arm.get("multihop"):
        raise ValueError("flat_arm_multihop")
    if arm.get("rerank"):
        raise ValueError("flat_arm_rerank")
    if arm.get("weights"):
        raise ValueError("flat_arm_weights")
    if arm.get("memory_floor") is not None:
        raise ValueError("flat_arm_memory_floor")
    if arm.get("fusion") != "fill":
        raise ValueError("flat_arm_fusion")
    if not arm.get("bm25s"):
        raise ValueError("flat_arm_bm25s")
    if "fleet" in arm:
        raise ValueError("flat_arm_fleet")


def aggregate_metrics(
    questions: Sequence[Mapping[str, Any]],
    arms: Sequence[Mapping[str, Any]],
    backend: Any,
    *,
    split: str,
    k: int = 10,
    bank_version: str = "inline",
) -> dict[str, Any]:
    """hit@10 and MRR@10 per arm, per category and per source.

    Aggregation only: the ranking comes from the backend, the numbers come
    from ``eval.scoring.score.hit_at_k`` and from the MRR rule above.
    """

    chosen = [question for question in questions if _selected(str(question["id"]), split)]
    report: dict[str, Any] = {
        "schema": METRIC_SCHEMA,
        "bank_version": bank_version,
        "split": split,
        "k": k,
        "n": len(chosen),
        "arms": {},
    }
    for arm in arms:
        rows = [_score_question(question, arm, backend, k=k) for question in chosen]
        report["arms"][str(arm["name"])] = {
            "overall": _block([(row["hit_at_10"], row["mrr_at_10"]) for row in rows]),
            "by_category": {
                category: _block(
                    [
                        (row["hit_at_10"], row["mrr_at_10"])
                        for row in rows
                        if row["category"] == category
                    ]
                )
                for category in CATEGORIES
                if any(row["category"] == category for row in rows)
            },
            "by_source": {
                name: _block([row["sources"][name] for row in rows])
                for name, _field in SOURCE_FIELDS
            },
        }
    return report


def _score_question(
    question: Mapping[str, Any],
    arm: Mapping[str, Any],
    backend: Any,
    *,
    k: int,
) -> dict[str, Any]:
    channels = list(backend.retrieve(question, arm))
    fused = fuse_hits(channels, arm, k)
    ids = [hit["id"] for hit in fused]
    current = [
        *question["gt_memory"],
        *question["gt_notes"],
        *question["gt_conversations"],
    ]
    sources: dict[str, tuple[float | None, float | None]] = {}
    for name, field in SOURCE_FIELDS:
        gold = list(question[field])
        sources[name] = (hit_at_k(ids, gold, 10), _mrr_at_10(ids, gold))
    return {
        "category": str(question["category"]),
        "hit_at_10": hit_at_k(ids, current, 10),
        "mrr_at_10": _mrr_at_10(ids, current),
        "sources": sources,
    }


def _block(pairs: Sequence[tuple[float | None, float | None]]) -> dict[str, Any]:
    """Counts and rates only. A question with no gold leaves the block."""

    usable = [(hit, mrr) for hit, mrr in pairs if hit is not None and mrr is not None]
    block: dict[str, Any] = {"n": len(usable)}
    if not usable:
        return block
    block["hit_at_10"] = sum(hit for hit, _mrr in usable) / len(usable)
    block["mrr_at_10"] = sum(mrr for _hit, mrr in usable) / len(usable)
    return block


def _mrr_at_10(ids: Sequence[str], gold: Sequence[str]) -> float | None:
    """Reciprocal rank of the first gold id inside the top-10 unique ids."""

    if not gold:
        return None
    wanted = set(gold)
    for rank, item in enumerate(_unique(ids)[:10], start=1):
        if item in wanted:
            return 1.0 / rank
    return 0.0


def _unique(ids: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in ids:
        if item in seen:
            continue
        seen.add(item)
        ordered.append(item)
    return ordered


def _selected(question_id: str, split: str) -> bool:
    return split == "all" or split_of(question_id) == split


class ScriptedClock:
    """A zero-argument clock that advances one tick per call.

    The runner records per-segment timings. A scripted clock makes those
    timings a function of the run order alone, so two runs of the same bank
    produce byte-identical summary files.
    """

    def __init__(self, step: float = 1.0) -> None:
        self._now = 0.0
        self._step = step

    def __call__(self) -> float:
        self._now += self._step
        return self._now


def _git_identity() -> tuple[str, str]:
    here = Path(__file__).resolve()
    root: Path | None = None
    for parent in (here, *here.parents):
        if (parent / ".git").exists():
            root = parent
            break
    if root is None:
        return "", ""
    try:
        commit = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        branch = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return "", ""
    if _COMMIT.fullmatch(commit) is None:
        commit = ""
    if _BRANCH.fullmatch(branch) is None:
        branch = ""
    return branch, commit


def _reject_json_constant(_token: str) -> NoReturn:
    """Reject non-RFC-8259 constants (NaN, Infinity, -Infinity) in arm files."""

    raise ValueError("config_invalid_json")


def _load_arms(path: Path) -> list[dict[str, Any]]:
    """Parse an arms JSON config strictly per RFC 8259."""

    try:
        text = path.read_text(encoding="utf-8")
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError("config_invalid_json") from None
    if not isinstance(parsed, list) or not all(isinstance(item, dict) for item in parsed):
        raise ValueError("invalid_arm")
    return parsed


def _build_run(args: argparse.Namespace) -> tuple[list[dict[str, Any]], Any]:
    """The arms and the backend for one run."""

    if args.backend == "flat":
        arms = _load_arms(args.arms) if args.arms is not None else [dict(FLAT_ARM)]
        for arm in arms:
            require_flat_arm(validate_arm(dict(arm)))
        return arms, FlatBM25Index(args.bank)
    if args.arms is None:
        raise ValueError("arms_required")
    arms = _load_arms(args.arms)
    if args.backend == "lexical":
        return arms, LexicalIndex(args.bank)
    from eval.tool.kernel import KernelIndex

    return arms, KernelIndex(args.bank)


def _agreement(metrics: Mapping[str, Any], summary: Mapping[str, Any], k: int) -> int:
    """The flat overall hit@10 must equal the runner's own number."""

    problems: list[str] = []
    if k != 10:
        problems.append(f"k={k}: the runner stores hit_at_{k} under the hit_at_10 key")
    raw_arms = summary.get("arms")
    official_arms: Mapping[str, Any] = raw_arms if isinstance(raw_arms, Mapping) else {}
    for name, block in metrics["arms"].items():
        official_arm = official_arms.get(name)
        official = official_arm.get("hit_at_10") if isinstance(official_arm, Mapping) else None
        mine = block["overall"].get("hit_at_10")
        if official is None or mine is None:
            problems.append(f"{name}: missing overall hit@10")
        elif abs(float(official) - float(mine)) > 1e-12:
            problems.append(f"{name}: runner hit_at_10 {official} != flat metric {mine}")
    if problems:
        for problem in problems:
            print(f"mismatch: {problem}", file=sys.stderr)
        return 3
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.tool.flat_bm25",
        description="Run the flat BM25 arm on one eval bank split",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run one arm set on one bank split")
    run.add_argument("--bank", type=Path, required=True)
    run.add_argument("--split", default="dev", choices=("dev", "held-out", "all"))
    run.add_argument("--k", type=int, choices=(10,), default=10, help="fixed metric cutoff")
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--arms", type=Path, default=None)
    run.add_argument("--backend", choices=("flat", "lexical", "kernel"), default="flat")
    args = parser.parse_args(argv)

    try:
        if args.backend == "flat" and args.out.exists() and any(args.out.iterdir()):
            raise ValueError("output_not_empty")
        arms, backend = _build_run(args)
        bank = load_bank(args.bank)
        version = str(bank.manifest["bank_version"])
        digest = str(bank.manifest["questions_sha256"])
        summary = run_questions(
            bank.questions,
            arms,
            backend,
            split=args.split,
            k=args.k,
            results_dir=args.out,
            bank_version=version,
            questions_sha256=digest,
            clock=ScriptedClock(),
        )
        metrics = aggregate_metrics(
            bank.questions,
            arms,
            backend,
            split=args.split,
            k=args.k,
            bank_version=version,
        )
    except (OSError, ValueError, json.JSONDecodeError, KeyError) as exc:
        code = str(exc) if isinstance(exc, ValueError) and str(exc) else exc.__class__.__name__
        print(code, file=sys.stderr)
        return 2

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(metrics, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    (out / "flat-metrics.json").write_text(payload, encoding="utf-8")
    sys.stdout.write(payload)
    return _agreement(metrics, summary, args.k)


if __name__ == "__main__":
    raise SystemExit(main())

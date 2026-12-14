"""Score one retrieval path over the derive bank, grouped by chain length.

Every question goes through the existing primitives: the backend retrieve
call, then eval.tool.fuse.fuse_hits(channels, arm, k), and the result is
judged with eval.scoring.score.hit_at_k.  All questions are scored; the
chain length comes from chains.jsonl.

Reported per chain length and overall:

* hit@10 -- the bank's gt_memory, the answer-bearing document, is in the
  top 10.  This is the headline number.
* evidence_hit@10 -- SUPPLEMENTARY: any document of the evidence chain is
  in the top 10.
* chain_recall@10 -- SUPPLEMENTARY: fraction of the whole evidence chain
  that is in the top 10.

Run:  python -m eval.risk_matrix.derive.score --backend flat|lexical|kernel
      --arms ARMS.json [--k 10] [--bank DIR]
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

from eval.banks.split import split_of
from eval.risk_matrix.derive._inputs import fact_seed_ids, validate_chain_file, validate_root
from eval.scoring.score import hit_at_k
from eval.tool.arms import validate_arm
from eval.tool.fuse import fuse_hits

DEFAULT_ROOT = Path(__file__).resolve().parent
BANK_DIRNAME = "bank-v1"
CHAINS_NAME = "chains.jsonl"


def _load_arms(path: Path) -> list[dict[str, Any]]:
    """Read an arms file and normalise every arm."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        payload = payload.get("arms", [])
    return [validate_arm(dict(arm)) for arm in payload]


def _build_backend(name: str, bank: Path, arm: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    """Build the backend and the arm it is driven with."""
    if name == "flat":
        from eval.tool.flat_bm25 import FLAT_ARM, FlatBM25Index

        return FlatBM25Index(bank), dict(FLAT_ARM)
    if name == "lexical":
        from eval.tool.lexical import LexicalIndex

        return LexicalIndex(bank), arm
    if name == "kernel":
        from eval.tool.kernel import KernelIndex

        return KernelIndex(bank), arm
    raise ValueError(f"unknown_backend:{name}")


def _load_chains(path: Path) -> dict[str, dict[str, Any]]:
    chains: dict[str, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        row = json.loads(line)
        chains[row["id"]] = row
    return chains


def _score(
    backend: Any,
    arm: dict[str, Any],
    questions: list[dict[str, Any]],
    chains: dict[str, dict[str, Any]],
    k: int,
) -> list[dict[str, Any]]:
    """One row per question with the three chain-aware numbers."""
    rows: list[dict[str, Any]] = []
    for question in questions:
        channels = backend.retrieve(question, arm)
        fused = fuse_hits(channels, arm, k)
        ids = [hit["id"] for hit in fused]
        top = list(dict.fromkeys(ids))[:k]
        evidence = list(chains[question["id"]]["evidence"])
        hit = hit_at_k(ids, question["gt_memory"], k)
        evidence_hit = hit_at_k(ids, evidence, k)
        recall = len(set(top) & set(evidence)) / len(evidence) if evidence else 0.0
        rows.append(
            {
                "id": question["id"],
                "chain_len": int(chains[question["id"]]["chain_len"]),
                "split": split_of(question["id"]),
                "hit": float(hit or 0.0),
                "evidence_hit": float(evidence_hit or 0.0),
                "chain_recall": recall,
            }
        )
    return rows


def _group(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group the per-question rows by chain length."""
    grouped: list[dict[str, Any]] = []
    for chain_len in sorted({row["chain_len"] for row in rows}):
        subset = [row for row in rows if row["chain_len"] == chain_len]
        grouped.append(
            {
                "chain_len": chain_len,
                "n": len(subset),
                "hit@10": round(sum(row["hit"] for row in subset) / len(subset), 4),
                "evidence_hit@10": round(
                    sum(row["evidence_hit"] for row in subset) / len(subset), 4
                ),
                "chain_recall@10": round(
                    sum(row["chain_recall"] for row in subset) / len(subset), 4
                ),
                "splits": dict(sorted(Counter(row["split"] for row in subset).items())),
            }
        )
    return grouped


def _overall(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The same three numbers over every question."""
    return {
        "n": len(rows),
        "hit@10": round(sum(row["hit"] for row in rows) / len(rows), 4),
        "evidence_hit@10": round(sum(row["evidence_hit"] for row in rows) / len(rows), 4),
        "chain_recall@10": round(sum(row["chain_recall"] for row in rows) / len(rows), 4),
        "splits": dict(sorted(Counter(row["split"] for row in rows).items())),
    }


def main(argv: list[str] | None = None) -> int:
    """Score one retrieval path and print the JSON summary."""
    parser = argparse.ArgumentParser(description="Score the derive bank by chain length.")
    parser.add_argument("--backend", choices=("flat", "lexical", "kernel"), required=True)
    parser.add_argument("--arms", type=Path, required=True, help="arms json file")
    parser.add_argument("--k", type=int, choices=(10,), default=10, help="fixed metric cutoff")
    parser.add_argument("--bank", type=Path, default=None, help="bank directory")
    parser.add_argument("--chains", type=Path, default=None, help="chains.jsonl")
    args = parser.parse_args(argv)
    bank: Path = args.bank or (DEFAULT_ROOT / BANK_DIRNAME)
    chains_path: Path = args.chains or (bank.parent / CHAINS_NAME)
    problems = validate_root(bank.parent, require_gold=False)
    try:
        seed_ids = fact_seed_ids(bank.parent)
    except (OSError, ValueError):
        # validate_root already reported the broken facts file. An empty seed
        # list keeps the chain check failing closed instead of raising here.
        seed_ids = []
    problems.extend(validate_chain_file(chains_path, seed_ids))
    if problems:
        raise ValueError(";".join(problems))
    arms = _load_arms(args.arms)
    if not arms:
        raise ValueError("no_arms")
    arm = arms[0]
    backend, used_arm = _build_backend(args.backend, bank, arm)
    from eval.banks.load import load_bank

    bank_rows = load_bank(bank)
    chains = _load_chains(chains_path)
    rows = _score(backend, used_arm, bank_rows.questions, chains, args.k)
    print(
        json.dumps(
            {
                "backend": args.backend,
                "arm": used_arm["name"],
                "arm_source": "flat_arm_constant" if args.backend == "flat" else "arms_file",
                "k": args.k,
                "bank": str(bank),
                "questions": len(rows),
                "metric_notes": {
                    "hit@10": "answer-bearing document (bank gt_memory) inside the top k",
                    "evidence_hit@10": "SUPPLEMENTARY: any evidence document inside the top k",
                    "chain_recall@10": "SUPPLEMENTARY: fraction of the evidence chain in the top k",
                },
                "rows": _group(rows),
                "overall": _overall(rows),
            },
            sort_keys=True,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

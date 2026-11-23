"""Run configured arms against an eval-bank-v1 directory."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from eval.banks.load import load_bank
from eval.tool.kernel import KernelIndex
from eval.tool.lexical import LexicalIndex
from eval.tool.runner import run_questions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run eval-tool-v1")
    parser.add_argument("command", choices=("run",))
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--arms", type=Path, required=True)
    parser.add_argument("--backend", choices=("lexical", "kernel"), default="lexical")
    parser.add_argument("--split", default="dev")
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        bank = load_bank(args.bank)
        arms = json.loads(args.arms.read_text(encoding="utf-8"))
        summary = run_questions(
            bank.questions,
            arms,
            KernelIndex(args.bank) if args.backend == "kernel" else LexicalIndex(args.bank),
            split=args.split,
            k=args.k,
            results_dir=args.out,
            bank_version=str(bank.manifest["bank_version"]),
            questions_sha256=str(bank.manifest["questions_sha256"]),
        )
    except (OSError, ValueError, json.JSONDecodeError, KeyError) as exc:
        code = str(exc) if isinstance(exc, ValueError) and str(exc) else exc.__class__.__name__
        print(code, file=sys.stderr)
        return 2
    json.dump(summary, sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

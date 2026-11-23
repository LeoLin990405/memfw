"""Run configured arms against an eval-bank-v1 directory."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path, PurePath

from eval.banks.load import load_bank
from eval.tool.fleet import FleetPair
from eval.tool.kernel import KernelIndex
from eval.tool.lexical import LexicalIndex
from eval.tool.runner import run_questions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run eval-tool-v1")
    parser.add_argument("command", choices=("run",))
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--arms", type=Path, required=True)
    parser.add_argument("--backend", choices=("lexical", "kernel", "fleet"), default="lexical")
    parser.add_argument("--fleet-arg", action="append", default=None)
    parser.add_argument("--fleet-live", action="store_true")
    parser.add_argument("--latency-ratio", type=float)
    parser.add_argument("--split", default="dev")
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.backend == "fleet":
        prefix = args.fleet_arg or []
        if not prefix:
            print("fleet_command", file=sys.stderr)
            return 2
        if PurePath(prefix[0]).name == "memfw-fleet" and not args.fleet_live:
            print("fleet_live", file=sys.stderr)
            return 2
    elif args.fleet_arg or args.fleet_live or args.latency_ratio is not None:
        print("fleet_backend", file=sys.stderr)
        return 2
    try:
        bank = load_bank(args.bank)
        arms = json.loads(args.arms.read_text(encoding="utf-8"))
        if args.backend == "fleet":
            backend = FleetPair(
                args.bank,
                list(args.fleet_arg),
                live=args.fleet_live,
                latency_ratio=args.latency_ratio,
            )
        elif args.backend == "kernel":
            backend = KernelIndex(args.bank)
        else:
            backend = LexicalIndex(args.bank)
        summary = run_questions(
            bank.questions,
            arms,
            backend,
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

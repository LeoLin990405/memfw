"""Score a bank from a predictions JSONL file. Prints one JSON object."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from eval.banks.load import load_bank
from eval.scoring.score import score_bank


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score a public eval bank")
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--predictions", type=Path, required=True)
    parser.add_argument("--split", default="dev")
    parser.add_argument("--k", type=int, default=10)
    args = parser.parse_args(argv)
    try:
        bank = load_bank(args.bank)
        predictions = _load_predictions(args.predictions)
        report = score_bank(
            bank.questions,
            predictions,
            split=args.split,
            k=args.k,
            bank_version=str(bank.manifest["bank_version"]),
        )
    except (OSError, ValueError, json.JSONDecodeError, KeyError) as exc:
        code = exc.__class__.__name__
        if isinstance(exc, ValueError) and str(exc) in {"split", "k", "questions_sha256"}:
            code = str(exc)
        print(code, file=sys.stderr)
        return 2
    json.dump(report, sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
    return 0


def _load_predictions(path: Path) -> dict[str, list[Any]]:
    found: dict[str, list[Any]] = {}
    text = path.read_text(encoding="utf-8")
    for line in text.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        found[row["id"]] = list(row["hits"])
    return found


if __name__ == "__main__":
    raise SystemExit(main())

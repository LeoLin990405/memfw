"""Command line for fusion-tuning-v1: ``fit`` on dev, ``accept`` once on held-out."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from eval.banks.load import load_bank
from eval.banks.split import split_of
from eval.tool.tuning import accept, check_recommendation, fit_fusion


def _backend(name: str, root: Path) -> Any:
    if name == "kernel":
        from eval.tool.kernel import KernelIndex

        return KernelIndex(root)
    from eval.tool.lexical import LexicalIndex

    return LexicalIndex(root)


def _write(root: Path, name: str, payload: dict[str, Any]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _base_arm(path: Path, name: str) -> dict[str, Any]:
    arms = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(arms, list):
        raise ValueError("base_arm")
    for arm in arms:
        if isinstance(arm, dict) and arm.get("name") == name:
            return arm
    raise ValueError("base_arm")


def _fit(args: argparse.Namespace) -> dict[str, Any]:
    bank = load_bank(args.bank)
    base = _base_arm(args.arms, args.base)
    grid = None
    if args.grid is not None:
        grid = json.loads(args.grid.read_text(encoding="utf-8"))
        if not isinstance(grid, dict):
            raise ValueError("invalid_grid")
    # Only the id goes through split_of. Held-out rows are dropped here and
    # fit_fusion refuses any that slip through.
    dev = [question for question in bank.questions if split_of(str(question["id"])) == "dev"]
    payload = fit_fusion(
        dev,
        _backend(args.backend, args.bank),
        base,
        split="dev",
        k=args.k,
        grid=grid,
        search=args.search,
        bank_version=str(bank.manifest["bank_version"]),
        questions_sha256=str(bank.manifest["questions_sha256"]),
    )
    _write(args.out, "recommendation.json", payload)
    return payload


def _used(ledger: Path, questions_sha256: str) -> bool:
    if not ledger.exists():
        return False
    for line in ledger.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if isinstance(row, dict) and row.get("questions_sha256") == questions_sha256:
            return True
    return False


def _accept(args: argparse.Namespace) -> dict[str, Any]:
    bank = load_bank(args.bank)
    sha = str(bank.manifest["questions_sha256"])
    recommendation = json.loads(args.recommendation.read_text(encoding="utf-8"))
    check_recommendation(recommendation, sha)
    if _used(args.ledger, sha):
        raise ValueError("held_out_used")
    args.ledger.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "bank_version": str(bank.manifest["bank_version"]),
        "fingerprint": recommendation["fingerprint"],
        "questions_sha256": sha,
    }
    # The ledger line goes in before any held-out row is scored, so a crash
    # still counts as the one use.
    with args.ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")
    held = [question for question in bank.questions if split_of(str(question["id"])) == "held-out"]
    payload = accept(
        held,
        _backend(args.backend, args.bank),
        recommendation,
        split="held-out",
        questions_sha256=sha,
    )
    _write(args.out, "acceptance.json", payload)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="fusion-tuning-v1")
    sub = parser.add_subparsers(dest="command", required=True)
    fit = sub.add_parser("fit")
    fit.add_argument("--bank", type=Path, required=True)
    fit.add_argument("--arms", type=Path, required=True)
    fit.add_argument("--base", required=True)
    fit.add_argument("--grid", type=Path)
    fit.add_argument("--search", choices=("auto", "coordinate", "grid"), default="auto")
    fit.add_argument("--backend", choices=("kernel", "lexical"), default="kernel")
    fit.add_argument("--k", type=int, default=10)
    fit.add_argument("--out", type=Path, required=True)
    acc = sub.add_parser("accept")
    acc.add_argument("--bank", type=Path, required=True)
    acc.add_argument("--recommendation", type=Path, required=True)
    acc.add_argument("--ledger", type=Path, required=True)
    acc.add_argument("--backend", choices=("kernel", "lexical"), default="kernel")
    acc.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        payload = _fit(args) if args.command == "fit" else _accept(args)
    except (OSError, ValueError, json.JSONDecodeError, KeyError, TypeError) as exc:
        if isinstance(exc, json.JSONDecodeError) or not isinstance(exc, ValueError) or not str(exc):
            code = exc.__class__.__name__
        else:
            code = str(exc)
        print(code, file=sys.stderr)
        return 2
    json.dump(payload, sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

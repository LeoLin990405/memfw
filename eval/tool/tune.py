"""Command line for fusion-tuning-v1: ``fit`` on dev, ``accept`` once on held-out."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # Windows: no advisory lock, the ledger check still runs
    fcntl = None  # type: ignore[assignment]

from eval.banks.load import load_bank
from eval.banks.split import split_of
from eval.tool.tuning import (
    accept,
    check_recommendation,
    fit_fusion,
    held_out_key,
    held_out_marks,
    restrict_aliases,
)

_CODE = re.compile(r"[a-z][a-z0-9_]{0,40}")


class _Parser(argparse.ArgumentParser):
    """argparse that prints one reason code instead of the usage text."""

    def error(self, message: str) -> None:  # noqa: ARG002
        print("arguments", file=sys.stderr)
        raise SystemExit(2)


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
    backend = _backend(args.backend, args.bank)
    # Alias items name their question; a held-out item's canonical text points
    # at that question's gold, so the fit only sees dev items.
    restrict_aliases(backend, "dev")
    payload = fit_fusion(
        dev,
        backend,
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


def _used(text: str, new: dict[str, Any]) -> bool:
    ids, queries = set(new["held_out_ids"]), set(new["held_out_queries"])
    for line in text.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            continue
        if row.get("questions_sha256") == new["questions_sha256"]:
            return True
        if row.get("held_out_sha256") == new["held_out_sha256"]:
            return True
        # Any shared held-out question, by id or by query, counts as a reuse.
        if ids & set(row.get("held_out_ids") or ()):
            return True
        if queries & set(row.get("held_out_queries") or ()):
            return True
    return False


def _claim(ledger: Path, row: dict[str, Any]) -> None:
    """Refuse a held-out set already in the ledger, else append it. Locked."""

    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a+", encoding="utf-8") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            handle.seek(0)
            if _used(handle.read(), row):
                raise ValueError("held_out_used")
            handle.seek(0, 2)
            handle.write(json.dumps(row, sort_keys=True) + "\n")
            handle.flush()
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _accept(args: argparse.Namespace) -> dict[str, Any]:
    bank = load_bank(args.bank)
    sha = str(bank.manifest["questions_sha256"])
    recommendation = json.loads(args.recommendation.read_text(encoding="utf-8"))
    # Every check on the recommendation runs before the ledger is touched, so a
    # bad file does not use up the held-out set.
    check_recommendation(recommendation, sha)
    held = [question for question in bank.questions if split_of(str(question["id"])) == "held-out"]
    marks = held_out_marks(held)
    row = {
        "bank_version": str(bank.manifest["bank_version"]),
        "fingerprint": str(recommendation["fingerprint"]),
        "held_out_ids": marks["ids"],
        "held_out_queries": marks["queries"],
        "held_out_sha256": held_out_key(str(question["id"]) for question in held),
        "questions_sha256": sha,
    }
    # The ledger line goes in before any held-out row is scored, so a crash
    # still counts as the one use. It also keys on per-question hashes, so
    # reordering, dropping or renaming questions does not buy a second look.
    _claim(args.ledger, row)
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
    parser = _Parser(description="fusion-tuning-v1")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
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
    except Exception as exc:  # noqa: BLE001 - every failure maps to one reason code
        message = str(exc) if isinstance(exc, ValueError) else ""
        if isinstance(exc, json.JSONDecodeError) or _CODE.fullmatch(message) is None:
            code = exc.__class__.__name__
        else:
            code = message
        print(code, file=sys.stderr)
        return 2
    json.dump(payload, sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

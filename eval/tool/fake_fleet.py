"""Local stand-in for the fleet CLI. It searches the bank directory in EVAL_FLEET_BANK.

Token overlap is the simulated ranking. It is not the live service, and this
process does not open a socket.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from eval.tool.lexical import LexicalIndex

_ARM = {
    "memory": True,
    "bm25s": False,
    "qdrant": False,
    "multihop": False,
    "fusion": "fill",
    "weights": {},
    "rerank": False,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fake-fleet")
    sub = parser.add_subparsers(dest="command", required=True)
    recall = sub.add_parser("recall")
    recall.add_argument("query")
    recall.add_argument("--limit", type=int, default=10)
    search = sub.add_parser("search")
    search.add_argument("query")
    search.add_argument("--max-tokens", type=int, default=2000)
    args = parser.parse_args(argv)
    bank = os.environ.get("EVAL_FLEET_BANK", "")
    if not bank:
        _emit({"ok": False, "error": {"code": "invalid_argument", "message": "bank"}})
        return 1
    index = LexicalIndex(bank)
    channels = index.retrieve({"query": args.query}, _ARM)
    limit = args.limit if args.command == "recall" else 10
    hits = list(channels[0]["hits"])[:limit]
    if args.command == "recall":
        results = []
        for hit in hits:
            source = _source(hit["id"])
            results.append({"eval_id": hit["id"], "source": source, "key": f"{source}:{hit['id']}"})
    else:
        results = [{"id": hit["id"]} for hit in hits]
    _emit({"ok": True, "degraded": [], "results": results})
    return 0


def _source(eval_id: str) -> str:
    if eval_id.startswith("kh:"):
        return "notes"
    if eval_id.startswith("conv:"):
        return "conversations"
    return "memory"


def _emit(payload: dict) -> None:
    json.dump(payload, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")


if __name__ == "__main__":
    raise SystemExit(main())

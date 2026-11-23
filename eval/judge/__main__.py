"""Calibrate labels with the local rule judge. The network transport stays closed."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from eval.judge.calibrate import calibrate
from eval.scoring.score import score_remember

_TEMPORAL = frozenset({"stale", "conflict", "superseded"})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Calibrate eval-judge-v1")
    parser.add_argument("command", choices=("calibrate",))
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--packets", type=Path, required=True)
    parser.add_argument("--rate-card", type=Path, required=True)
    parser.add_argument("--split", default="dev")
    args = parser.parse_args(argv)
    try:
        if args.command != "calibrate":
            raise ValueError("command")
        labels = _jsonl(args.labels)
        packets = _jsonl(args.packets)
        rate_card = json.loads(args.rate_card.read_text(encoding="utf-8"))
        summary = calibrate(
            labels,
            packets,
            _rule_judge,
            rate_card=rate_card,
            split=args.split,
            emit=lambda line: print(line, file=sys.stderr),
        )
    except (OSError, ValueError, json.JSONDecodeError, KeyError) as exc:
        code = str(exc) if isinstance(exc, ValueError) and str(exc) else exc.__class__.__name__
        print(code, file=sys.stderr)
        return 2
    json.dump(summary, sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
    return 0


def _rule_judge(packet: dict) -> dict:
    if packet["category"] not in _TEMPORAL:
        return {
            "answered_new": False,
            "marked_old": False,
            "old_not_current": False,
            "remember_correct": False,
            "reason_code": "not_temporal",
        }
    question = {
        "category": packet["category"],
        "gt_memory": packet["gold"]["gt_memory"],
        "gt_notes": packet["gold"]["gt_notes"],
        "gt_conversations": packet["gold"]["gt_conversations"],
        "gt_old": packet["gold"]["gt_old"],
    }
    judged = score_remember(question, packet["hits"], k=int(packet["k"]))
    if judged["remember_correct"]:
        reason = "remember_correct"
    elif not judged["answered_new"]:
        reason = "new_missing"
    elif not judged["marked_old"]:
        reason = "old_absent"
    else:
        reason = "old_is_current"
    return {**judged, "reason_code": reason}


def _jsonl(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


if __name__ == "__main__":
    raise SystemExit(main())

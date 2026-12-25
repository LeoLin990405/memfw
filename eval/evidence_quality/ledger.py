"""Write one immutable-by-convention, synthetic response replay per directory."""

from __future__ import annotations

import argparse
import json
import random
import re
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from eval.evidence_quality.cases import load_fixture, load_replay
from eval.evidence_quality.metrics import score, summarize

BASELINE = "fdae74303091cd47f55791b9112d1ce98f8a7f00"


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, allow_nan=False, ensure_ascii=False) + "\n"


def write_run(
    output: Path,
    responses: dict[str, dict[str, Any]],
    *,
    seed: int,
    tier: str,
    arm: str,
    baseline_commit: str,
    k: int,
) -> None:
    """Replay a complete question-ID map; labels do not select a live backend."""
    questions, fingerprint = load_fixture()
    if responses.keys() != {q.id for q in questions}:
        raise ValueError("response IDs must exactly match qrels")
    if not re.fullmatch("[0-9a-f]{40}", baseline_commit) or not arm.strip() or not tier.strip():
        raise ValueError("run identity")
    random.Random(seed).shuffle(questions)
    items = [score(q, responses[q.id], k=k) for q in questions]
    manifest = {
        "schema": "note-section-v1",
        "mode": "offline_replay",
        "seed": seed,
        "tier": tier,
        "arm": arm,
        "baseline_commit": baseline_commit,
        "k": k,
        "fixture_sha256": fingerprint,
        "responses_sha256": sha256(_json(responses).encode()).hexdigest(),
    }
    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp)
        (stage / "items.jsonl").write_text("".join(map(_json, items)), encoding="utf-8")
        (stage / "summary.json").write_text(_json(summarize(items)), encoding="utf-8")
        (stage / "manifest.json").write_text(_json(manifest), encoding="utf-8")
        stage.rename(output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--k", type=int, default=2)
    args = parser.parse_args()
    write_run(
        args.output,
        load_replay(),
        seed=args.seed,
        tier="fixture",
        arm="scripted",
        baseline_commit=BASELINE,
        k=args.k,
    )


if __name__ == "__main__":
    main()

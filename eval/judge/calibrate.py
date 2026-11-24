"""Compare human labels with a judge. The summary stores no question text."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from eval.banks.split import split_of
from eval.judge.kappa import cohen_kappa
from eval.judge.schema import apply_model_judgement

PROMPT_VERSION = "minimax-judge-v1"
PROMPT_SHA256 = "a071dd6e10c41219376166c14e86d75084039e27779bad204318c3d21fb5ce40"
_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "minimax-judge-v1.txt"
_TEMPORAL = frozenset({"stale", "conflict", "superseded"})
_FIELDS = ("answered_new", "marked_old", "old_not_current", "remember_correct")
_OUTPUT_TOKENS_PER_ITEM = 80


def fit_prompt(labels: Sequence[Mapping[str, Any]], *, split: str) -> dict[str, Any]:
    """Confirm the prompt version on dev labels. Does not search for a new prompt."""

    if split != "dev":
        raise ValueError("split")
    n = sum(1 for row in labels if split_of(str(row["id"])) == "dev")
    return {"prompt": PROMPT_VERSION, "n": n}


def calibrate(
    labels: Sequence[Mapping[str, Any]],
    packets: Sequence[Mapping[str, Any]],
    judge: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    *,
    rate_card: Mapping[str, Any],
    split: str,
    emit: Callable[[str], None],
) -> dict[str, Any]:
    """Print a cost estimate, then score only the selected split."""

    if split not in {"dev", "held-out", "all"}:
        raise ValueError("split")
    _check_rate(rate_card)
    by_id = {str(packet["id"]): packet for packet in packets}
    chosen = [row for row in labels if _selected(str(row["id"]), split)]
    for row in chosen:
        _check_label(row)
    prompt = load_prompt()
    _emit_estimate(chosen, by_id, prompt, rate_card, emit)
    compared: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
    for row in chosen:
        if row["category"] not in _TEMPORAL:
            continue
        raw = judge(by_id[str(row["id"])])
        compared.append((row, apply_model_judgement(dict(raw))))
    return _report(compared)


def load_prompt() -> str:
    """Return the v1 prompt. A changed file with the same version is refused."""

    text = _PROMPT_PATH.read_text(encoding="utf-8")
    digest = hashlib.sha256(_PROMPT_PATH.read_bytes()).hexdigest()
    first = text.splitlines()[0] if text else ""
    if first != f"prompt-version: {PROMPT_VERSION}" or digest != PROMPT_SHA256:
        raise ValueError("prompt_version")
    return text


def _report(compared: list[tuple[Mapping[str, Any], Mapping[str, Any]]]) -> dict[str, Any]:
    human_bits = [int(row["remember_correct"]) for row, _judged in compared]
    judge_bits = [int(judged["remember_correct"]) for _row, judged in compared]
    disagreements = []
    by_category: dict[str, list[bool]] = {name: [] for name in ("stale", "conflict", "superseded")}
    for row, judged in compared:
        matched = row["remember_correct"] is judged["remember_correct"]
        by_category[str(row["category"])].append(matched)
        mismatches = sum(row[name] is not judged[name] for name in _FIELDS)
        if row["remember_correct"] is not judged["remember_correct"] or mismatches >= 1:
            disagreements.append(
                {
                    "human_remember": row["remember_correct"],
                    "id": row["id"],
                    "judge_remember": judged["remember_correct"],
                    "mismatches": mismatches,
                }
            )
    disagreements.sort(key=lambda item: (-item["mismatches"], str(item["id"])))
    rates = {
        name: sum(flags) / len(flags)
        for name, flags in by_category.items()
        if flags
    }
    report: dict[str, Any] = {
        "schema": "eval-judge-v1",
        "prompt": PROMPT_VERSION,
        "n": len(compared),
        "by_category": rates,
        "disagreements": disagreements,
    }
    kappa = cohen_kappa(human_bits, judge_bits)
    if kappa is not None:
        report["kappa"] = kappa
    return report


def _emit_estimate(
    chosen: Sequence[Mapping[str, Any]],
    by_id: Mapping[str, Mapping[str, Any]],
    prompt: str,
    rate_card: Mapping[str, Any],
    emit: Callable[[str], None],
) -> None:
    payload = prompt
    for row in chosen:
        payload += json.dumps(by_id[str(row["id"])], ensure_ascii=False, sort_keys=True)
    input_tokens = math.ceil(len(payload) / 4) if payload else 0
    output_tokens = _OUTPUT_TOKENS_PER_ITEM * len(chosen)
    usd = (
        input_tokens / 1_000_000 * float(rate_card["usd_per_million_input"])
        + output_tokens / 1_000_000 * float(rate_card["usd_per_million_output"])
    )
    emit(
        f"estimate items={len(chosen)} input_tokens={input_tokens} "
        f"output_tokens={output_tokens} usd={usd:.8f} prompt={PROMPT_VERSION}"
    )


def _check_label(row: Mapping[str, Any]) -> None:
    values = [row[name] for name in _FIELDS]
    if any(not isinstance(value, bool) for value in values):
        raise ValueError("label")
    expected = row["answered_new"] and row["marked_old"] and row["old_not_current"]
    if row["remember_correct"] is not expected:
        raise ValueError("label_inconsistent")


def _check_rate(rate_card: Mapping[str, Any]) -> None:
    if not isinstance(rate_card, Mapping):
        raise ValueError("rate_card")
    for key in ("usd_per_million_input", "usd_per_million_output"):
        value = rate_card.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError("rate_card")


def _selected(question_id: str, split: str) -> bool:
    return split == "all" or split_of(question_id) == split


__all__ = ["PROMPT_VERSION", "calibrate", "fit_prompt", "load_prompt"]

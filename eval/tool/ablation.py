"""Dev-only layer walk for the public ablation config.

Selection reads hit bits only after it has refused every split other than
``dev``. Adjacent plus/minus counts use ``exact_mcnemar`` from the tool.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from eval.tool.stats import exact_mcnemar

LAYER_ORDER = ("l0-memory", "l1-bm25s", "l2-qdrant", "l3-multihop", "l4-all")


def layer_pairs(bits: Mapping[str, Sequence[int | None]], *, split: str) -> list[dict[str, Any]]:
    """Plus/minus of each layer against the immediately previous layer."""

    if split != "dev":
        raise ValueError("split")
    rows: list[dict[str, Any]] = []
    for baseline, candidate in zip(LAYER_ORDER, LAYER_ORDER[1:], strict=False):
        plus, minus = _count(bits[candidate], bits[baseline])
        rows.append(
            {
                "baseline": baseline,
                "candidate": candidate,
                "plus": plus,
                "minus": minus,
                "p_exact": exact_mcnemar(plus, minus),
            }
        )
    return rows


def choose_combination(bits: Mapping[str, Sequence[int | None]], *, split: str) -> str:
    """Keep a later layer only when it beats the layer already chosen.

    A layer that does not strictly help is skipped. The next layer is still
    compared with the last layer that did help, so a flat step does not hide
    a later gain. The marginal table still records each adjacent step.
    """

    if split != "dev":
        raise ValueError("split")
    chosen = LAYER_ORDER[0]
    for candidate in LAYER_ORDER[1:]:
        plus, minus = _count(bits[candidate], bits[chosen])
        if plus > minus:
            chosen = candidate
    return chosen


def ablation_block(
    per_arm: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    split: str,
) -> dict[str, Any] | None:
    """Attach-or-skip. Non-dev splits return ``None`` before any hit is read."""

    if split != "dev":
        return None
    if not set(LAYER_ORDER) <= set(per_arm):
        return None
    bits = {name: [_bit(row) for row in per_arm[name]] for name in LAYER_ORDER}
    return {
        "chosen": choose_combination(bits, split=split),
        "layers": layer_pairs(bits, split=split),
    }


def _bit(row: Mapping[str, Any]) -> int | None:
    value = row["hit"]["overall"]
    if value is None:
        return None
    return int(value)


def _count(
    candidate: Sequence[int | None],
    baseline: Sequence[int | None],
) -> tuple[int, int]:
    plus = 0
    minus = 0
    for left, right in zip(candidate, baseline, strict=True):
        if left is None or right is None:
            continue
        if left == 1 and right == 0:
            plus += 1
        elif left == 0 and right == 1:
            minus += 1
    return plus, minus


__all__ = ["LAYER_ORDER", "ablation_block", "choose_combination", "layer_pairs"]

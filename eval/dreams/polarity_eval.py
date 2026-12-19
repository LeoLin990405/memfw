"""Polarity calibration for a SystemOne shadow log.

Nemotron's probability of "yes" and LemonDecider's
``P(true) + 0.5 * P(unknown)`` are different numbers. This module bins
them separately. It does not pool the two families, and it does not treat
a vendor confidence field as ``P(correct)``.

``zero_flip`` is the enablement gate: when the deterministic rule already
matches the gold polarity, a non-abstaining model must not change it.
A row with no gold polarity is not applicable and is not in the denominator.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

WILSON_Z = 1.959963984540054
POLARITIES = frozenset({"support", "contradict", "neutral"})
_NEMOTRON = frozenset({"nemotron"})
_LEMON = frozenset({"lemondecider", "lemon"})
_CONFIDENCE = {
    "nemotron": "P(yes)",
    "lemondecider": "P(true)+0.5*P(unknown)",
}


def wilson_interval(successes: int, n: int, *, z: float = WILSON_Z) -> tuple[float, float]:
    """Two-sided Wilson interval. The normal approximation is not used.

    The closed form is 0 or 1 at the edges. Float error can stop just inside,
    so those two cases are pinned.
    """

    if isinstance(successes, bool) or isinstance(n, bool) or isinstance(z, bool):
        raise ValueError("type")
    if not isinstance(z, (int, float)):
        raise ValueError("z")
    try:
        z = float(z)
    except OverflowError:
        raise ValueError("z") from None
    if not math.isfinite(z) or z <= 0.0:
        raise ValueError("z")
    if not isinstance(n, int) or n <= 0:
        raise ValueError("n")
    if not isinstance(successes, int) or not 0 <= successes <= n:
        raise ValueError("successes")
    try:
        phat = successes / n
        z2 = z * z
        denom = 1.0 + z2 / n
        center = (phat + z2 / (2.0 * n)) / denom
        margin = z * math.sqrt(phat * (1.0 - phat) / n + z2 / (4.0 * n * n)) / denom
    except OverflowError:
        raise ValueError("n") from None
    lower = max(0.0, center - margin)
    upper = min(1.0, center + margin)
    if successes == 0:
        lower = 0.0
    if successes == n:
        upper = 1.0
    return (lower, upper)


def decision_probability(family: str, probs: Mapping[str, Any]) -> float:
    """The probability this family actually reports, before any shared threshold.

    Nemotron: ``P(yes)``. An ``unknown`` mass on that row is not added.
    LemonDecider: ``P(true) + 0.5 * P(unknown)`` (``__unknown__`` counts as
    unknown). The two are never interchangeable.
    """

    name = _family(family)
    try:
        if name == "nemotron":
            return _unit(probs["yes"])
        unknown = probs["__unknown__"] if "__unknown__" in probs else probs.get("unknown", 0.0)
        return _unit(_unit(probs["true"]) + 0.5 * _unit(unknown))
    except KeyError as exc:
        raise ValueError("probability") from exc


def binned_ece(
    confidences: Sequence[float],
    outcomes: Sequence[bool],
    *,
    bins: int = 10,
) -> dict[str, Any]:
    """Equal-width expected calibration error on ``[0, 1]``.

    Bin ``i`` is ``[i/bins, (i+1)/bins)`` and the last bin includes 1.
    Empty input has ``ece`` ``None`` (nothing was calibrated).
    """

    if isinstance(bins, bool) or not isinstance(bins, int) or bins < 1:
        raise ValueError("bins")
    if len(confidences) != len(outcomes):
        raise ValueError("length")
    counts = [0 for _ in range(bins)]
    correct = [0 for _ in range(bins)]
    confidence_sum = [0.0 for _ in range(bins)]
    for confidence, outcome in zip(confidences, outcomes, strict=True):
        if not isinstance(outcome, bool):
            raise ValueError("outcome")
        number = _unit(confidence)
        index = min(bins - 1, int(number * bins))
        if number == 1.0:
            index = bins - 1
        counts[index] += 1
        correct[index] += int(outcome)
        confidence_sum[index] += number
    total = sum(counts)
    ece = 0.0
    rows: list[dict[str, Any]] = []
    for index in range(bins):
        count = counts[index]
        if count == 0:
            accuracy = None
            mean_confidence = None
            gap = 0.0
        else:
            accuracy = correct[index] / count
            mean_confidence = confidence_sum[index] / count
            gap = abs(accuracy - mean_confidence)
            ece += gap * count / total
        rows.append(
            {
                "bin": index,
                "lo": index / bins,
                "hi": (index + 1) / bins,
                "n": count,
                "accuracy": accuracy,
                "mean_confidence": mean_confidence,
                "gap": gap,
            }
        )
    return {"ece": None if total == 0 else ece, "n": total, "bins": rows}


def calibrate(
    rows: Sequence[Mapping[str, Any]],
    *,
    split: str = "dev",
    bins: int = 10,
) -> dict[str, Any]:
    """Fit binned ECE on ``dev`` rows only, one block per model family.

    ``split`` other than ``dev`` is refused: held-out is not a fitting set.
    A row whose own ``split`` is not ``dev`` is skipped, not pooled in.
    """

    if split != "dev":
        raise ValueError("split")
    grouped: dict[str, list[tuple[float, bool]]] = {}
    for row in rows:
        if row.get("split", "dev") != "dev":
            continue
        family = _family(str(row["family"]))
        if not isinstance(row.get("correct"), bool):
            raise ValueError("correct")
        probs = row.get("probs")
        if not isinstance(probs, Mapping):
            raise ValueError("probs")
        grouped.setdefault(family, []).append(
            (decision_probability(family, probs), row["correct"])
        )
    families: dict[str, Any] = {}
    for family in sorted(grouped):
        pairs = grouped[family]
        block = binned_ece(
            [item[0] for item in pairs],
            [item[1] for item in pairs],
            bins=bins,
        )
        block["confidence"] = _CONFIDENCE[family]
        families[family] = block
    return {"split": "dev", "families": families}


def zero_flip(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Fail when a model changes a polarity the rules already got right.

    Gold that is missing or not one of the three polarities is not
    applicable. An abstention keeps the rule, so it is not a flip.
    ``support_to_contradict`` counts the case the shadow gate forbids:
    rule and gold are ``support`` and the model says ``contradict``.
    """

    flips: list[str] = []
    support_to_contradict: list[str] = []
    applicable = 0
    protected = 0
    for index, row in enumerate(rows):
        gold = row.get("gold")
        if gold not in POLARITIES:
            continue
        applicable += 1
        if row.get("rule") != gold:
            continue
        protected += 1
        if row.get("abstained") is True:
            continue
        if row.get("model") == gold:
            continue
        item_id = row.get("id")
        label = str(item_id) if isinstance(item_id, str) and item_id else str(index)
        flips.append(label)
        if gold == "support" and row.get("model") == "contradict":
            support_to_contradict.append(label)
    return {
        "gate": "zero_flip",
        "applicable": applicable,
        "protected": protected,
        "flips": flips,
        "support_to_contradict": support_to_contradict,
        "pass": not flips,
    }


def _family(name: str) -> str:
    key = name.strip().lower().replace("-", "").replace("_", "")
    if key in _NEMOTRON:
        return "nemotron"
    if key in _LEMON:
        return "lemondecider"
    raise ValueError("family")


def _unit(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("probability")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError("probability") from None
    if not math.isfinite(number) or number < 0.0 or number > 1.0:
        raise ValueError("probability")
    return number


__all__ = [
    "WILSON_Z",
    "binned_ece",
    "calibrate",
    "decision_probability",
    "wilson_interval",
    "zero_flip",
]

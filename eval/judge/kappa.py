"""Cohen's kappa for binary remember-correct labels."""

from __future__ import annotations

from collections.abc import Sequence


def cohen_kappa(human: Sequence[int], judge: Sequence[int]) -> float | None:
    """Return kappa, or None when there are no comparable items.

    A bool is rejected. When both raters always agree and use one class,
    kappa is 1.
    """

    if len(human) != len(judge):
        raise ValueError("length")
    if not human:
        return None
    for value in (*human, *judge):
        if isinstance(value, bool) or value not in (0, 1):
            raise ValueError("label")
    both_true = human_only = judge_only = both_false = 0
    for left, right in zip(human, judge, strict=True):
        if left == 1 and right == 1:
            both_true += 1
        elif left == 1 and right == 0:
            human_only += 1
        elif left == 0 and right == 1:
            judge_only += 1
        else:
            both_false += 1
    n = both_true + human_only + judge_only + both_false
    observed = (both_true + both_false) / n
    human_yes = both_true + human_only
    judge_yes = both_true + judge_only
    human_no = judge_only + both_false
    judge_no = human_only + both_false
    expected = (human_yes / n) * (judge_yes / n) + (human_no / n) * (judge_no / n)
    if observed == 1.0 and expected == 1.0:
        return 1.0
    return (observed - expected) / (1.0 - expected)


__all__ = ["cohen_kappa"]

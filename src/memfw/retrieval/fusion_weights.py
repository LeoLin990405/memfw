"""Per-source fusion weights. Defaults match unweighted RRF.

``fit_weights`` refuses every split except ``dev``. If ``ranx`` cannot be
imported, the defaults stay and the reason is ``ranx_unavailable``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

TIERS = ("fast", "balanced", "accurate")


def weights_for(tier: str, sources: Sequence[str]) -> dict[str, float]:
    if tier not in TIERS:
        raise ValueError("tier")
    return {str(name): 1.0 for name in sources}


def fit_weights(judgments: Mapping[str, object], *, split: str) -> dict[str, object]:
    """Fit on the dev split only. A missing ``ranx`` does not change the weights."""

    del judgments
    if split != "dev":
        raise ValueError("split")
    sources = ("fts", "conversations")
    baseline = weights_for("fast", sources)
    try:
        import ranx  # noqa: F401
    except Exception:
        return {"weights": baseline, "reason": "ranx_unavailable", "split": "dev"}
    return {"weights": baseline, "reason": "ranx_unused", "split": "dev"}

"""Per-source fusion weights. Defaults match unweighted RRF.

``fit_weights`` refuses every split except ``dev``. If ``ranx`` cannot be
imported, the defaults stay and the reason is ``ranx_unavailable``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from memfw.fallback import forced

TIERS = ("fast", "balanced", "accurate")


def weights_for(tier: str, sources: Sequence[str]) -> dict[str, float]:
    if tier not in TIERS:
        raise ValueError("tier")
    return {str(name): 1.0 for name in sources}


def fit_weights(judgments: Mapping[str, object], *, split: str) -> dict[str, object]:
    """Fit on the dev split only. A missing ``ranx`` does not change the weights.

    ``judgments`` may carry ``qrels`` and ``runs`` for ``ranx.optimize_fusion``.
    Empty judgments leave the defaults. Held-out rows are not accepted.
    """

    if split != "dev":
        raise ValueError("split")
    baseline = weights_for("fast", ("fts", "conversations"))
    if forced("ranx"):
        return {"weights": baseline, "reason": "fallback_forced", "split": "dev"}
    try:
        from ranx import Qrels, Run, optimize_fusion
    except Exception:
        return {"weights": baseline, "reason": "ranx_unavailable", "split": "dev"}
    qrels = judgments.get("qrels") if isinstance(judgments, Mapping) else None
    runs = judgments.get("runs") if isinstance(judgments, Mapping) else None
    if not isinstance(qrels, Mapping) or not qrels or not isinstance(runs, Mapping) or not runs:
        return {"weights": baseline, "reason": "ranx_unused", "split": "dev"}
    fitted = optimize_fusion(
        Qrels(dict(qrels)),
        [Run(dict(run), name=str(name)) for name, run in runs.items()],
        method="wsum",
        metric="ndcg",
    )
    raw = fitted["weights"] if isinstance(fitted, Mapping) else fitted
    names = [str(name) for name in runs]
    weights = {name: float(value) for name, value in zip(names, raw, strict=True)}
    return {"weights": weights, "reason": "ranx", "split": "dev"}

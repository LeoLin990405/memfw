"""Arm configuration and per-question rotation."""

from __future__ import annotations

import re
from math import isfinite
from typing import Any

from eval.tool.rerank import validate_rerank_config

_NAME = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
_CHANNELS = ("memory", "bm25s", "qdrant")
_FUSIONS = ("fill", "rrf")
_FLEET = ("recall", "search")
# How a kernel arm hands the question to the recall kernel. ``raw`` is the
# question text as a real caller sends it. ``quoted_and_tokens`` is the old
# shape: every ASCII token quoted, joined with an implicit AND. ``or_tokens``
# is a tool-side shape outside the spec: the same quoted tokens joined with OR
# for the FTS source, ranked by FTS. It is only used when an arm names it.
QUERY_SHAPES = ("raw", "quoted_and_tokens", "or_tokens")


def rotate(names: list[str], index: int) -> list[str]:
    """Rotate a configured arm order left by ``index % len(names)``."""

    if not names:
        return []
    shift = index % len(names)
    return names[shift:] + names[:shift]


def validate_arm(arm: dict[str, Any]) -> dict[str, Any]:
    """Return a normalised arm or raise ``ValueError`` with a reason code."""

    # Any query_shape outside QUERY_SHAPES is invalid_query_shape on every arm,
    # fleet arms included, and before any other check (eval-tool-v1 section 2, A219-9).
    shape = arm.get("query_shape")
    if "query_shape" in arm and (not isinstance(shape, str) or shape not in QUERY_SHAPES):
        raise ValueError("invalid_query_shape")
    name = arm.get("name")
    if not isinstance(name, str) or _NAME.fullmatch(name) is None:
        raise ValueError("invalid_arm")
    flags = {}
    for channel in _CHANNELS:
        if not isinstance(arm.get(channel), bool):
            raise ValueError("invalid_arm")
        flags[channel] = arm[channel]
    fleet = arm.get("fleet")
    if fleet is not None and fleet not in _FLEET:
        raise ValueError("invalid_arm")
    if fleet:
        if any(flags.values()) or arm.get("multihop") or "query_shape" in arm:
            raise ValueError("invalid_arm")
    elif not any(flags.values()):
        raise ValueError("invalid_arm")
    fusion = arm.get("fusion")
    if fusion not in _FUSIONS:
        raise ValueError("invalid_fusion")
    rerank = arm.get("rerank", False)
    if not isinstance(rerank, bool):
        raise ValueError("invalid_arm")
    arm = {**arm, "rerank": rerank}
    rerank_backend = None
    if rerank:
        if "rerank_backend" not in arm:
            raise ValueError("rerank_config_missing")
        rerank_backend = validate_rerank_config(arm["rerank_backend"])
        if arm.get("memory_floor") is not None:
            # A rerank reorders the head and would push reserved memory slots
            # out of the top k, so the floor would no longer hold.
            raise ValueError("rerank_floor")
    elif "rerank_backend" in arm:
        raise ValueError("rerank_config_unused")
    raw_weights = arm.get("weights", {})
    if not isinstance(raw_weights, dict):
        raise ValueError("invalid_weight")
    weights: dict[str, float] = {}
    for key, value in raw_weights.items():
        if key not in _CHANNELS or isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("invalid_weight")
        try:
            weight = float(value)
        except OverflowError:
            raise ValueError("invalid_weight") from None
        if not isfinite(weight) or weight < 0:
            raise ValueError("invalid_weight")
        weights[key] = weight
    floor = arm.get("memory_floor")
    if floor is not None and (isinstance(floor, bool) or not isinstance(floor, int) or floor < 0):
        raise ValueError("invalid_floor")
    normalised = {
        "name": name,
        "memory": flags["memory"],
        "bm25s": flags["bm25s"],
        "qdrant": flags["qdrant"],
        "multihop": bool(arm.get("multihop")),
        "fusion": fusion,
        "weights": weights,
        "rerank": arm["rerank"],
    }
    if rerank_backend is not None:
        normalised["rerank_backend"] = rerank_backend
    if floor is not None:
        normalised["memory_floor"] = floor
    if fleet:
        normalised["fleet"] = fleet
    if "query_shape" in arm:
        normalised["query_shape"] = shape
    return normalised


__all__ = ["QUERY_SHAPES", "rotate", "validate_arm"]

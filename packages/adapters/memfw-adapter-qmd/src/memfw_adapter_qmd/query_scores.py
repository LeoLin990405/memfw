"""Read per-step scores from one QMD query row. Missing numbers stay missing.

The pin is the version this adapter was checked against. A newer server is a
separate change and is not assumed to be running.
"""

from __future__ import annotations

from collections.abc import Mapping

QMD_VERSION_PIN = "2.5.3"
STEP_KEYS = ("bm25", "vector", "rrf", "rerank")


def step_scores(row: Mapping[str, object]) -> dict[str, object]:
    """Return the four step scores and the names that were absent."""

    nested = row.get("scores")
    source: Mapping[str, object]
    if isinstance(nested, Mapping):
        source = nested
    else:
        source = row
    values: dict[str, object] = {}
    absent: list[str] = []
    for key in STEP_KEYS:
        raw = source.get(key)
        if isinstance(raw, bool) or not isinstance(raw, int | float):
            values[key] = None
            absent.append(key)
        else:
            values[key] = raw
    values["absent"] = tuple(absent)
    return values

"""Read-time, report-only placement over current catalog objects and links."""

from __future__ import annotations

import os
import sqlite3
from typing import Final

_SWITCH: Final = "MEMFW_CATALOG_PLACEMENT"
_DEGREE_ENV: Final = "MEMFW_CATALOG_PLACEMENT_EXPLAINS_DEGREE"
_TARGETS_ENV: Final = "MEMFW_CATALOG_PLACEMENT_EXPLAINS_TARGETS"
_DEFAULT_THRESHOLD: Final = 3
_CATALOG_RELATIONS: Final = frozenset({"cites", "promoted_from", "answered_by"})
_EXPLAINS_TARGET_KINDS: Final = frozenset({"memory", "note"})

__all__ = ["placement_enabled", "placement_summary"]


def placement_enabled() -> bool:
    """Whether direct catalog reports should include the derived summary."""

    return os.environ.get(_SWITCH) == "1"


def _threshold(name: str) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return _DEFAULT_THRESHOLD
    if not raw.isascii() or not raw.isdecimal():
        raise ValueError("placement_config")
    try:
        value = int(raw)
    except ValueError:
        raise ValueError("placement_config") from None
    if value <= 0:
        raise ValueError("placement_config")
    return value


def _empty_summary(degree: int, targets: int) -> dict[str, object]:
    return {
        "schema": "catalog-placement/1",
        "origin": "authored",
        "thresholds": {"explains_degree": degree, "explains_targets": targets},
        "total": 0,
        "counts": {
            "catalog": 0,
            "metacognitive": 0,
            "ordinary": 0,
            "unclassified": 0,
        },
    }


def placement_summary(connection: sqlite3.Connection | None) -> dict[str, object]:
    """Classify active memory records without writing to the catalog."""

    degree_threshold = _threshold(_DEGREE_ENV)
    target_threshold = _threshold(_TARGETS_ENV)
    summary = _empty_summary(degree_threshold, target_threshold)
    if connection is None:
        return summary

    memory_refs = [
        str(row[0])
        for row in connection.execute(
            """
            SELECT ref FROM objects
            WHERE kind = 'memory'
              AND NOT EXISTS (SELECT 1 FROM tombstones WHERE tombstones.ref = objects.ref)
            ORDER BY ref
            """
        )
    ]
    outgoing: dict[str, list[tuple[str, str, str]]] = {ref: [] for ref in memory_refs}
    rows = connection.execute(
        """
        SELECT links.src, links.relation, links.dst, links.dst_kind
        FROM links
        JOIN objects ON objects.ref = links.src
        WHERE objects.kind = 'memory'
          AND links.origin = 'authored'
          AND links.src <> links.dst
          AND NOT EXISTS (SELECT 1 FROM tombstones WHERE tombstones.ref = objects.ref)
        ORDER BY links.src, links.relation, links.dst
        """
    )
    for src, relation, dst, dst_kind in rows:
        outgoing[str(src)].append((str(relation), str(dst), str(dst_kind)))

    counts = summary["counts"]
    assert isinstance(counts, dict)
    for ref in memory_refs:
        links = outgoing[ref]
        if any(
            relation in _CATALOG_RELATIONS and dst_kind == "note"
            for relation, _, dst_kind in links
        ):
            category = "catalog"
        else:
            explains = [
                dst
                for relation, dst, dst_kind in links
                if relation == "explains" and dst_kind in _EXPLAINS_TARGET_KINDS
            ]
            if (
                len(explains) >= degree_threshold
                and len(set(explains)) >= target_threshold
            ):
                category = "metacognitive"
            elif not links:
                category = "ordinary"
            else:
                category = "unclassified"
        counts[category] += 1
    summary["total"] = len(memory_refs)
    return summary

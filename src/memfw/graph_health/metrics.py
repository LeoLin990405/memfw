"""Pure graph-health metrics computation (stdlib only, no I/O)."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

SCHEMA: Final[str] = "memfw-graph-health/1"
DEGREE_BINS: Final[tuple[str, ...]] = ("0", "1", "2", "3-4", "5-8", "9-16", "17-32", "33+")
OBSERVATIONAL_NOTE: Final[str] = "observation only, not an optimization target"
NONE_TYPE: Final[str] = "(none)"
EXIT_OK: Final[int] = 0
EXIT_UNAVAILABLE: Final[int] = 4

__all__ = [
    "DEGREE_BINS",
    "EXIT_OK",
    "EXIT_UNAVAILABLE",
    "NONE_TYPE",
    "OBSERVATIONAL_NOTE",
    "SCHEMA",
    "MemoryNode",
    "ProjectionStatus",
    "build_health_report",
    "compute_graph_metrics",
    "compute_observational",
    "compute_type_coverage",
    "connected_components",
    "degree_histogram",
    "degree_summary",
    "nearest_rank_percentile",
]


@dataclass(frozen=True, slots=True)
class MemoryNode:
    """A visible, non-stub memory node within the active call scope."""

    id: str
    memory_type: str | None = None
    explicit_null_type: bool = False


@dataclass(frozen=True, slots=True)
class ProjectionStatus:
    """Read-only availability and freshness status of a graph projection."""

    status: Literal["ok", "stale", "unavailable"]
    projected_at: str | None = None
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "projected_at": self.projected_at,
            "reason": self.reason,
        }


def nearest_rank_percentile(sorted_values: Sequence[int], q: float) -> int | None:
    """Compute the nearest-rank q-th percentile over an ascending sequence."""
    if not sorted_values:
        return None
    idx = max(0, min(len(sorted_values) - 1, math.ceil(q * len(sorted_values)) - 1))
    return sorted_values[idx]


def _degree_bin(value: int) -> str:
    if value <= 0:
        return "0"
    if value == 1:
        return "1"
    if value == 2:
        return "2"
    if value <= 4:
        return "3-4"
    if value <= 8:
        return "5-8"
    if value <= 16:
        return "9-16"
    if value <= 32:
        return "17-32"
    return "33+"


def degree_histogram(values: Iterable[int]) -> dict[str, int]:
    """Bucket non-negative degrees into the fixed 8-bin histogram."""
    hist: dict[str, int] = {bin_label: 0 for bin_label in DEGREE_BINS}
    for value in values:
        hist[_degree_bin(value)] += 1
    return hist


def degree_summary(values: Sequence[int]) -> dict[str, Any]:
    """Summarize a degree distribution with percentiles, max, and histogram."""
    ordered = sorted(values)
    return {
        "p50": nearest_rank_percentile(ordered, 0.50),
        "p90": nearest_rank_percentile(ordered, 0.90),
        "p99": nearest_rank_percentile(ordered, 0.99),
        "max": ordered[-1] if ordered else None,
        "histogram": degree_histogram(ordered),
    }


def connected_components(
    node_ids: Sequence[str],
    directed_edges: Iterable[tuple[str, str]],
) -> dict[str, Any]:
    """Compute undirected weak connected components using union-find."""
    parent: dict[str, str] = {}
    size: dict[str, int] = {}
    for nid in node_ids:
        if nid not in parent:
            parent[nid] = nid
            size[nid] = 1

    n = len(parent)
    if n == 0:
        return {"count": 0, "largest": 0, "largest_ratio": None}

    def find(node: str) -> str:
        root = node
        while parent[root] != root:
            root = parent[root]
        curr = node
        while parent[curr] != root:
            nxt = parent[curr]
            parent[curr] = root
            curr = nxt
        return root

    for src, dst in directed_edges:
        if src == dst or src not in parent or dst not in parent:
            continue
        root_a = find(src)
        root_b = find(dst)
        if root_a == root_b:
            continue
        if size[root_a] < size[root_b]:
            root_a, root_b = root_b, root_a
        parent[root_b] = root_a
        size[root_a] += size[root_b]

    component_sizes: dict[str, int] = {}
    for nid in parent:
        root = find(nid)
        component_sizes[root] = component_sizes.get(root, 0) + 1

    count = len(component_sizes)
    largest = max(component_sizes.values())
    return {
        "count": count,
        "largest": largest,
        "largest_ratio": round(largest / n, 6),
    }


def compute_type_coverage(
    nodes: Sequence[MemoryNode],
    degree_by_id: Mapping[str, int],
) -> list[dict[str, Any]]:
    """Compute per-type node counts and fraction with total degree >= 1."""
    if not nodes:
        return []

    seen: set[str] = set()
    totals: dict[tuple[str | None, bool], int] = {}
    with_edges: dict[tuple[str | None, bool], int] = {}
    for node in nodes:
        if node.id in seen:
            continue
        seen.add(node.id)
        missing = node.memory_type is None and not node.explicit_null_type
        # A literal "(none)" has the same output label as the missing bucket.
        bucket = (NONE_TYPE if missing else node.memory_type, missing)
        totals[bucket] = totals.get(bucket, 0) + 1
        with_edges.setdefault(bucket, 0)
        if degree_by_id.get(node.id, 0) >= 1:
            with_edges[bucket] += 1

    # Sort JSON null first and use missing-before-literal to break equal labels.
    return [
        {
            "type": bucket[0],
            "nodes": totals[bucket],
            "with_edges": with_edges[bucket],
            "ratio": round(with_edges[bucket] / totals[bucket], 6),
        }
        for bucket in sorted(totals, key=lambda key: (key[0] is not None, key[0] or "", not key[1]))
    ]


def compute_observational(total_degrees: Sequence[int]) -> dict[str, Any]:
    """Compute observational normalized degree entropy I and 4*I*(1-I)."""
    n = len(total_degrees)
    if n == 0:
        return {
            "note": OBSERVATIONAL_NOTE,
            "degree_entropy_I": None,
            "complexity_4I1mI": None,
        }

    counts: dict[int, int] = {}
    for deg in total_degrees:
        counts[deg] = counts.get(deg, 0) + 1

    k = len(counts)
    if k <= 1:
        return {
            "note": OBSERVATIONAL_NOTE,
            "degree_entropy_I": 0.0,
            "complexity_4I1mI": 0.0,
        }

    entropy_h = -sum((count / n) * math.log(count / n) for count in counts.values())
    entropy_i = min(1.0, max(0.0, entropy_h / math.log(k)))
    complexity = max(0.0, 4.0 * entropy_i * (1.0 - entropy_i))
    return {
        "note": OBSERVATIONAL_NOTE,
        "degree_entropy_I": round(entropy_i, 4) + 0.0,
        "complexity_4I1mI": round(complexity, 4) + 0.0,
    }


def _dedupe_nodes(nodes: Sequence[MemoryNode]) -> tuple[list[str], list[MemoryNode], set[str]]:
    by_id: dict[str, MemoryNode] = {}
    for node in nodes:
        if node.id not in by_id:
            by_id[node.id] = node
    ordered_ids = sorted(by_id)
    unique_nodes = [by_id[nid] for nid in ordered_ids]
    return ordered_ids, unique_nodes, set(ordered_ids)


def _filter_edges(
    edges: Iterable[tuple[str, str]] | None,
    node_set: set[str],
) -> set[tuple[str, str]]:
    if edges is None:
        return set()
    return {
        (src, dst)
        for src, dst in edges
        if src in node_set and dst in node_set and src != dst
    }


def compute_graph_metrics(
    nodes: Sequence[MemoryNode],
    edges: Iterable[tuple[str, str]],
    *,
    top: int = 10,
) -> dict[str, Any]:
    """Compute full health metrics for a single directed memory graph."""
    if top < 1:
        raise ValueError("top must be >= 1")
    ordered_ids, unique_nodes, node_set = _dedupe_nodes(nodes)
    filtered_edges = _filter_edges(edges, node_set)

    in_deg: dict[str, int] = {nid: 0 for nid in ordered_ids}
    out_deg: dict[str, int] = {nid: 0 for nid in ordered_ids}
    for src, dst in filtered_edges:
        out_deg[src] += 1
        in_deg[dst] += 1
    total_deg: dict[str, int] = {nid: in_deg[nid] + out_deg[nid] for nid in ordered_ids}

    n = len(ordered_ids)
    iso = sum(1 for deg in total_deg.values() if deg == 0)
    isolated = {
        "count": iso,
        "ratio": round(iso / n, 6) if n > 0 else None,
    }
    top_in_degree = [
        {"id": nid, "in_degree": deg}
        for nid, deg in sorted(
            ((nid, deg) for nid, deg in in_deg.items() if deg >= 1),
            key=lambda item: (-item[1], item[0]),
        )[:top]
    ]

    return {
        "nodes": n,
        "edges": len(filtered_edges),
        "isolated": isolated,
        "in_degree": degree_summary(list(in_deg.values())),
        "out_degree": degree_summary(list(out_deg.values())),
        "top_in_degree": top_in_degree,
        "components": connected_components(ordered_ids, filtered_edges),
        "type_coverage": compute_type_coverage(unique_nodes, total_deg),
    }


def _total_degrees_for_edges(
    ordered_ids: Sequence[str],
    filtered_edges: set[tuple[str, str]],
) -> list[int]:
    deg: dict[str, int] = {nid: 0 for nid in ordered_ids}
    for src, dst in filtered_edges:
        deg[src] += 1
        deg[dst] += 1
    return [deg[nid] for nid in ordered_ids]


def build_health_report(
    *,
    tenant: str,
    clearance: frozenset[str] | None,
    nodes: Sequence[MemoryNode],
    related_status: ProjectionStatus,
    related_edges: Iterable[tuple[str, str]] | None,
    typed_status: ProjectionStatus,
    typed_edges: Iterable[tuple[str, str]] | None,
    top: int = 10,
) -> tuple[int, dict[str, Any]]:
    """Assemble the complete graph-health JSON payload and exit code."""
    if top < 1:
        raise ValueError("top must be >= 1")
    if related_status.status == "unavailable" and typed_status.status == "unavailable":
        if (
            related_status.reason == "related_projection_missing"
            and typed_status.reason == "typed_projection_missing"
        ):
            reason = "graph_projections_missing"
        else:
            reason = "graph_projections_unreadable"
        return EXIT_UNAVAILABLE, {"status": "unavailable", "reason": reason}

    ordered_ids, unique_nodes, node_set = _dedupe_nodes(nodes)

    if related_status.status != "unavailable":
        related_edge_set = _filter_edges(related_edges, node_set)
        related_metrics: dict[str, Any] | None = compute_graph_metrics(
            unique_nodes,
            related_edge_set,
            top=top,
        )
    else:
        related_edge_set = set()
        related_metrics = None

    if typed_status.status != "unavailable":
        typed_edge_set = _filter_edges(typed_edges, node_set)
        typed_metrics: dict[str, Any] | None = compute_graph_metrics(
            unique_nodes,
            typed_edge_set,
            top=top,
        )
    else:
        typed_edge_set = set()
        typed_metrics = None

    merged_edge_set = related_edge_set | typed_edge_set
    merged_metrics = compute_graph_metrics(unique_nodes, merged_edge_set, top=top)
    observational = compute_observational(_total_degrees_for_edges(ordered_ids, merged_edge_set))

    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "scope": {
            "tenant": tenant,
            "clearance": sorted(clearance) if clearance is not None else None,
        },
        "projections": {
            "related": related_status.as_dict(),
            "typed": typed_status.as_dict(),
        },
        "graphs": {
            "related": related_metrics,
            "typed": typed_metrics,
            "merged": merged_metrics,
        },
        "observational": observational,
    }
    return EXIT_OK, payload

"""Unit tests for pure graph-health metrics computation."""

from __future__ import annotations

import pytest

from memfw.graph_health import (
    DEGREE_BINS,
    EXIT_OK,
    EXIT_UNAVAILABLE,
    NONE_TYPE,
    OBSERVATIONAL_NOTE,
    SCHEMA,
    MemoryNode,
    ProjectionStatus,
    build_health_report,
    compute_graph_metrics,
    compute_observational,
    compute_type_coverage,
    connected_components,
    degree_histogram,
    degree_summary,
    nearest_rank_percentile,
)


def _spec_nodes() -> list[MemoryNode]:
    return [
        MemoryNode(id="m-a", memory_type="lesson"),
        MemoryNode(id="m-b", memory_type="lesson"),
        MemoryNode(id="m-c", memory_type=None),
        MemoryNode(id="m-d", memory_type=None),
        MemoryNode(id="m-e", memory_type=None),
        MemoryNode(id="m-f", memory_type=None),
    ]


def _spec_edges() -> list[tuple[str, str]]:
    return [
        ("m-a", "m-b"),
        ("m-a", "m-c"),
        ("m-b", "m-c"),
        ("m-d", "m-e"),
    ]


def test_known_answer_synthetic_graph() -> None:
    nodes = _spec_nodes()
    edges = _spec_edges()

    metrics = compute_graph_metrics(nodes, edges, top=10)
    assert metrics["nodes"] == 6
    assert metrics["edges"] == 4
    assert metrics["isolated"] == {"count": 1, "ratio": 0.166667}

    expected_deg = {
        "p50": 0,
        "p90": 2,
        "p99": 2,
        "max": 2,
        "histogram": {
            "0": 3,
            "1": 2,
            "2": 1,
            "3-4": 0,
            "5-8": 0,
            "9-16": 0,
            "17-32": 0,
            "33+": 0,
        },
    }
    assert metrics["in_degree"] == expected_deg
    assert metrics["out_degree"] == expected_deg
    assert list(metrics["in_degree"]["histogram"].keys()) == list(DEGREE_BINS)
    assert list(metrics["out_degree"]["histogram"].keys()) == list(DEGREE_BINS)

    assert metrics["top_in_degree"] == [
        {"id": "m-c", "in_degree": 2},
        {"id": "m-b", "in_degree": 1},
        {"id": "m-e", "in_degree": 1},
    ]
    assert metrics["components"] == {"count": 3, "largest": 3, "largest_ratio": 0.5}
    assert metrics["type_coverage"] == [
        {"type": NONE_TYPE, "nodes": 4, "with_edges": 3, "ratio": 0.75},
        {"type": "lesson", "nodes": 2, "with_edges": 2, "ratio": 1.0},
    ]

    exit_code, report = build_health_report(
        tenant="",
        clearance=None,
        nodes=nodes,
        related_status=ProjectionStatus(status="ok", projected_at="2026-01-01T00:00:00Z"),
        related_edges=[],
        typed_status=ProjectionStatus(status="ok", projected_at="2026-01-01T00:00:00Z"),
        typed_edges=edges,
        top=10,
    )
    assert exit_code == EXIT_OK
    assert report["schema"] == SCHEMA
    assert report["scope"] == {"tenant": "", "clearance": None}
    assert report["graphs"]["merged"] == metrics
    assert report["observational"] == {
        "note": OBSERVATIONAL_NOTE,
        "degree_entropy_I": 0.9206,
        "complexity_4I1mI": 0.2923,
    }


def test_duplicate_edges_self_loops_and_out_of_scope_edges_ignored() -> None:
    nodes = _spec_nodes()
    edges = [
        *_spec_edges(),
        # Duplicate directed edges
        ("m-a", "m-b"),
        ("m-a", "m-b"),
        ("m-b", "m-c"),
        # Self-loops
        ("m-a", "m-a"),
        ("m-f", "m-f"),
        # Out-of-scope endpoints
        ("m-outside", "m-a"),
        ("m-f", "m-outside"),
        ("m-ghost-1", "m-ghost-2"),
    ]
    metrics = compute_graph_metrics(nodes, edges, top=10)
    assert metrics["nodes"] == 6
    assert metrics["edges"] == 4
    assert metrics["isolated"] == {"count": 1, "ratio": 0.166667}
    assert metrics["top_in_degree"] == [
        {"id": "m-c", "in_degree": 2},
        {"id": "m-b", "in_degree": 1},
        {"id": "m-e", "in_degree": 1},
    ]
    assert metrics["components"] == {"count": 3, "largest": 3, "largest_ratio": 0.5}


def test_top_in_degree_tie_breaking_exclusion_and_truncation() -> None:
    nodes = [MemoryNode(id="m-hub"), MemoryNode(id="m-x"), MemoryNode(id="m-zero")]
    edges: list[tuple[str, str]] = []
    for i in range(12):
        nid = f"m-src-{i:02d}"
        nodes.append(MemoryNode(id=nid))
        edges.append((nid, "m-hub"))
    for i in range(3):
        edges.append((f"m-src-{i:02d}", "m-x"))

    full = compute_graph_metrics(nodes, edges, top=10)
    assert full["top_in_degree"] == [
        {"id": "m-hub", "in_degree": 12},
        {"id": "m-x", "in_degree": 3},
    ]
    assert all(item["id"] != "m-zero" for item in full["top_in_degree"])

    truncated = compute_graph_metrics(nodes, edges, top=1)
    assert truncated["top_in_degree"] == [{"id": "m-hub", "in_degree": 12}]

    # Tie-breaking: descending in_degree, then ascending id
    tie_nodes = [MemoryNode(id=f"m-{c}") for c in ("src", "z", "a", "m")]
    tie_edges = [("m-src", "m-z"), ("m-src", "m-a"), ("m-src", "m-m")]
    tie_metrics = compute_graph_metrics(tie_nodes, tie_edges, top=2)
    assert tie_metrics["top_in_degree"] == [
        {"id": "m-a", "in_degree": 1},
        {"id": "m-m", "in_degree": 1},
    ]


def test_degree_histogram_all_bins_and_boundaries() -> None:
    empty_hist = degree_histogram([])
    assert list(empty_hist.keys()) == list(DEGREE_BINS)
    assert all(count == 0 for count in empty_hist.values())

    values = [0, 1, 2, 3, 4, 5, 8, 9, 16, 17, 32, 33, 100]
    hist = degree_histogram(values)
    assert list(hist.keys()) == list(DEGREE_BINS)
    assert hist == {
        "0": 1,
        "1": 1,
        "2": 1,
        "3-4": 2,
        "5-8": 2,
        "9-16": 2,
        "17-32": 2,
        "33+": 2,
    }


def test_nearest_rank_percentile_and_degree_summary() -> None:
    assert nearest_rank_percentile([], 0.5) is None
    assert nearest_rank_percentile([7], 0.5) == 7
    assert nearest_rank_percentile([7], 0.99) == 7
    assert nearest_rank_percentile([0, 1, 2, 3, 4, 5, 6, 7, 8, 9], 0.5) == 4
    assert nearest_rank_percentile([0, 1, 2, 3, 4, 5, 6, 7, 8, 9], 0.9) == 8
    assert nearest_rank_percentile([0, 1, 2, 3, 4, 5, 6, 7, 8, 9], 0.99) == 9

    empty_summary = degree_summary([])
    assert empty_summary["p50"] is None
    assert empty_summary["p90"] is None
    assert empty_summary["p99"] is None
    assert empty_summary["max"] is None
    assert list(empty_summary["histogram"].keys()) == list(DEGREE_BINS)


def test_observational_uniform_degree() -> None:
    nodes = [MemoryNode(id=f"m-{i}") for i in range(1, 5)]
    edges = [("m-1", "m-2"), ("m-3", "m-4")]
    exit_code, report = build_health_report(
        tenant="",
        clearance=None,
        nodes=nodes,
        related_status=ProjectionStatus(status="ok", projected_at="2026-01-01T00:00:00Z"),
        related_edges=[],
        typed_status=ProjectionStatus(status="ok", projected_at="2026-01-01T00:00:00Z"),
        typed_edges=edges,
    )
    assert exit_code == EXIT_OK
    assert report["observational"] == {
        "note": OBSERVATIONAL_NOTE,
        "degree_entropy_I": 0.0,
        "complexity_4I1mI": 0.0,
    }


def test_empty_graph_metrics_and_observational() -> None:
    metrics = compute_graph_metrics([], [])
    assert metrics["nodes"] == 0
    assert metrics["edges"] == 0
    assert metrics["isolated"] == {"count": 0, "ratio": None}
    assert metrics["in_degree"]["p50"] is None
    assert metrics["in_degree"]["p90"] is None
    assert metrics["in_degree"]["p99"] is None
    assert metrics["in_degree"]["max"] is None
    assert metrics["out_degree"]["p50"] is None
    assert metrics["out_degree"]["p90"] is None
    assert metrics["out_degree"]["p99"] is None
    assert metrics["out_degree"]["max"] is None
    assert metrics["top_in_degree"] == []
    assert metrics["components"] == {"count": 0, "largest": 0, "largest_ratio": None}
    assert metrics["type_coverage"] == []

    assert compute_observational([]) == {
        "note": OBSERVATIONAL_NOTE,
        "degree_entropy_I": None,
        "complexity_4I1mI": None,
    }
    assert connected_components([], [("a", "b")]) == {
        "count": 0,
        "largest": 0,
        "largest_ratio": None,
    }


def test_single_isolated_node() -> None:
    nodes = [MemoryNode(id="m-only", memory_type="  ")]
    metrics = compute_graph_metrics(nodes, [])
    assert metrics["nodes"] == 1
    assert metrics["edges"] == 0
    assert metrics["isolated"] == {"count": 1, "ratio": 1.0}
    assert metrics["components"] == {"count": 1, "largest": 1, "largest_ratio": 1.0}
    assert metrics["type_coverage"] == [{"type": "  ", "nodes": 1, "with_edges": 0, "ratio": 0.0}]
    assert compute_observational([0]) == {
        "note": OBSERVATIONAL_NOTE,
        "degree_entropy_I": 0.0,
        "complexity_4I1mI": 0.0,
    }


def test_type_coverage_preserves_stored_strings_and_sorts() -> None:
    nodes = [
        MemoryNode(id="m-1", memory_type=" lesson "),
        MemoryNode(id="m-2", memory_type=""),
        MemoryNode(id="m-3", memory_type="  "),
        MemoryNode(id="m-4"),
        MemoryNode(id="m-5", memory_type="lesson"),
        MemoryNode(id="m-6", memory_type="lesson"),
    ]
    coverage = compute_type_coverage(nodes, {"m-1": 2, "m-2": 1, "m-5": 1})
    assert coverage == [
        {"type": "", "nodes": 1, "with_edges": 1, "ratio": 1.0},
        {"type": "  ", "nodes": 1, "with_edges": 0, "ratio": 0.0},
        {"type": " lesson ", "nodes": 1, "with_edges": 1, "ratio": 1.0},
        {"type": NONE_TYPE, "nodes": 1, "with_edges": 0, "ratio": 0.0},
        {"type": "lesson", "nodes": 2, "with_edges": 1, "ratio": 0.5},
    ]


def test_type_coverage_keeps_explicit_null_and_literal_none_separate() -> None:
    nodes = [
        MemoryNode(id="m-literal", memory_type="(none)"),
        MemoryNode(id="m-null", explicit_null_type=True),
        MemoryNode(id="m-missing"),
    ]
    coverage = compute_type_coverage(nodes, {"m-literal": 1, "m-null": 1})
    assert coverage == [
        {"type": None, "nodes": 1, "with_edges": 1, "ratio": 1.0},
        {"type": NONE_TYPE, "nodes": 1, "with_edges": 0, "ratio": 0.0},
        {"type": "(none)", "nodes": 1, "with_edges": 1, "ratio": 1.0},
    ]


@pytest.mark.parametrize(
    ("related_reason", "typed_reason", "expected_reason"),
    [
        ("related_projection_missing", "typed_projection_missing", "graph_projections_missing"),
        (
            "related_projection_missing",
            "typed_projection_unreadable",
            "graph_projections_unreadable",
        ),
        (
            "related_projection_unreadable",
            "typed_projection_missing",
            "graph_projections_unreadable",
        ),
        (
            "related_projection_unreadable",
            "typed_projection_unreadable",
            "graph_projections_unreadable",
        ),
    ],
)
def test_build_health_report_both_unavailable(
    related_reason: str,
    typed_reason: str,
    expected_reason: str,
) -> None:
    exit_code, payload = build_health_report(
        tenant="",
        clearance=None,
        nodes=_spec_nodes(),
        related_status=ProjectionStatus(status="unavailable", reason=related_reason),
        related_edges=None,
        typed_status=ProjectionStatus(status="unavailable", reason=typed_reason),
        typed_edges=None,
    )
    assert exit_code == EXIT_UNAVAILABLE
    assert payload == {"status": "unavailable", "reason": expected_reason}
    assert set(payload.keys()) == {"status", "reason"}


def test_build_health_report_one_missing_one_ok() -> None:
    nodes = _spec_nodes()
    edges = _spec_edges()
    exit_code, payload = build_health_report(
        tenant="acme",
        clearance=frozenset({"shared", "public"}),
        nodes=nodes,
        related_status=ProjectionStatus(
            status="unavailable",
            projected_at=None,
            reason="related_projection_missing",
        ),
        related_edges=None,
        typed_status=ProjectionStatus(
            status="ok",
            projected_at="2026-01-02T03:04:05Z",
            reason=None,
        ),
        typed_edges=iter(edges),
    )
    assert exit_code == EXIT_OK
    assert payload["scope"] == {"tenant": "acme", "clearance": ["public", "shared"]}
    assert payload["projections"]["related"] == {
        "status": "unavailable",
        "projected_at": None,
        "reason": "related_projection_missing",
    }
    assert payload["graphs"]["related"] is None
    assert payload["graphs"]["typed"] is not None
    assert payload["graphs"]["merged"] == payload["graphs"]["typed"]
    assert payload["observational"] == {
        "note": OBSERVATIONAL_NOTE,
        "degree_entropy_I": 0.9206,
        "complexity_4I1mI": 0.2923,
    }


def test_build_health_report_merged_union_deduplicates_overlapping_edges() -> None:
    nodes = _spec_nodes()
    typed_edges = _spec_edges()
    # Overlapping edge ("m-a", "m-b") plus one new edge ("m-e", "m-f")
    related_edges = [("m-a", "m-b"), ("m-e", "m-f"), ("m-e", "m-f")]

    exit_code, payload = build_health_report(
        tenant="",
        clearance=None,
        nodes=nodes,
        related_status=ProjectionStatus(status="stale", projected_at="2026-01-01T00:00:00Z"),
        related_edges=iter(related_edges),
        typed_status=ProjectionStatus(status="ok", projected_at="2026-01-02T00:00:00Z"),
        typed_edges=iter(typed_edges),
    )
    assert exit_code == EXIT_OK
    assert payload["graphs"]["related"]["edges"] == 2
    assert payload["graphs"]["typed"]["edges"] == 4
    assert payload["graphs"]["merged"]["edges"] == 5
    assert payload["graphs"]["merged"]["isolated"] == {"count": 0, "ratio": 0.0}
    assert payload["graphs"]["merged"]["components"] == {
        "count": 2,
        "largest": 3,
        "largest_ratio": 0.5,
    }


def test_observational_uniform_multi_degree_has_no_negative_zero() -> None:
    obs = compute_observational([0, 1, 2, 3, 4])
    assert obs["degree_entropy_I"] == 1.0
    assert obs["complexity_4I1mI"] == 0.0
    assert str(obs["complexity_4I1mI"]) == "0.0"


def test_top_less_than_one_rejected() -> None:
    nodes = [MemoryNode(id="m-a")]
    with pytest.raises(ValueError, match="top"):
        compute_graph_metrics(nodes, [], top=0)
    with pytest.raises(ValueError, match="top"):
        build_health_report(
            tenant="",
            clearance=None,
            nodes=nodes,
            related_status=ProjectionStatus("unavailable", None, "related_projection_missing"),
            related_edges=None,
            typed_status=ProjectionStatus("unavailable", None, "typed_projection_missing"),
            typed_edges=None,
            top=-1,
        )

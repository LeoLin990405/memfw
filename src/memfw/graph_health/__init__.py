"""Read-only graph health reporting over memory projections."""

from __future__ import annotations

from memfw.graph_health.metrics import (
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
from memfw.graph_health.projections import (
    DEFAULT_RELATED_DB,
    load_related_projection,
    load_scoped_memory_nodes,
    load_typed_projection,
    open_projection_sqlite_readonly,
    run_graph_health,
)

__all__ = [
    "DEFAULT_RELATED_DB",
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
    "load_related_projection",
    "load_scoped_memory_nodes",
    "load_typed_projection",
    "nearest_rank_percentile",
    "open_projection_sqlite_readonly",
    "run_graph_health",
]

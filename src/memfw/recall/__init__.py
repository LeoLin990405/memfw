"""The memfw recall coordination layer (compat framework §3, R6 v4 PR-2a).

Not wired into MCP, HTTP or the CLI yet: today's search paths are unchanged.
See ``docs/ports-and-recall.md``.

Importing this package does not import memfw internals. The built-in
providers and the vault resolver live in ``memfw.recall.builtin``, the only
module here that reaches the vault and retrievers.
"""

from __future__ import annotations

from .coordinator import (
    DEFAULT_TOTAL_TIMEOUT,
    Coordinator,
    InflightRegistry,
    ProviderConfig,
    ProviderReport,
    RecallHit,
    RecallLabels,
    RecallMetrics,
    RecallResult,
    Router,
    SegmentHit,
)
from .fusion import (
    DEFAULT_FILL_MEMORY_RESERVED_SLOTS,
    DEFAULT_FUSION_MODE,
    DEFAULT_PRIMARY_MEMORY_PROVIDERS,
    DEFAULT_RRF_K,
    MAX_RESERVED_SLOTS,
    FusedHit,
    FusionConfig,
    FusionMode,
    fill_fuse,
    rrf_fuse,
)
from .labels import (
    CONFLICTED_LABEL,
    OPEN_QUESTION_LABEL_PREFIX,
    OpenQuestionIndex,
    open_question_labels,
)
from .policy import (
    DEFAULT_CLEARANCE,
    DROP_REASONS,
    FilterPolicy,
    MemoryMeta,
    Verdict,
    classify_privacy,
    evaluate,
    parse_clearance,
    segment_verdict,
)
from .resolve import (
    SEGMENT_SOURCES,
    MemoryPathResolver,
    PathResolver,
    Resolution,
    Resolver,
    SchemePathResolver,
    SegmentResolution,
    parse_kh_ref,
)
from .routing import AllProvidersRouter, DefaultRouter, RouteDecision, classify_query

__all__ = [
    "CONFLICTED_LABEL",
    "DEFAULT_CLEARANCE",
    "DEFAULT_FILL_MEMORY_RESERVED_SLOTS",
    "DEFAULT_FUSION_MODE",
    "DEFAULT_PRIMARY_MEMORY_PROVIDERS",
    "DEFAULT_RRF_K",
    "DEFAULT_TOTAL_TIMEOUT",
    "DROP_REASONS",
    "MAX_RESERVED_SLOTS",
    "AllProvidersRouter",
    "Coordinator",
    "DefaultRouter",
    "FilterPolicy",
    "FusedHit",
    "FusionConfig",
    "FusionMode",
    "InflightRegistry",
    "MemoryMeta",
    "MemoryPathResolver",
    "OPEN_QUESTION_LABEL_PREFIX",
    "OpenQuestionIndex",
    "PathResolver",
    "ProviderConfig",
    "ProviderReport",
    "RecallHit",
    "RecallLabels",
    "RecallMetrics",
    "RecallResult",
    "Resolution",
    "Resolver",
    "RouteDecision",
    "Router",
    "SEGMENT_SOURCES",
    "SchemePathResolver",
    "SegmentHit",
    "SegmentResolution",
    "Verdict",
    "classify_privacy",
    "classify_query",
    "evaluate",
    "fill_fuse",
    "open_question_labels",
    "parse_clearance",
    "parse_kh_ref",
    "rrf_fuse",
    "segment_verdict",
]

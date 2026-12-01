"""The one place ``memfw.recall`` takes names from the ports.

When this package sits inside a parent package (``memfw.recall``, or a
vendored ``<vendor>.memfw.recall``), the names come from the sibling
``ports`` package by a relative import: inside memfw that is
``memfw.ports``, the same objects the coordinator imported before, so memfw's
behaviour does not change. When it is a top-level package (the standalone
``memfw-recall`` wheel ships these files as ``memfw_recall``), the names come
from the ``memfw-ports`` wheel's ``memfw_ports``. The choice follows this
module's own name, never what happens to be installed, so a process with both
memfw and the standalone wheels never mixes the two copies of a dataclass.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING or "." in (__package__ or ""):
    from ..ports.fallback import forced as forced
    from ..ports.fts import (
        coerce_safe_fts_expr as coerce_safe_fts_expr,
    )
    from ..ports.fts import (
        fts_safe_tokens as fts_safe_tokens,
    )
    from ..ports.fts import (
        run_fts_match as run_fts_match,
    )
    from ..ports.fts import (
        sanitize_fts_query as sanitize_fts_query,
    )
    from ..ports.protocols import RecallProvider
    from ..ports.searchable import (
        CHANGE_EVENT_KIND as CHANGE_EVENT_KIND,
    )
    from ..ports.searchable import (
        PROGRESS_EVENTS_LIMIT as PROGRESS_EVENTS_LIMIT,
    )
    from ..ports.searchable import (
        PROGRESS_INTENT as PROGRESS_INTENT,
    )
    from ..ports.searchable import (
        InvalidScopeError as InvalidScopeError,
    )
    from ..ports.searchable import (
        is_change_event as is_change_event,
    )
    from ..ports.searchable import (
        validate_searchable_scope as validate_searchable_scope,
    )
    from ..ports.types import (
        MEMORY_ID_RE,
        PATH_REF_RE,
        Availability,
        Candidate,
        ExtraValue,
        ProviderUnavailable,
        RecallBudget,
        RefKind,
        check_name,
        validate_candidate,
    )
else:  # the standalone memfw-recall wheel (packages/memfw-recall)
    from memfw_ports.fallback import forced as forced
    from memfw_ports.fts import (
        coerce_safe_fts_expr as coerce_safe_fts_expr,
    )
    from memfw_ports.fts import (
        fts_safe_tokens as fts_safe_tokens,
    )
    from memfw_ports.fts import (
        run_fts_match as run_fts_match,
    )
    from memfw_ports.fts import (
        sanitize_fts_query as sanitize_fts_query,
    )
    from memfw_ports.protocols import RecallProvider
    from memfw_ports.searchable import (
        CHANGE_EVENT_KIND as CHANGE_EVENT_KIND,
    )
    from memfw_ports.searchable import (
        PROGRESS_EVENTS_LIMIT as PROGRESS_EVENTS_LIMIT,
    )
    from memfw_ports.searchable import (
        PROGRESS_INTENT as PROGRESS_INTENT,
    )
    from memfw_ports.searchable import (
        InvalidScopeError as InvalidScopeError,
    )
    from memfw_ports.searchable import (
        is_change_event as is_change_event,
    )
    from memfw_ports.searchable import (
        validate_searchable_scope as validate_searchable_scope,
    )
    from memfw_ports.types import (
        MEMORY_ID_RE,
        PATH_REF_RE,
        Availability,
        Candidate,
        ExtraValue,
        ProviderUnavailable,
        RecallBudget,
        RefKind,
        check_name,
        validate_candidate,
    )

__all__ = [
    "MEMORY_ID_RE",
    "PATH_REF_RE",
    "Availability",
    "Candidate",
    "ExtraValue",
    "ProviderUnavailable",
    "RecallBudget",
    "RecallProvider",
    "RefKind",
    "check_name",
    "validate_candidate",
]

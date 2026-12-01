"""Kernel-model surface for searchable memories vs change events.

Re-exports the stdlib port contract from ``memfw.ports.searchable`` and provides
vault-document accounting helpers for L1/L2/L3 layers.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from memfw.ports.searchable import (
    CHANGE_EVENT_KIND as CHANGE_EVENT_KIND,
)
from memfw.ports.searchable import (
    CHANGE_EVENT_TAG_PREFIX as CHANGE_EVENT_TAG_PREFIX,
)
from memfw.ports.searchable import (
    DEFAULT_CHANGE_EVENT_MARKER as DEFAULT_CHANGE_EVENT_MARKER,
)
from memfw.ports.searchable import (
    PROGRESS_EVENTS_LIMIT as PROGRESS_EVENTS_LIMIT,
)
from memfw.ports.searchable import (
    PROGRESS_INTENT as PROGRESS_INTENT,
)
from memfw.ports.searchable import (
    SEARCHABLE_SCOPES as SEARCHABLE_SCOPES,
)
from memfw.ports.searchable import (
    ChangeEventMarker as ChangeEventMarker,
)
from memfw.ports.searchable import (
    InvalidScopeError as InvalidScopeError,
)
from memfw.ports.searchable import (
    SearchableAccountingError as SearchableAccountingError,
)
from memfw.ports.searchable import (
    is_change_event as is_change_event,
)
from memfw.ports.searchable import (
    validate_searchable_scope as validate_searchable_scope,
)
from memfw.ports.searchable import (
    verify_searchable_accounting as verify_searchable_accounting,
)


def count_vault_searchable(
    documents: Iterable[Any],
    *,
    marker: ChangeEventMarker | None = None,
) -> dict[str, int]:
    """Count ordinary memories and change events, verifying the accounting invariant."""

    memory_documents = 0
    change_event_documents = 0
    vault_documents_considered = 0
    for document in documents:
        vault_documents_considered += 1
        if is_change_event(document, marker=marker):
            change_event_documents += 1
        else:
            memory_documents += 1
    return verify_searchable_accounting(
        memory_documents=memory_documents,
        change_event_documents=change_event_documents,
        vault_documents_considered=vault_documents_considered,
    )


__all__ = [
    "CHANGE_EVENT_KIND",
    "CHANGE_EVENT_TAG_PREFIX",
    "ChangeEventMarker",
    "DEFAULT_CHANGE_EVENT_MARKER",
    "InvalidScopeError",
    "PROGRESS_EVENTS_LIMIT",
    "PROGRESS_INTENT",
    "SEARCHABLE_SCOPES",
    "SearchableAccountingError",
    "count_vault_searchable",
    "is_change_event",
    "validate_searchable_scope",
    "verify_searchable_accounting",
]

"""Shared predicate, scope validation, and accounting for searchable memories vs change events.

Standard library only (L0 port contract). See ``contracts/searchable-memory-v1.md``.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final

CHANGE_EVENT_TAG_PREFIX: Final[str] = "fleet_path:feedback-change-event-"
CHANGE_EVENT_KIND: Final[str] = "change-event"
SEARCHABLE_SCOPES: Final[frozenset[str]] = frozenset({"memories", "events", "all"})
PROGRESS_INTENT: Final[str] = "progress"
PROGRESS_EVENTS_LIMIT: Final[int] = 5


@dataclass(frozen=True)
class ChangeEventMarker:
    """Marker identifying vault documents that are operational change events."""

    tag_prefix: str = CHANGE_EVENT_TAG_PREFIX
    type: str = CHANGE_EVENT_KIND


DEFAULT_CHANGE_EVENT_MARKER: Final[ChangeEventMarker] = ChangeEventMarker()


class InvalidScopeError(ValueError):
    """Raised when a search or recall scope is not one of ``SEARCHABLE_SCOPES``."""

    reason: str = "invalid_scope"

    def __init__(self, detail: str | None = None) -> None:
        self.reason = "invalid_scope"
        if not detail or detail == "invalid_scope":
            message = "invalid_scope"
        elif detail.startswith("invalid_scope"):
            message = detail
        else:
            message = f"invalid_scope: {detail}"
        super().__init__(message)


class SearchableAccountingError(ValueError):
    """Raised when vault memory and change-event counts fail to reconcile."""

    reason: str = "searchable_accounting_mismatch"

    def __init__(self, detail: str | None = None) -> None:
        self.reason = "searchable_accounting_mismatch"
        if not detail or detail == "searchable_accounting_mismatch":
            message = "searchable_accounting_mismatch"
        elif detail.startswith("searchable_accounting_mismatch"):
            message = detail
        else:
            message = f"searchable_accounting_mismatch: {detail}"
        super().__init__(message)


def is_change_event(memory: Any, *, marker: ChangeEventMarker | None = None) -> bool:
    """Return True iff ``memory`` carries a tag starting with the change-event prefix.

    Fail-open toward keeping documents as ordinary memories: malformed tags,
    non-prefix matches, case mismatches, path traversal/control characters, or
    marker-like values in ``title``/``type``/``body``/``id``/``path`` all return False.
    """

    active_marker = marker if marker is not None else DEFAULT_CHANGE_EVENT_MARKER
    tag_prefix = active_marker.tag_prefix
    if not isinstance(tag_prefix, str) or not tag_prefix:
        return False
    norm_prefix = unicodedata.normalize("NFC", tag_prefix)
    if not norm_prefix:
        return False

    if memory is None:
        return False
    if isinstance(memory, Mapping):
        raw_tags = memory.get("tags")
    else:
        attr = getattr(memory, "tags", None)
        raw_tags = attr() if callable(attr) else attr

    if (
        raw_tags is None
        or isinstance(raw_tags, (str, bytes, bytearray, Mapping))
        or not isinstance(raw_tags, Iterable)
    ):
        return False

    for tag in raw_tags:
        if not isinstance(tag, str):
            continue
        norm_tag = unicodedata.normalize("NFC", tag)
        if not norm_tag.startswith(norm_prefix):
            continue
        if ".." in norm_tag or "\\" in norm_tag or "\x00" in norm_tag:
            continue
        return True
    return False


def validate_searchable_scope(scope: object, *, allow_empty: bool = True) -> str:
    """Validate and normalize a searchable scope parameter."""

    if scope is None or (allow_empty and scope == ""):
        return "memories"
    if not isinstance(scope, str) or scope not in SEARCHABLE_SCOPES:
        raise InvalidScopeError("invalid_scope")
    return scope


def verify_searchable_accounting(
    *,
    memory_documents: int,
    change_event_documents: int,
    vault_documents_considered: int,
) -> dict[str, int]:
    """Verify ``memory_documents + change_event_documents == vault_documents_considered``."""

    for value in (memory_documents, change_event_documents, vault_documents_considered):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise SearchableAccountingError("searchable_accounting_mismatch")
    if memory_documents + change_event_documents != vault_documents_considered:
        raise SearchableAccountingError("searchable_accounting_mismatch")
    return {
        "memory_documents": memory_documents,
        "change_event_documents": change_event_documents,
        "vault_documents_considered": vault_documents_considered,
    }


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
    "is_change_event",
    "validate_searchable_scope",
    "verify_searchable_accounting",
]

"""Named data and helpers shared by the catalog acceptance suite.

Tests import this module by its unique top-level name. Keeping ordinary helpers
out of ``conftest`` avoids collisions with other acceptance suites that also
have a ``conftest.py`` when pytest collects both trees in one process. These
synthetic values and helper bodies were moved from this suite's conftest; the
fixture loaders remain there.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

UTC = UTC

#: A fixed instant so that temporal rules are deterministic.
NOW = datetime(2026, 11, 23, 12, 0, 0, tzinfo=UTC)
PAST = NOW - timedelta(days=30)
FUTURE = NOW + timedelta(days=30)

#: 64 lowercase hex characters, as the contract requires of every hash field.
HASH_A = "a" * 64
HASH_B = "b" * 64


def record(**overrides: Any) -> dict[str, Any]:
    """A synthetic object record, as the mapping ``admit()`` also accepts.

    Field names follow ``ObjectRecord`` in ``catalog-v1`` section 3. The
    default is an admitted memory object so individual rules stay reachable.
    """
    base: dict[str, Any] = {
        "ref": "mem:alpha",
        "kind": "memory",
        "tenant": "",
        "source": "",
        "privacy": "public",
        "status": "unconfirmed",
        "lifecycle": "active",
        "tier": "hot",
        "is_stub": False,
        "layer": "current",
        "lifecycle_join": "ok",
        "join_status": "ok",
        "tags": (),
    }
    base.update(overrides)
    return base


def temporal_record(**overrides: Any) -> dict[str, Any]:
    """A record whose temporal fields are all set, for the temporal rules."""
    base: dict[str, Any] = {
        "valid_from": PAST,
        "valid_to": None,
        "valid_until": None,
        "created_at": PAST,
    }
    base.update(overrides)
    return record(**base)


def profile(**overrides: Any) -> dict[str, Any]:
    """A profile mapping containing only documented keys."""
    base: dict[str, Any] = {"name": "compat"}
    base.update(overrides)
    return base


def verdict_triple(verdict: Any) -> tuple[Any, Any, Any]:
    """The comparable part of a verdict: reason, labels, weight."""
    return (verdict.reason, tuple(verdict.labels), verdict.weight)

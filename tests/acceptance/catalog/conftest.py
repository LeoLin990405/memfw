"""Shared fixtures for the catalog-v1 acceptance suite.

Scope: ``tests/acceptance/catalog/`` only.

The suite is black box: it talks to the published surface of the
``memfw-catalog-contract`` package (``parse_object_ref``,
``normalize_object_ref``, ``admit``, the fingerprint helpers and the record
dataclasses) and to the existing product functions the contract compares
against (``memfw.recall.policy.evaluate``,
``memfw.projection.filter_decision``, ``memfw.projection._skip_reason``).

Nothing here reads a real vault, note tree, conversation store or private
evaluation set: every input is synthetic.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

import pytest

UTC = timezone.utc

#: A fixed instant so that temporal rules are deterministic.
NOW = datetime(2026, 11, 23, 12, 0, 0, tzinfo=UTC)
PAST = NOW - timedelta(days=30)
FUTURE = NOW + timedelta(days=30)

#: 64 lowercase hex characters, as the contract requires of every hash field.
HASH_A = "a" * 64
HASH_B = "b" * 64


@pytest.fixture(scope="session")
def catalog() -> Any:
    """The ``memfw_catalog_contract`` package.

    The package arrives with milestone M17.  On a baseline that does not have
    it yet, every test in the suite must *fail* with a readable reason rather
    than be silently skipped: the point of this suite is to show what is not
    there yet.
    """
    try:
        import memfw_catalog_contract
    except ModuleNotFoundError as exc:  # pragma: no cover - baseline situation
        pytest.fail(
            "目录库契约包不可导入："
            f"{exc}。"
            "本提交还没有实现 catalog-v1（里程碑 M17 / 分支 kimi/catalog-contract）。"
        )
    return memfw_catalog_contract


@pytest.fixture(scope="session")
def legacy() -> Any:
    """The existing product functions the contract compares against.

    ``evaluate`` is the recall policy, ``filter_decision`` the projection
    resolver, ``_skip_reason`` the QMD export chain.  They exist on the
    baseline, so the comparison side of every equivalence test is always
    runnable.
    """
    import memfw.projection as projection
    import memfw.recall.policy as policy

    return type(
        "Legacy",
        (),
        {
            "evaluate": staticmethod(policy.evaluate),
            "Verdict": policy.Verdict,
            "FilterPolicy": policy.FilterPolicy,
            "filter_decision": staticmethod(projection.filter_decision),
            "FilterSettings": projection.FilterSettings,
            "skip_reason": staticmethod(projection._skip_reason),
            "ProjectionPolicy": projection.ProjectionPolicy,
            "classify_privacy": staticmethod(projection.classify_privacy),
        },
    )


def record(**overrides: Any) -> dict[str, Any]:
    """A synthetic object record, as the mapping ``admit()`` also accepts.

    Field names follow ``ObjectRecord`` in ``catalog-v1`` section 3.  The
    default is a plain admitted memory object: joined (``ok``) and alive
    (``lifecycle="active"``), so that the individual admission rules stay
    reachable instead of the first rule of the chain swallowing the case.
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
    """A profile mapping for ``admit()``.

    The contract names the keys; unknown keys must be rejected, so this helper
    only ever produces documented keys.
    """
    base: dict[str, Any] = {"name": "compat"}
    base.update(overrides)
    return base


def verdict_triple(verdict: Any) -> tuple[Any, Any, Any]:
    """The comparable part of a verdict: reason, labels, weight."""
    return (verdict.reason, tuple(verdict.labels), verdict.weight)

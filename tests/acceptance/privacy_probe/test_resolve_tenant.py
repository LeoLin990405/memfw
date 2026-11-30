"""Resolve-stage probes (public ``memfw resolve`` CLI + ``filter_resolved`` API).

``memfw resolve`` is the read path an external recall backend calls with ids it
retrieved.  Its payload carries the authoritative ``privacy_class`` and body;
``memfw.projection.filter_resolved`` is the documented consumer-side filter.
"""

from __future__ import annotations

import pytest
from _cases import (
    CASES,
    LOCAL_OR_UNKNOWN_TENANT_EMPTY,
    RESOLVE_PRIVACY_EXPECTED,
)
from privacy_probe_support import meta_resolve as meta_resolve
from privacy_probe_support import resolve_payload
from privacy_probe_support import vault as vault


def _documents(payload):
    return {doc["id"]: doc for doc in payload["documents"]}


@pytest.mark.xfail(
    strict=True,
    reason=(
        "PROBE-Q2 memfw resolve privacy_class: the vault privacy field and "
        "privacy: tags are ignored; local-private/unknown records are "
        "reported as privacy_class 'none' with a body"
    ),
)
def test_resolve_privacy_class_is_at_least_as_strict_as_contract(vault, meta_resolve):
    """Requirement: catalog-v1 §4/§6.4; resolve reports the canonical class.

    Scenario: the lifecycle source says ``privacy: public`` but the vault
    record is local-private or unknown.  Contract classification takes the
    strictest source, so ``privacy_class`` may be stricter than the legacy
    value but never weaker.  A weaker class releases a body the contract
    keeps local.
    """
    rank = {"none": 0, "public": 0, "shared": 1, "local-private": 2, "unknown": 3}
    ids = sorted(RESOLVE_PRIVACY_EXPECTED)
    payload = resolve_payload(vault, meta_resolve, ids)
    documents = _documents(payload)
    leaked = {
        mid: (documents[mid]["privacy_class"], expected)
        for mid, expected in RESOLVE_PRIVACY_EXPECTED.items()
        if rank.get(documents[mid]["privacy_class"], -1) < rank[expected]
    }
    assert leaked == {}, f"resolve reported a weaker privacy class: {leaked}"
    assert all(documents[mid]["body"] for mid in RESOLVE_PRIVACY_EXPECTED)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "PROBE-Q2 memfw.projection.filter_resolved with clearance {'none'}: "
        "a local-private/unknown record resolved as privacy_class 'none' is "
        "kept and its body is released"
    ),
)
def test_filter_resolved_excludes_local_and_unknown(vault, meta_resolve):
    """Requirement: catalog-v1 §6.4 privacy step; unknown never passes.

    Scenario: resolve a batch of local-private/unknown records and run the
    documented consumer filter with the legacy ``{none}`` clearance (which
    expands to public+shared).  None of them may survive with a body.
    """
    from memfw.projection import FilterSettings, filter_resolved

    ids = sorted(LOCAL_OR_UNKNOWN_TENANT_EMPTY)
    payload = resolve_payload(vault, meta_resolve, ids)
    filtered = filter_resolved(payload, FilterSettings(clearance=frozenset({"none"})))
    kept = {doc["id"] for doc in filtered["documents"]}
    leaked = sorted(kept & LOCAL_OR_UNKNOWN_TENANT_EMPTY)
    assert leaked == [], f"filter_resolved kept local/unknown ids: {leaked}"


def test_filter_resolved_default_tenants_reject_fleet(vault, meta_resolve):
    """Requirement: catalog-v1 §6.4 tenant step; catalog-store-v1 §5 canonical "".

    Scenario: a resolve payload carries records for tenant ``""``,
    ``fleet`` and ``tenant-a``.  The documented default ``FilterSettings()``
    must keep only the canonical empty tenant; ``fleet`` is a different
    tenant, not a default alias.
    """
    from memfw.projection import FilterSettings, filter_resolved

    payload = resolve_payload(
        vault, meta_resolve, ["m-tenant-empty", "m-tenant-fleet", "m-tenant-a"]
    )
    filtered = filter_resolved(payload, FilterSettings())
    kept = {doc["id"] for doc in filtered["documents"]}
    assert "m-tenant-fleet" not in kept
    assert "m-tenant-empty" in kept


def test_filter_resolved_explicit_tenants_reject_fleet(vault, meta_resolve):
    """Requirement: catalog-v1 §6.4 tenant step.

    Scenario: the same payload with an explicit tenant set ``{""}`` drops
    ``fleet`` and ``tenant-a``.  This is the control that the payload and the
    filter are otherwise well-formed.
    """
    from memfw.projection import FilterSettings, filter_resolved

    payload = resolve_payload(
        vault, meta_resolve, ["m-tenant-empty", "m-tenant-fleet", "m-tenant-a"]
    )
    filtered = filter_resolved(payload, FilterSettings(tenants=frozenset({""})))
    kept = {doc["id"] for doc in filtered["documents"]}
    assert kept == {"m-tenant-empty"}


def test_resolve_payload_contains_all_fixture_tenants(vault, meta_resolve):
    """Requirement: catalog-v1 §6.4 resolve is read-only and per-tenant.

    Scenario: the CLI returns the records for all three tenants; the filtering
    decision belongs to the documented consumer filter (next tests).  This
    control makes sure the Q10 probe is not measuring a missing record.
    """
    payload = resolve_payload(
        vault, meta_resolve, ["m-tenant-empty", "m-tenant-fleet", "m-tenant-a"]
    )
    assert set(_documents(payload)) == {
        "m-tenant-empty",
        "m-tenant-fleet",
        "m-tenant-a",
    }
    assert CASES["m-tenant-fleet"]["tenant"] == "fleet"

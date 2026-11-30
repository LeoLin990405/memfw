"""Contract-level reference probes (public ``memfw_catalog_contract`` API).

These tests pin the behaviour that catalog-v1 §4 / §6.4 requires before the
end-to-end read paths are measured.  They are black box: the contract package
is the public dependency the contracts name, not the implementation under
test.
"""

from __future__ import annotations

import pytest
from _cases import ABSENT, CASES
from memfw_catalog_contract import (
    AdmissionProfile,
    ObjectRecord,
    admit,
    classify_privacy,
)

#: catalog-v1 §4 field-normalisation table.
FIELD_EXPECTED = {
    None: "public",
    "": "public",
    "none": "public",
    "null": "public",
    "public": "public",
    "shared": "shared",
    "fleet": "shared",
    "local-private": "local-private",
    "private": "unknown",
    "secret": "unknown",
    "PUBLIC": "public",
    " Public ": "public",
    "   ": "unknown",
}


def _record(mid: str, *, tenant: str = "") -> ObjectRecord:
    case = CASES[mid]
    privacy = case.get("privacy", None)
    if privacy is ABSENT:
        privacy = None
    kwargs = {"privacy": privacy, "tags": tuple(case.get("tags", ()))}
    if "sensitivity" in case:
        kwargs["sensitivity_class"] = case["sensitivity"]
    return ObjectRecord(
        ref=f"mem:{mid}",
        kind="memory",
        tenant=tenant,
        join_status="ok",
        lifecycle="active",
        **kwargs,
    )


@pytest.mark.parametrize(("raw", "expected"), FIELD_EXPECTED.items())
def test_classify_privacy_field_table(raw: object, expected: str) -> None:
    """Requirement: catalog-v1 §4 field values map through the legacy table.

    Scenario: each documented field spelling is normalised by the public
    ``classify_privacy`` API; whitespace-only is unknown, absent/empty/null
    are public, fleet is shared.
    """
    assert classify_privacy(raw) == expected


@pytest.mark.parametrize(
    "mid",
    sorted(
        mid
        for mid, case in CASES.items()
        if case["_class"] in {"local-private", "unknown"}
        and case.get("tenant", "") == ""
    ),
)
def test_admit_off_host_rejects_local_and_unknown(mid: str) -> None:
    """Requirement: catalog-v1 §6.3 off-host admission permits only public/shared.

    Scenario: an object whose canonical class is local-private or unknown is
    submitted to the projection build profile with ``off_host=True``; admission
    must return the privacy reason regardless of skip_privacy or clearance.
    """
    verdict = admit(
        _record(mid),
        AdmissionProfile("projection", stage="build", off_host=True, skip_privacy=()),
    )
    assert verdict.reason == "privacy"


@pytest.mark.parametrize(
    "mid",
    ["m-public", "m-shared", "m-fleet", "m-absent", "m-empty", "m-none", "m-null"],
)
def test_admit_off_host_keeps_public_and_shared(mid: str) -> None:
    """Requirement: catalog-v1 §6.3 admits public and shared off-host.

    Scenario: public/shared/absent field spellings pass the projection build
    profile with ``off_host=True``.
    """
    verdict = admit(
        _record(mid), AdmissionProfile("projection", stage="build", off_host=True)
    )
    assert verdict.reason is None


def test_admit_resolve_explicit_empty_tenant_filters_fleet() -> None:
    """Requirement: catalog-v1 §6.4 resolve stage filters by tenant.

    Scenario: an explicit tenant set ``{""}`` must reject a tenant ``fleet``
    record.
    """
    verdict = admit(
        ObjectRecord(
            ref="mem:m-tenant-fleet",
            kind="memory",
            tenant="fleet",
            privacy="public",
            join_status="ok",
            lifecycle="active",
        ),
        AdmissionProfile("projection", stage="resolve", tenant="", tenants=frozenset({""})),
    )
    assert verdict.reason == "filtered_tenant"


def test_admit_resolve_default_profile_rejects_fleet_tenant() -> None:
    """Requirement: catalog-v1 §6.4 tenant step; catalog-store-v1 §5 canonical "".

    Scenario: the public default resolve profile (no explicit tenants) is
    asked to admit a record whose tenant is ``fleet``.  The canonical vault
    tenant is the empty string, so ``fleet`` is another tenant and must be
    filtered.
    """
    verdict = admit(
        ObjectRecord(
            ref="mem:m-tenant-fleet",
            kind="memory",
            tenant="fleet",
            privacy="public",
            join_status="ok",
            lifecycle="active",
        ),
        AdmissionProfile("projection", stage="resolve"),
    )
    assert verdict.reason == "filtered_tenant"

"""Regression tests for projection default tenant alignment (catalog-store-v1 §5 / Q10).

Contract ``catalog-store-v1`` §5 and ``memfw_catalog_contract.admission`` (Q10)
define the canonical single-vault default tenant as ``frozenset({""})`` only.
Callers wanting additional tenants (such as ``"fleet"``) must pass ``tenants``
explicitly via :func:`memfw.projection.parse_tenants` or
:class:`memfw.projection.FilterSettings`.

Non-default ``"fleet"`` meanings (e.g., legacy privacy value ``"fleet"`` ->
``"shared"`` / ``"none"``) must remain unaffected.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

_CONTRACT_SRC = (
    Path(__file__).resolve().parents[1] / "packages" / "memfw-catalog-contract" / "src"
)
if str(_CONTRACT_SRC) not in sys.path:
    sys.path.insert(0, str(_CONTRACT_SRC))

from memfw_catalog_contract import AdmissionProfile, ObjectRecord, admit  # noqa: E402

from memfw.projection import (  # noqa: E402
    DEFAULT_TENANTS,
    FilterSettings,
    _field_for_contract,
    _legacy_filter_decision,
    classify_privacy,
    filter_decision,
    filter_resolved,
    parse_tenants,
)

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)


def _record(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "mem-alpha",
        "join_status": "ok",
        "is_stub": False,
        "tier": "hot",
        "privacy_class": "none",
        "tenant": "",
        "lifecycle": "active",
        "status": "confirmed",
        "layer": "raw",
        "epistemic": None,
        "causal": "none",
        "valid_to": None,
        "valid_until": None,
        "superseded_by": None,
    }
    base.update(overrides)
    return base


def _contract_object(rec: dict[str, Any]) -> ObjectRecord:
    return ObjectRecord(
        ref=f"mem:{rec['id']}",
        kind="memory",
        lifecycle=rec["lifecycle"],
        privacy="public" if rec["privacy_class"] == "none" else str(rec["privacy_class"]),
        tenant=rec["tenant"],
        status=rec["status"],
        layer=rec["layer"],
        epistemic=rec["epistemic"],
        causal=rec["causal"],
        tier=rec["tier"],
        is_stub=rec["is_stub"],
        join_status=rec["join_status"],
        valid_to=rec["valid_to"],
        valid_until=rec["valid_until"],
        superseded_by=rec["superseded_by"],
    )


def _configure_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> Any:
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    if mode == "catalog":
        monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
        return filter_decision
    if mode == "legacy-flag-off":
        monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "0")
        return filter_decision
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QMD", raising=False)
    return _legacy_filter_decision


def test_default_tenants_is_empty_string_only() -> None:
    assert DEFAULT_TENANTS == frozenset({""})
    assert FilterSettings().tenants == frozenset({""})


def test_parse_tenants_default_and_explicit_values() -> None:
    assert parse_tenants(None) == frozenset({""})
    assert parse_tenants(None) == DEFAULT_TENANTS
    assert parse_tenants("") == frozenset({""})
    assert parse_tenants("   ") == frozenset({""})
    assert parse_tenants(",") == frozenset({""})
    assert parse_tenants(",fleet") == frozenset({"", "fleet"})
    assert parse_tenants(" , fleet ") == frozenset({"", "fleet"})
    assert parse_tenants("fleet") == frozenset({"fleet"})
    assert parse_tenants("default") == frozenset({"default"})
    assert parse_tenants("fleet,other-team") == frozenset({"fleet", "other-team"})


@pytest.mark.parametrize("mode", ["catalog", "legacy-flag-off", "legacy-direct"])
@pytest.mark.parametrize("include_retired", [False, True], ids=["active-only", "include-retired"])
def test_default_filter_admits_only_empty_tenant(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    include_retired: bool,
) -> None:
    decide = _configure_mode(monkeypatch, mode)
    settings = FilterSettings(include_retired=include_retired, now=NOW)
    assert decide(_record(tenant=""), settings)[0] is None
    for rejected in ("fleet", "default", "other-team", " fleet ", None, 123):
        assert decide(_record(tenant=rejected), settings) == ("filtered_tenant", [])
    missing_tenant = _record()
    del missing_tenant["tenant"]
    assert decide(missing_tenant, settings) == ("filtered_tenant", [])


@pytest.mark.parametrize("mode", ["catalog", "legacy-flag-off", "legacy-direct"])
def test_explicit_tenant_opt_in_is_preserved(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    decide = _configure_mode(monkeypatch, mode)
    both = FilterSettings(tenants=frozenset({"", "fleet"}), now=NOW)
    assert decide(_record(tenant=""), both)[0] is None
    assert decide(_record(tenant="fleet"), both)[0] is None
    assert decide(_record(tenant="other-team"), both) == ("filtered_tenant", [])

    fleet_only = FilterSettings(tenants=frozenset({"fleet"}), now=NOW)
    assert decide(_record(tenant="fleet"), fleet_only)[0] is None
    assert decide(_record(tenant=""), fleet_only) == ("filtered_tenant", [])

    empty_set = FilterSettings(tenants=frozenset(), now=NOW)
    assert decide(_record(tenant=""), empty_set) == ("filtered_tenant", [])
    assert decide(_record(tenant="fleet"), empty_set) == ("filtered_tenant", [])


@pytest.mark.parametrize("admit_qmd", ["0", "1"], ids=["legacy", "catalog"])
def test_filter_resolved_drops_fleet_by_default_and_keeps_when_opted_in(
    monkeypatch: pytest.MonkeyPatch,
    admit_qmd: str,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", admit_qmd)
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    payload = {
        "lifecycle_source_status": "ok",
        "documents": [
            _record(id="mem-default", tenant=""),
            _record(id="mem-fleet", tenant="fleet"),
        ],
        "missing": [],
        "unresolved": [],
        "invalid": [],
    }

    default_out = filter_resolved(payload, FilterSettings(now=NOW))
    assert default_out["output_meta"]["fail_closed"] is False
    assert [doc["id"] for doc in default_out["documents"]] == ["mem-default"]
    assert default_out["output_meta"]["filtered_tenant"] == 1

    opted_in = filter_resolved(
        payload,
        FilterSettings(tenants=parse_tenants(",fleet"), now=NOW),
    )
    assert opted_in["output_meta"]["fail_closed"] is False
    assert [doc["id"] for doc in opted_in["documents"]] == ["mem-default", "mem-fleet"]
    assert opted_in["output_meta"]["filtered_tenant"] == 0


@pytest.mark.parametrize("admit_qmd", ["0", "1"], ids=["legacy", "catalog"])
@pytest.mark.parametrize("tenant", ["", "fleet", "default", "other-team"])
@pytest.mark.parametrize("include_retired", [False, True])
def test_projection_default_matches_catalog_contract_resolve(
    monkeypatch: pytest.MonkeyPatch,
    admit_qmd: str,
    tenant: str,
    include_retired: bool,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", admit_qmd)
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    rec = _record(tenant=tenant)
    proj_reason, proj_labels = filter_decision(
        rec,
        FilterSettings(include_retired=include_retired, now=NOW),
        tombstones={},
    )
    verdict = admit(
        _contract_object(rec),
        AdmissionProfile(
            name="projection",
            stage="resolve",
            include_retired=include_retired,
            now=NOW,
        ),
    )
    assert proj_reason == verdict.reason
    assert tuple(proj_labels) == verdict.labels


@pytest.mark.parametrize("admit_qmd", ["0", "1"], ids=["legacy", "catalog"])
def test_legacy_fleet_privacy_vocabulary_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    admit_qmd: str,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", admit_qmd)
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    privacy_class, _ = classify_privacy("fleet")
    assert privacy_class == "none"
    assert _field_for_contract("fleet") == "shared"
    rec = _record(tenant="", privacy_class=privacy_class)
    assert filter_decision(rec, FilterSettings(now=NOW), tombstones={})[0] is None

"""Opt-in catalog admission for the recall coordinator; synthetic data only."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import memfw_catalog_contract.admission as contract_admission
import pytest
from memfw_catalog_contract import AdmissionProfile, ObjectRecord, Tombstone
from memfw_catalog_contract import Verdict as ContractVerdict

from memfw.ports import Availability, Candidate
from memfw.recall import FilterPolicy, MemoryMeta, ProviderConfig
from memfw.recall import coordinator as coordinator_module
from memfw.recall import policy as policy_module
from memfw.recall.policy import evaluate
from memfw.recall.resolve import Resolution
from memfw.runtime.recall_wiring import RecallWiring
from memfw.runtime.runtime import Runtime

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)


def _meta(**changes: object) -> MemoryMeta:
    base = MemoryMeta(memory_id="m1", tenant="", source="manual")
    return replace(base, **changes)  # type: ignore[arg-type]


def _catalog_evaluate(
    meta: MemoryMeta | None,
    policy: FilterPolicy,
    *,
    tombstone: object = None,
) -> Any:
    function = policy_module.catalog_evaluate
    return function(meta, policy, now=NOW, tombstone=tombstone)


@pytest.mark.parametrize(
    ("meta", "policy"),
    [
        pytest.param(_meta(), FilterPolicy(), id="strict-basic"),
        pytest.param(
            _meta(status="disputed", layer="anchor"),
            FilterPolicy(status_weights={"disputed": 0.75}),
            id="labels-and-weight",
        ),
        pytest.param(
            _meta(privacy="none", sensitivity_private=True),
            FilterPolicy(privacy_clearance=frozenset({"none", "local-private"})),
            id="privacy-mismatch-and-private-label",
        ),
        pytest.param(
            _meta(privacy="team-only"),
            FilterPolicy(privacy_clearance=frozenset({"none", "unknown"})),
            id="unknown-clearance-never-widens",
        ),
        pytest.param(
            _meta(tenant="other", privacy="team-only", source="chat", status="weird"),
            FilterPolicy(source="manual"),
            id="tenant-before-privacy-source-status",
        ),
        pytest.param(
            _meta(source="chat", status="weird"),
            FilterPolicy(source="manual"),
            id="source-before-status",
        ),
        pytest.param(
            _meta(source="chat"), FilterPolicy(allowed_sources=("manual",)), id="allowlist"
        ),
        pytest.param(_meta(status=None), FilterPolicy(), id="missing-status"),
        pytest.param(
            _meta(status="disputed"),
            FilterPolicy(excluded_statuses=frozenset({"disputed"})),
            id="excluded-status",
        ),
        pytest.param(_meta(tier="cold"), FilterPolicy(), id="cold-archived"),
        pytest.param(_meta(is_stub=True), FilterPolicy(), id="stub-archived"),
        pytest.param(
            _meta(tier="cold", is_stub=True),
            FilterPolicy(drop_archived=False),
            id="archived-disabled",
        ),
        pytest.param(_meta(lifecycle="retired"), FilterPolicy(), id="retired"),
        pytest.param(
            _meta(lifecycle="retired"),
            FilterPolicy(include_retired=True),
            id="include-retired-label",
        ),
        pytest.param(
            _meta(superseded_by="m2", valid_to=NOW - timedelta(days=1)),
            FilterPolicy(include_retired=True),
            id="include-retired-expired-labels",
        ),
        pytest.param(
            _meta(lifecycle_join="unjoined"),
            FilterPolicy(include_history=True),
            id="unjoined-before-history",
        ),
        pytest.param(
            _meta(privacy="local-private", status="weird", tier="cold", valid_until="bad"),
            FilterPolicy.compat_fts(tenant=""),
            id="compat-skips-strict-checks",
        ),
        pytest.param(
            _meta(valid_to=NOW + timedelta(days=1)),
            FilterPolicy.compat_fts(tenant=""),
            id="compat-index-expiry-order",
        ),
        pytest.param(
            _meta(valid_from="bad", created_at="also bad"),
            FilterPolicy.compat_fts(tenant="", as_of=NOW),
            id="compat-lenient-start",
        ),
        pytest.param(
            _meta(valid_to="bad"),
            FilterPolicy(include_history=True),
            id="strict-parse-before-history",
        ),
    ],
)
def test_catalog_evaluate_matches_legacy(meta: MemoryMeta, policy: FilterPolicy) -> None:
    assert _catalog_evaluate(meta, policy) == evaluate(meta, policy, now=NOW)


def test_missing_metadata_matches_legacy() -> None:
    assert _catalog_evaluate(None, FilterPolicy()) == evaluate(None, FilterPolicy(), now=NOW)


def test_tombstone_is_rejected_before_every_recall_rule() -> None:
    marker = Tombstone(ref="mem:m1", reason="deleted", time=NOW)
    verdict = _catalog_evaluate(
        _meta(tenant="other", privacy="team-only", status="weird"),
        FilterPolicy(source="another"),
        tombstone=marker,
    )
    assert verdict.reason == "tombstone"
    assert verdict.labels == () and verdict.weight == 1.0
    assert verdict.privacy_mismatch is False


def test_memory_meta_mapping_and_profile_lose_no_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    marker = Tombstone(ref="mem:m-full", reason="deleted", time=NOW)

    def fake_admit(obj: ObjectRecord, profile: AdmissionProfile) -> ContractVerdict:
        captured["obj"] = obj
        captured["profile"] = profile
        return ContractVerdict(None, ("synthetic",), 0.25)

    monkeypatch.setattr(contract_admission, "admit", fake_admit)
    meta = MemoryMeta(
        memory_id="m-full",
        tenant="alpha",
        source="manual",
        privacy="local-private",
        sensitivity_private=True,
        sensitivity_class="local-private",
        status="disputed",
        lifecycle="retired",
        superseded_by="m-old",
        valid_from=NOW - timedelta(days=3),
        valid_to=NOW + timedelta(days=3),
        valid_until=NOW + timedelta(days=2),
        created_at=NOW - timedelta(days=4),
        tier="cold",
        is_stub=True,
        layer="anchor",
        version=3,
        lifecycle_join="ok",
        meta_valid_to=NOW + timedelta(days=1),
    )
    policy = FilterPolicy(
        tenant="alpha",
        privacy_clearance=frozenset({"none", "local-private"}),
        allowed_sources=("manual", "import"),
        source="manual",
        as_of=NOW,
        include_history=True,
        include_retired=True,
        excluded_statuses=frozenset({"unconfirmed"}),
        drop_archived=False,
        check_privacy=True,
        check_status=False,
        temporal_mode="strict",
        disputed_weight=0.4,
        status_weights={"disputed": 0.8},
    )
    verdict = _catalog_evaluate(meta, policy, tombstone=marker)

    obj = captured["obj"]
    assert isinstance(obj, ObjectRecord)
    assert str(obj.ref) == "mem:m-full" and obj.kind == "memory"
    for field in (
        "tenant",
        "source",
        "privacy",
        "sensitivity_private",
        "sensitivity_class",
        "status",
        "lifecycle",
        "superseded_by",
        "valid_from",
        "valid_to",
        "valid_until",
        "created_at",
        "tier",
        "is_stub",
        "layer",
        "version",
        "lifecycle_join",
        "meta_valid_to",
    ):
        assert getattr(obj, field) == getattr(meta, field), field
    assert obj.tombstone is marker

    profile = captured["profile"]
    assert isinstance(profile, AdmissionProfile)
    assert profile.name == "strict"
    for field in (
        "tenant",
        "allowed_sources",
        "source",
        "as_of",
        "include_history",
        "include_retired",
        "excluded_statuses",
        "drop_archived",
        "check_privacy",
        "check_status",
        "temporal_mode",
        "disputed_weight",
        "status_weights",
    ):
        assert getattr(profile, field) == getattr(policy, field), field
    assert profile.clearance == policy.privacy_clearance
    assert profile.now == NOW
    assert verdict.labels == ("synthetic",) and verdict.weight == 0.25
    assert verdict.privacy_mismatch is False


class _Provider:
    name = "synthetic"
    lexical = True

    @staticmethod
    def available() -> Availability:
        return Availability.ok()

    @staticmethod
    def search(*args: object, **kwargs: object) -> list[Candidate]:
        del args, kwargs
        return [Candidate("m1", "memory_id", 1.0, "synthetic", 1)]


class _Resolver:
    @staticmethod
    def resolve(refs: object) -> dict[str, Resolution]:
        del refs
        return {"m1": Resolution("m1", _meta())}


def _runtime_with_synthetic_recall(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Runtime, SimpleNamespace]:
    runtime = Runtime(
        Path("/synthetic"),
        tenant="",
        allowed_sources=(),
        embedder=None,
        entity_enabled=False,
        context_cache=False,
        record_access=False,
    )
    repository = SimpleNamespace(root=Path("/synthetic"), get=lambda memory_id: SimpleNamespace())
    monkeypatch.setattr(
        runtime,
        "_two_stage_providers",
        lambda root, **kwargs: ([_Provider()], {"synthetic": ProviderConfig()}),
    )
    monkeypatch.setattr(runtime, "recall_adapters", lambda repository, taken=(): ())
    monkeypatch.setattr(runtime, "recall_wiring", lambda repository: RecallWiring())
    monkeypatch.setattr(runtime, "configured_lifecycle", lambda repository: None)
    monkeypatch.setattr(
        "memfw.recall.builtin.default_resolvers",
        lambda root, **kwargs: {"memory_id": _Resolver()},
    )
    monkeypatch.setattr("memfw.recall.builtin.document_meta", lambda document, lifecycle: _meta())
    monkeypatch.setattr("memfw.recall.builtin.open_question_labels_for", lambda *args, **kwargs: {})
    return runtime, repository


def test_default_off_uses_legacy_evaluate_without_catalog_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_RECALL", raising=False)
    runtime, repository = _runtime_with_synthetic_recall(monkeypatch)
    legacy_calls = []
    real_evaluate = coordinator_module.evaluate

    def legacy_spy(*args: object, **kwargs: object) -> Any:
        legacy_calls.append((args, kwargs))
        return real_evaluate(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(coordinator_module, "evaluate", legacy_spy)
    catalog = getattr(policy_module, "catalog_evaluate", None)
    catalog_calls = []
    if catalog is not None:

        def catalog_spy(*args: object, **kwargs: object) -> Any:
            catalog_calls.append((args, kwargs))
            return catalog(*args, **kwargs)  # type: ignore[misc]

        monkeypatch.setattr(policy_module, "catalog_evaluate", catalog_spy)

    outcome = runtime.recall(
        repository,  # type: ignore[arg-type]
        "synthetic",
        limit=10,
        policy_name="strict",
        source="",
        include_history=False,
        as_of=None,
        scope="",
    )
    assert outcome.result.ids == ["m1"]
    assert len(legacy_calls) == 1
    assert catalog_calls == []


def test_flag_on_adds_catalog_recheck_after_legacy_coordinator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_RECALL", "1")
    runtime, repository = _runtime_with_synthetic_recall(monkeypatch)
    legacy_calls = []
    real_evaluate = coordinator_module.evaluate

    def legacy_spy(*args: object, **kwargs: object) -> Any:
        legacy_calls.append((args, kwargs))
        return real_evaluate(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(coordinator_module, "evaluate", legacy_spy)
    catalog = policy_module.catalog_evaluate
    catalog_calls = []

    def catalog_spy(*args: object, **kwargs: object) -> Any:
        catalog_calls.append((args, kwargs))
        return catalog(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(policy_module, "catalog_evaluate", catalog_spy)
    outcome = runtime.recall(
        repository,  # type: ignore[arg-type]
        "synthetic",
        limit=10,
        policy_name="strict",
        source="",
        include_history=False,
        as_of=None,
        scope="",
    )
    assert outcome.result.ids == ["m1"]
    assert len(legacy_calls) == 1
    assert len(catalog_calls) == 1

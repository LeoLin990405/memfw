"""rev32 catalogue contract tests; synthetic data only, no existing acceptance edits."""

from __future__ import annotations

import hashlib
import importlib.metadata
import math
import tomllib
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from memfw_catalog_contract import (
    AdmissionProfile,
    Link,
    ObjectRecord,
    ProjectionRecord,
    Tombstone,
    Verdict,
    admit,
    authority_content_head,
    check_embedder,
    classify_privacy,
    embedder_fingerprint,
    is_change_event,
    normalize_privacy,
)

from memfw.projection import (
    FilterSettings,
    ProjectionPolicy,
    _skip_reason,
    filter_decision,
    parse_meta_index,
)
from memfw.projection import (
    authority_content_head as legacy_authority_content_head,
)
from memfw.recall.policy import FilterPolicy, MemoryMeta, evaluate

NOW = datetime(2026, 2, 1, tzinfo=UTC)


def record(**changes: object) -> ObjectRecord:
    values: dict[str, object] = {
        "ref": "mem:synthetic-1",
        "kind": "memory",
        "tenant": "tenant-a",
        "source": "vault",
        "status": "confirmed",
        "lifecycle": "active",
        "join_status": "ok",
    }
    values.update(changes)
    return ObjectRecord(**values)  # type: ignore[arg-type]


def meta(**changes: object) -> MemoryMeta:
    values: dict[str, object] = {
        "memory_id": "synthetic-1",
        "tenant": "tenant-a",
        "source": "vault",
        "status": "confirmed",
        "lifecycle": "active",
    }
    values.update(changes)
    return MemoryMeta(**values)  # type: ignore[arg-type]


def triple(verdict: object) -> tuple[object, object, float]:
    return verdict.reason, verdict.labels, verdict.weight  # type: ignore[attr-defined]


def test_public_distribution_metadata_and_entry_point() -> None:
    root = Path(__file__).parents[1]
    raw = tomllib.loads((root / "packages/memfw-catalog-contract/pyproject.toml").read_text())
    assert raw["project"]["name"] == "memfw-catalog-contract"
    assert raw["project"]["version"] == "0.1.0"
    assert raw["project"]["dependencies"] == []
    assert raw["project"]["entry-points"]["memfw.contracts"]["catalog-v1"] == (
        "memfw_catalog_contract:CONTRACT"
    )
    points = importlib.metadata.entry_points(group="memfw.contracts", name="catalog-v1")
    assert any(point.value == "memfw_catalog_contract:CONTRACT" for point in points)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "public"),
        ("", "public"),
        ("none", "public"),
        ("NULL", "public"),
        ("public", "public"),
        ("fleet", "shared"),
        (" shared ", "shared"),
        ("local-private", "local-private"),
        ("sensitive", "unknown"),
        (object(), "unknown"),
    ],
)
def test_unified_privacy(raw: object, expected: str) -> None:
    assert normalize_privacy(raw) == expected
    assert classify_privacy(raw) == expected


def test_legacy_none_clearance_still_admits_public_and_shared() -> None:
    for raw in (None, "none", "public", "fleet", "shared"):
        obj = record(privacy=raw)
        old = evaluate(meta(privacy=raw), FilterPolicy(tenant="tenant-a"), now=NOW)
        new = admit(obj, AdmissionProfile(name="strict", tenant="tenant-a"))
        assert triple(new) == triple(old)


def test_change_event_predicate_is_tag_only_nfc_and_case_sensitive() -> None:
    prefix = "fleet_path:feedback-change-event-"
    assert is_change_event(record(tags=(prefix + "synthetic",)))
    assert is_change_event({"tags": (prefix + "synthetic",)})
    assert not is_change_event(record(type="change-event"))
    assert not is_change_event(record(tags=("note:" + prefix + "synthetic",)))
    assert not is_change_event(record(tags=(" " + prefix + "synthetic",)))
    assert not is_change_event(record(tags=(prefix.upper() + "synthetic",)))
    decomposed = "fleet_path:feedback-change-event-e\u0301"
    composed = "fleet_path:feedback-change-event-\u00e9"
    assert is_change_event(record(tags=(decomposed,))) == is_change_event(record(tags=(composed,)))


def test_kind_is_first_and_event_is_not_silent() -> None:
    obj = record(
        kind="event",
        tags=("fleet_path:feedback-change-event-synthetic",),
        tenant="wrong",
        privacy="unknown",
    )
    assert admit(obj, "compat") == Verdict("change_event")
    assert admit(obj, "strict") == Verdict("change_event")
    assert admit(obj, "projection") == Verdict("change_event")
    note = record(ref="kh:synthetic.md#Part", kind="note", tenant="wrong")
    assert admit(note, "compat").reason == "kind"


def test_tombstone_precedes_all_profiles_and_contains_no_body() -> None:
    stone = Tombstone("mem:synthetic-1", "forgotten", NOW)
    obj = record(tombstone=stone, tenant="wrong")
    assert stone.ref == "mem:synthetic-1"
    assert not hasattr(stone, "body")
    assert not hasattr(stone, "text")
    for profile in ("compat", "strict", "projection"):
        assert admit(obj, profile) == Verdict("tombstone")


def compat_cases() -> list[MemoryMeta]:
    return [
        meta(),
        meta(tenant="other", privacy="unknown", source="other"),
        meta(privacy="unknown"),
        meta(source="other"),
        meta(status=None),
        meta(status="disputed", layer="anchor"),
        meta(superseded_by="synthetic-2"),
        meta(valid_to="not-a-date"),
        meta(valid_from="not-a-date"),
        meta(valid_from=(NOW + timedelta(days=1)).isoformat()),
        meta(valid_to=NOW.isoformat()),
        meta(is_stub=True, tier="cold"),
        meta(layer="anchor"),
    ]


def test_compat_matches_evaluate_reason_labels_weights_and_distribution() -> None:
    policy = FilterPolicy.compat_fts(tenant="tenant-a", source="vault", as_of=NOW)
    profile = AdmissionProfile(name="compat", tenant="tenant-a", source="vault", as_of=NOW)
    old_counts: Counter[str] = Counter()
    new_counts: Counter[str] = Counter()
    for old_meta in compat_cases():
        obj = record(
            tenant=old_meta.tenant,
            source=old_meta.source,
            privacy=old_meta.privacy,
            sensitivity_private=old_meta.sensitivity_private,
            status=old_meta.status,
            lifecycle=old_meta.lifecycle,
            superseded_by=old_meta.superseded_by,
            valid_from=old_meta.valid_from,
            valid_to=old_meta.valid_to,
            valid_until=old_meta.valid_until,
            created_at=old_meta.created_at,
            tier=old_meta.tier,
            is_stub=old_meta.is_stub,
            layer=old_meta.layer,
        )
        old = evaluate(old_meta, policy, now=NOW)
        new = admit(obj, profile)
        assert triple(new) == triple(old)
        old_counts[old.reason or "admitted"] += 1
        new_counts[new.reason or "admitted"] += 1
    assert new_counts == old_counts


def strict_cases() -> list[MemoryMeta]:
    return [
        meta(),
        meta(tenant="other"),
        meta(privacy="unknown"),
        meta(privacy="local-private"),
        meta(source="other"),
        meta(status="bad"),
        meta(status="disputed", layer="anchor"),
        meta(lifecycle_join="unjoined"),
        meta(lifecycle="retired"),
        meta(lifecycle="superseded"),
        meta(lifecycle="mystery"),
        meta(superseded_by="synthetic-2"),
        meta(valid_to="bad"),
        meta(valid_until=NOW - timedelta(seconds=1)),
        meta(meta_valid_to=NOW + timedelta(days=1)),
        meta(valid_from=NOW + timedelta(seconds=1)),
        meta(is_stub=True),
        meta(tier="cold"),
    ]


@pytest.mark.parametrize("include_retired", [False, True])
def test_strict_matches_evaluate(include_retired: bool) -> None:
    policy = FilterPolicy(
        tenant="tenant-a",
        privacy_clearance=frozenset({"none", "local-private"}),
        source="vault",
        include_retired=include_retired,
    )
    profile = AdmissionProfile(
        name="strict",
        tenant="tenant-a",
        clearance=frozenset({"none", "local-private"}),
        source="vault",
        include_retired=include_retired,
        now=NOW,
    )
    for old_meta in strict_cases():
        values = {
            field: getattr(old_meta, field)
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
                "lifecycle_join",
                "meta_valid_to",
            )
        }
        actual = admit(record(**values), profile)
        expected = evaluate(old_meta, policy, now=NOW)
        assert triple(actual) == triple(expected)


def projection_record(**changes: object) -> dict[str, object]:
    value: dict[str, object] = {
        "join_status": "ok",
        "is_stub": False,
        "tier": "hot",
        "privacy_class": "none",
        "tenant": "tenant-a",
        "lifecycle": "active",
        "status": "confirmed",
        "layer": "current",
        "valid_to": None,
        "valid_until": None,
        "superseded_by": None,
        "epistemic": None,
        "causal": None,
    }
    value.update(changes)
    return value


def projection_cases() -> list[dict[str, object]]:
    return [
        projection_record(),
        projection_record(join_status="unjoined", is_stub=True),
        projection_record(is_stub=True, privacy_class="unknown"),
        projection_record(tier="cold"),
        projection_record(privacy_class="local-private"),
        projection_record(privacy_class=None),
        projection_record(tenant="other"),
        projection_record(lifecycle=None),
        projection_record(valid_to="bad"),
        projection_record(lifecycle="retired"),
        projection_record(lifecycle="superseded"),
        projection_record(superseded_by="synthetic-2"),
        projection_record(valid_to=(NOW - timedelta(seconds=1)).isoformat()),
        projection_record(valid_to=NOW.isoformat()),
        projection_record(status="disputed", layer="consolidated"),
        projection_record(layer="anchor", epistemic="fact", causal="verified"),
    ]


@pytest.mark.parametrize("include_retired", [False, True])
def test_projection_resolve_matches_filter_decision_and_distribution(include_retired: bool) -> None:
    settings = FilterSettings(
        clearance=frozenset({"none", "local-private"}),
        tenants=frozenset({"tenant-a"}),
        include_retired=include_retired,
        now=NOW,
    )
    profile = AdmissionProfile(
        name="projection",
        stage="resolve",
        clearance=frozenset({"none", "local-private"}),
        tenants=frozenset({"tenant-a"}),
        include_retired=include_retired,
        now=NOW,
    )
    old_counts: Counter[str] = Counter()
    new_counts: Counter[str] = Counter()
    for old_record in projection_cases():
        obj = record(
            tenant=old_record["tenant"],
            # catalog-v1 §6.4 Legacy-value mapping: a legacy privacy_class=None means
            # "class not available" and is fed to admit as privacy="unknown".
            privacy="unknown"
            if old_record["privacy_class"] is None
            else old_record["privacy_class"],
            lifecycle=old_record["lifecycle"],
            join_status=old_record["join_status"],
            is_stub=old_record["is_stub"],
            tier=old_record["tier"],
            valid_to=old_record["valid_to"],
            valid_until=old_record["valid_until"],
            superseded_by=old_record["superseded_by"],
            status=old_record["status"],
            layer=old_record["layer"],
            epistemic=old_record["epistemic"],
            causal=old_record["causal"],
        )
        reason, labels = filter_decision(old_record, settings)
        verdict = admit(obj, profile)
        # catalog-v1 adds one documented privacy label; every legacy value still matches.
        privacy_label = (
            ("privacy:local-private",)
            if reason is None and old_record["privacy_class"] == "local-private"
            else ()
        )
        assert verdict == Verdict(reason, (*labels, *privacy_label), 1.0)
        old_counts[reason or "admitted"] += 1
        new_counts[verdict.reason or "admitted"] += 1
    assert new_counts == old_counts


def old_projection_input(record_value: dict[str, object]) -> tuple[object, ProjectionPolicy]:
    tags = tuple(record_value.get("tags") or ())
    doc = SimpleNamespace(
        tags=tags,
        type=record_value.get("type", "memory"),
        is_stub=record_value["is_stub"],
        tier=SimpleNamespace(value=record_value["tier"]),
    )
    policy = ProjectionPolicy(
        include_change_events=bool(record_value.get("include_change_events", False)),
        exclude_stubbed=True,
        exclude_tiers=("cold",),
        exclude_lifecycle=("retired",),
        skip_privacy=("local-private",),
    )
    return doc, policy


def test_projection_build_matches_skip_reason_and_distribution() -> None:
    cases = [
        projection_record(tags=()),
        projection_record(tags=("fleet_path:feedback-change-event-x",)),
        projection_record(is_stub=True),
        projection_record(tier="cold"),
        projection_record(join_status="unjoined"),
        projection_record(lifecycle="retired"),
        projection_record(lifecycle="archived"),
        projection_record(privacy_class="local-private"),
    ]
    old_counts: Counter[str] = Counter()
    new_counts: Counter[str] = Counter()
    for old_record in cases:
        doc, policy = old_projection_input(old_record)
        old_reason = _skip_reason(doc, old_record, policy)
        kind = "event" if old_record.get("tags") else "memory"
        obj = record(
            kind=kind,
            tags=old_record.get("tags", ()),
            type=old_record.get("type", "memory"),
            is_stub=old_record["is_stub"],
            tier=old_record["tier"],
            join_status=old_record["join_status"],
            lifecycle=old_record["lifecycle"],
            privacy=old_record["privacy_class"],
        )
        verdict = admit(
            obj,
            AdmissionProfile(
                name="projection",
                stage="build",
                include_change_events=policy.include_change_events,
                exclude_stubbed=policy.exclude_stubbed,
                exclude_tiers=policy.exclude_tiers,
                exclude_lifecycle=policy.exclude_lifecycle,
                skip_privacy=policy.skip_privacy,
            ),
        )
        assert verdict == Verdict(old_reason, (), 1.0)
        old_counts[old_reason or "admitted"] += 1
        new_counts[verdict.reason or "admitted"] += 1
    assert new_counts == old_counts


def test_local_private_cannot_enter_offhost_projection_even_if_caller_forgets() -> None:
    verdict = admit(
        record(privacy="local-private"),
        AdmissionProfile(name="projection", stage="build", off_host=True, skip_privacy=()),
    )
    assert verdict.reason == "privacy"


def test_projection_record_accounting_and_failed_status() -> None:
    projection = ProjectionRecord(
        name="synthetic",
        kind_set=("memory",),
        generation=3,
        built_at=NOW,
        authority_head="a" * 64,
        embedder_fingerprint="b" * 64,
        counts={"admitted": 2, "skipped": {"privacy": 1, "cold": 1}},
        status="ok",
    )
    projection.validate(4)
    with pytest.raises(ValueError, match="projection_accounting_mismatch"):
        projection.validate(5)
    failed = ProjectionRecord(
        name="synthetic",
        kind_set=("memory",),
        generation=4,
        built_at=NOW,
        authority_head="a" * 64,
        embedder_fingerprint="b" * 64,
        counts={"admitted": 0, "skipped": {}},
        status="failed",
    )
    assert failed.status == "failed"


def test_link_is_metadata_only_and_normalizes_refs() -> None:
    link = Link(
        relation="cites",
        src="mem:synthetic-1",
        dst="note:synthetic.md#Heading",
        src_kind="memory",
        dst_kind="note",
        origin="authored",
        weight=1.0,
        evidence=("mem:synthetic-2",),
        valid_from=None,
        valid_to=None,
        epistemic_max="fact",
    )
    assert link.dst == "kh:synthetic.md#Heading"
    assert link.evidence == ("mem:synthetic-2",)
    assert not hasattr(link, "body")


def test_authority_head_matches_existing_algorithm() -> None:
    files = [("b", b"second"), ("a", b"first")]
    meta_index = parse_meta_index({"items": [{"path": "synthetic", "lifecycle": "active"}]})
    assert authority_content_head(files, meta_index.items_sha256) == legacy_authority_content_head(
        files, meta_index
    )
    assert authority_content_head(files, None) == legacy_authority_content_head(files, None)


def test_embedder_fingerprint_formula_and_mismatch() -> None:
    expected = hashlib.sha256(b"model-x|v2|384|query synthetic|doc synthetic").hexdigest()
    value = embedder_fingerprint("model-x", "v2", 384, "query synthetic", "doc synthetic")
    assert value == expected
    assert check_embedder(value, value) is None
    assert check_embedder(value, "0" * 64) == "embedder_mismatch"


def test_invalid_records_fail_closed_without_content_in_reason() -> None:
    verdict = admit({"ref": "mem:synthetic-1", "kind": "memory", "tenant": object()}, "strict")
    assert verdict.reason in {"tenant", "missing_meta", "kind"}
    assert "object at" not in (verdict.reason or "")
    assert math.isfinite(verdict.weight)


def test_existing_default_functions_keep_their_legacy_results() -> None:
    old = evaluate(meta(status="disputed"), FilterPolicy.compat_fts(tenant="tenant-a"), now=NOW)
    assert triple(old) == (None, ("disputed",), 1.0)
    reason, labels = filter_decision(
        projection_record(layer="consolidated", epistemic="fact"),
        FilterSettings(tenants=frozenset({"tenant-a"}), now=NOW),
    )
    assert reason is None
    assert labels == ["consolidated", "epistemic:fact"]


@pytest.mark.parametrize("privacy", ["sensitive", "local-private"])
@pytest.mark.parametrize("stage", ["build", "resolve"])
def test_offhost_rejects_all_nonpublic_privacy(privacy: str, stage: str) -> None:
    profile = AdmissionProfile(
        name="projection",
        stage=stage,  # type: ignore[arg-type]
        off_host=True,
        clearance=frozenset({"none", "local-private", "unknown"}),
        skip_privacy=(),
    )
    verdict = admit(record(privacy=privacy), profile)
    expected = "privacy" if stage == "build" else "filtered_privacy"
    assert verdict.reason == expected


def test_offhost_rejects_unknown_sensitivity_tag() -> None:
    obj = record(privacy="public", tags=("sensitivity:secret",))
    profile = AdmissionProfile(name="projection", off_host=True)
    assert admit(obj, profile).reason == "privacy"


@pytest.mark.parametrize(
    "profile",
    [
        {"profile": "projection", "skip_privacy": "local-private"},
        {"profile": "projection", "exclude_tiers": "cold"},
        {"profile": "projection", "exclude_lifecycle": "retired"},
        {"profile": "projection", "include_change_events": "false"},
        {"profile": "projection", "now": datetime.now(UTC).replace(tzinfo=None)},
    ],
)
def test_profile_rejects_type_errors_instead_of_disabling_filters(
    profile: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        admit(record(privacy="local-private"), profile)


def test_profile_rejects_unknown_name_and_stage() -> None:
    with pytest.raises(ValueError):
        AdmissionProfile(name="strictt")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AdmissionProfile(name="projection", stage="other")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AdmissionProfile(name="strict", off_host=True)


def test_object_record_rejects_ref_kind_spoofing() -> None:
    with pytest.raises(ValueError, match="kind must agree"):
        ObjectRecord(ref="mem:synthetic-1", kind="note")
    with pytest.raises(ValueError, match="kind must agree"):
        ObjectRecord(ref="kh:synthetic.md#Part", kind="memory")
    event = ObjectRecord(
        ref="mem:synthetic-event",
        kind="event",
        tags=("fleet_path:feedback-change-event-synthetic",),
    )
    assert event.kind == "event"


def test_metadata_hashes_reject_body_uppercase_and_overlong_values() -> None:
    for bad in ("synthetic body\nsecond line", "x" * 100_000, "A" * 64, ""):
        with pytest.raises(ValueError):
            record(content_hash=bad)
        with pytest.raises(ValueError):
            ProjectionRecord(
                name="synthetic",
                kind_set=("memory",),
                generation=1,
                built_at=NOW,
                authority_head=bad,
                embedder_fingerprint="b" * 64,
                counts={"admitted": 0, "skipped": {}},
                status="ok",
            )
        with pytest.raises(ValueError):
            ProjectionRecord(
                name="synthetic",
                kind_set=("memory",),
                generation=1,
                built_at=NOW,
                authority_head="a" * 64,
                embedder_fingerprint=bad,
                counts={"admitted": 0, "skipped": {}},
                status="ok",
            )
    assert record(content_hash="c" * 64).content_hash == "c" * 64


def test_unknown_privacy_is_rejected_even_if_clearance_contains_unknown() -> None:
    obj = record(privacy="sensitive", lifecycle="active", join_status="ok")
    profile = AdmissionProfile(
        name="projection",
        stage="resolve",
        clearance=frozenset({"unknown"}),
        tenants=frozenset({"tenant-a"}),
        now=NOW,
    )
    assert admit(obj, profile).reason == "filtered_privacy"


@pytest.mark.parametrize("profile_name", ["compat", "strict"])
def test_local_private_label_compat_and_strict(profile_name: str) -> None:
    obj = record(privacy="local-private")
    profile = AdmissionProfile(
        name=profile_name,  # type: ignore[arg-type]
        tenant="tenant-a",
        clearance=frozenset({"none", "local-private"}),
        check_privacy=True,
        now=NOW,
    )
    verdict = admit(obj, profile)
    assert verdict.kept
    assert "privacy:local-private" in verdict.labels


def test_local_private_label_projection_resolve() -> None:
    obj = record(privacy="local-private", lifecycle="active", join_status="ok")
    profile = AdmissionProfile(
        name="projection",
        stage="resolve",
        clearance=frozenset({"none", "local-private"}),
        tenants=frozenset({"tenant-a"}),
        now=NOW,
    )
    verdict = admit(obj, profile)
    assert verdict.kept
    assert "privacy:local-private" in verdict.labels


def test_projection_build_empty_join_and_lifecycle_have_fixed_reasons() -> None:
    assert admit(record(join_status=""), "projection").reason == "unjoined"
    profile = AdmissionProfile(
        name="projection",
        stage="build",
        exclude_lifecycle=("",),
    )
    obj = record(join_status="ok", lifecycle="")
    assert admit(obj, profile).reason == "lifecycle"

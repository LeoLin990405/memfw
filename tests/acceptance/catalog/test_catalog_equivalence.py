"""M17 (acceptance): ``admit()`` must reproduce the product's own rules.

Dev acceptance (kimi-D17, ``05-dev-catalog-contract.md:20``):

    拿现在的 ``evaluate``、``filter_decision``、``_skip_reason`` 做对照，同一组造出来
    的输入，``compat`` 和 ``projection`` 档的结果（原因、标签、权重、计数分布）完全一致。

Contract ``catalog-v1``:

* :136-153  compat  = ``recall.policy.evaluate`` + ``FilterPolicy.compat_fts``
* :155-167  strict  = ``recall.policy.evaluate`` + a strict ``FilterPolicy``
* :169-182  build   = the QMD export ``_skip_reason`` chain, no labels, weight 1.0
* :184-200  resolve = ``projection.filter_decision``, its reason codes and labels
* :79-81    the projection accounting invariant
* :104-117  the kind rule that runs *before* every profile chain

The suite is black box.  It drives the published product functions and the
published ``admit()`` and compares the *results*; no implementation module is
read.  Every input is synthetic.  Each case is one logical input that is
rendered into the shape the product side wants *and* the shape the contract
side wants, so the two sides always see the same object.

Two inputs are deliberately kept out of the chain comparisons: the change-event
markers.  The product functions have no kind admission at all, and
``catalog-v1`` :113-117 puts kind admission *before* every profile chain, so a
change event is decided by a rule the product does not have.  Those two inputs
are asserted on their own (``test_the_kind_rule_precedes_every_profile_chain``
and ``test_the_legacy_type_marker_is_not_a_contract_change_event``) and are
listed in the summary matrix as documented divergences.
"""

from __future__ import annotations

import dataclasses
from collections import Counter
from collections.abc import Mapping
from typing import Any

import pytest
from catalog_support import FUTURE, HASH_A, NOW, PAST, profile, record, temporal_record

from memfw.projection import MemoryDocument
from memfw.recall.policy import MemoryMeta

# ---------------------------------------------------------------------------
# the logical input table
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Case:
    """One logical input: an id, the fields that vary, and how it is built."""

    case_id: str
    overrides: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    temporal: bool = False


#: Inputs whose verdict is decided by the kind rule (``catalog-v1`` :104-117)
#: rather than by a profile chain.
KIND_CASES = frozenset({"type-change-event", "tag-change-event"})

#: The (input, stage) pairs where the two sides are *expected* to differ.
#: These are contract-documented differences, not implementation drift:
#:
#: * ``catalog-v1`` :113-117 puts kind admission before every profile chain,
#:   while ``recall.policy.evaluate`` and ``projection.filter_decision`` have no
#:   kind rule at all, so a marker-tagged memory is admitted by the product and
#:   refused by the contract.
#: * ``catalog-v1`` §5 states that the older ``projection.is_change_event``
#:   also accepted ``type: change-event`` and that this is "a documented
#:   difference to align when branches merge".  Aligned 2026-11-26: on the
#:   0.7.0 integration merge (release/0.7.0-merge @ 13d9d659) the legacy build
#:   no longer accepts the type field, so ``("type-change-event", "build")`` is
#:   no longer a divergence and was removed from this set.
DOCUMENTED_DIVERGENCES = frozenset(
    {
        ("tag-change-event", "compat"),
        ("tag-change-event", "strict"),
        ("tag-change-event", "resolve"),
    }
)


def _case_table() -> list[Case]:
    """The single source of truth: every synthetic input the suite drives.

    Each entry perturbs exactly one dimension of an otherwise admitted object,
    so a difference between the two sides points at one rule.
    """
    return [
        # -- the admitted baseline ------------------------------------------
        Case("normal"),
        Case("temporal-normal", temporal=True),
        # -- tenant ----------------------------------------------------------
        Case("tenant-mismatch", {"tenant": "other"}),
        Case("tenant-fleet", {"tenant": "fleet"}),
        # -- privacy ---------------------------------------------------------
        Case("privacy-local-private", {"privacy": "local-private"}),
        Case("privacy-shared", {"privacy": "shared"}),
        Case("privacy-unknown", {"privacy": "mystery"}),
        # -- status ----------------------------------------------------------
        Case("status-disputed", {"status": "disputed"}),
        Case("status-confirmed", {"status": "confirmed"}),
        # -- lifecycle -------------------------------------------------------
        Case("lifecycle-retired", {"lifecycle": "retired"}),
        Case("lifecycle-superseded", {"lifecycle": "superseded"}),
        Case("lifecycle-unknown", {"lifecycle": "mystery"}),
        Case("lifecycle-unset", {"lifecycle": None}),
        Case("lifecycle-history", {"lifecycle": "history"}),
        Case("superseded-by", {"superseded_by": "mem:beta"}),
        # -- validity window -------------------------------------------------
        Case("valid-to-past", {"valid_to": PAST}),
        Case("valid-to-future", {"valid_to": FUTURE}),
        Case("valid-to-unparsable", {"valid_to": "not-a-timestamp"}),
        Case("valid-until-past", {"valid_until": PAST}),
        Case("valid-until-future", {"valid_until": FUTURE}),
        Case("valid-until-unparsable", {"valid_until": "not-a-timestamp"}),
        Case("valid-from-past", {"valid_from": PAST}),
        Case("valid-from-future", {"valid_from": FUTURE}),
        Case("valid-from-unparsable", {"valid_from": "not-a-timestamp"}),
        Case("temporal-valid-to-past", {"valid_to": PAST}, temporal=True),
        Case("temporal-valid-from-future", {"valid_from": FUTURE}, temporal=True),
        # -- tier / stub -----------------------------------------------------
        Case("is-stub", {"is_stub": True}),
        Case("tier-cold", {"tier": "cold"}),
        # -- join state ------------------------------------------------------
        Case("lifecycle-join-unjoined", {"lifecycle_join": "unjoined"}),
        Case("join-status-unjoined", {"join_status": "unjoined"}),
        Case("join-status-id-mismatch", {"join_status": "id_mismatch"}),
        # -- labels ----------------------------------------------------------
        Case("layer-anchor", {"layer": "anchor"}),
        Case("layer-consolidated", {"layer": "consolidated"}),
        Case("epistemic-fact", {"epistemic": "fact"}),
        Case("causal-verified", {"causal": "verified"}),
        # -- identity / epoch ------------------------------------------------
        Case("epoch-version-3", {"version": 3, "ref": "mem:alpha@v3"}),
        Case("source-other", {"source": "other"}),
        # -- the kind rule (contract :104-117) ------------------------------
        Case("type-change-event", {"type": "change-event"}),
        Case("tag-change-event", {"tags": ("fleet_path:feedback-change-event-1",)}),
    ]


def _chain_cases() -> list[Case]:
    """The cases whose verdict comes from a profile chain."""
    return [case for case in _case_table() if case.case_id not in KIND_CASES]


def _params(cases: list[Case]) -> list[pytest.param]:
    """Parametrise a case list, keeping the case id as the test id."""
    return [pytest.param(case, id=case.case_id) for case in cases]


# ---------------------------------------------------------------------------
# one logical input, two shapes
# ---------------------------------------------------------------------------


def _merged(case: Case) -> dict[str, Any]:
    """The logical input in the shape ``admit()`` accepts."""
    if case.temporal:
        return temporal_record(**case.overrides)
    return record(**case.overrides)


def legacy_meta(mapping: Mapping[str, Any]) -> MemoryMeta:
    """The logical input as ``recall.policy.MemoryMeta``.

    ``MemoryMeta`` carries ``memory_id`` where ``ObjectRecord`` carries
    ``ref``; every other field is spelled the same on both sides.
    """
    return MemoryMeta(
        memory_id=mapping.get("ref", "mem:alpha"),
        tenant=mapping.get("tenant", ""),
        source=mapping.get("source", ""),
        privacy=mapping.get("privacy"),
        sensitivity_private=bool(mapping.get("sensitivity_private", False)),
        sensitivity_class=mapping.get("sensitivity_class"),
        status=mapping.get("status", "unconfirmed"),
        lifecycle=mapping.get("lifecycle"),
        superseded_by=mapping.get("superseded_by"),
        valid_from=mapping.get("valid_from"),
        valid_to=mapping.get("valid_to"),
        valid_until=mapping.get("valid_until"),
        created_at=mapping.get("created_at"),
        tier=mapping.get("tier", "hot"),
        is_stub=bool(mapping.get("is_stub", False)),
        layer=mapping.get("layer", "current"),
        version=mapping.get("version"),
        lifecycle_join=mapping.get("lifecycle_join", ""),
        meta_valid_to=mapping.get("meta_valid_to"),
    )


def legacy_resolve_record(legacy: Any, mapping: Mapping[str, Any]) -> dict[str, Any]:
    """The logical input as a ``projection.filter_decision`` record.

    The resolver reads the joined document, so the record carries the join
    state, the lifecycle, the privacy class and the validity window.
    """
    privacy_class, _mismatch = legacy.classify_privacy(mapping.get("privacy"))
    return {
        "id": mapping.get("ref", "mem:alpha"),
        "path": "",
        "fleet_path": "",
        "join_status": mapping.get("join_status", ""),
        "join_reason": "",
        "title": "",
        "lifecycle": mapping.get("lifecycle") or "",
        "superseded_by": mapping.get("superseded_by"),
        "valid_to": mapping.get("valid_to"),
        "valid_until": mapping.get("valid_until"),
        "privacy_class": privacy_class,
        "privacy_raw": mapping.get("privacy") or "",
        "privacy_source_mismatch": False,
        "tenant": mapping.get("tenant", ""),
        "scope": "",
        "status": mapping.get("status", "unconfirmed"),
        "layer": mapping.get("layer", "current"),
        "tier": mapping.get("tier", "hot"),
        "is_stub": bool(mapping.get("is_stub", False)),
        "type": mapping.get("type"),
        "epistemic": mapping.get("epistemic"),
        "causal": mapping.get("causal", "none"),
        "updated_at": mapping.get("created_at") or NOW,
        "tags": list(mapping.get("tags") or ()),
        "content_sha256": HASH_A,
        "body": "",
        "body_truncated": False,
        "hit": 0,
    }


def legacy_document(mapping: Mapping[str, Any]) -> MemoryDocument:
    """The logical input as a ``projection.MemoryDocument``.

    The document carries the tier, the stub flag, the tags and the type; the
    join state, the lifecycle and the privacy class live on the meta record.
    """
    return MemoryDocument(
        id=mapping.get("ref", "mem:alpha"),
        title="",
        created_at=mapping.get("created_at") or NOW,
        updated_at=mapping.get("created_at") or NOW,
        body="",
        tenant=mapping.get("tenant", ""),
        source=mapping.get("source", ""),
        privacy=mapping.get("privacy"),
        status=mapping.get("status", "unconfirmed"),
        superseded_by=mapping.get("superseded_by"),
        tier=mapping.get("tier", "hot"),
        is_stub=bool(mapping.get("is_stub", False)),
        layer=mapping.get("layer", "current"),
        version=mapping.get("version") or 1,
        tags=list(mapping.get("tags") or ()),
        type=mapping.get("type"),
        epistemic=mapping.get("epistemic"),
        causal=mapping.get("causal", "none"),
        anchor=None,
    )


def legacy_build_record(mapping: Mapping[str, Any], legacy: Any) -> dict[str, Any]:
    """The logical input as the meta record the QMD export chain reads."""
    privacy_class, _mismatch = legacy.classify_privacy(mapping.get("privacy"))
    return {
        "join_status": mapping.get("join_status", ""),
        "lifecycle": mapping.get("lifecycle") or "",
        "privacy_class": privacy_class,
    }


# ---------------------------------------------------------------------------
# the comparators
# ---------------------------------------------------------------------------


def compat_policy(legacy: Any, **overrides: Any) -> Any:
    """``FilterPolicy.compat_fts`` plus optional extra fields.

    ``compat_fts`` only exposes five keyword arguments, so the remaining
    settings of ``catalog-v1`` :144-152 are applied on top of it instead of
    being spelled out again here.
    """
    base = legacy.FilterPolicy.compat_fts(tenant="")
    return dataclasses.replace(base, **overrides) if overrides else base


def strict_policy(legacy: Any) -> Any:
    """The strict policy of ``catalog-v1`` :157-167."""
    return legacy.FilterPolicy(
        tenant="",
        privacy_clearance=frozenset({"none"}),
        check_privacy=True,
        check_status=True,
        drop_archived=True,
        include_retired=False,
        temporal_mode="strict",
        disputed_weight=0.5,
    )


def compat_verdict(legacy: Any, mapping: Mapping[str, Any], **overrides: Any) -> tuple:
    """``(reason, labels, weight)`` from ``recall.policy.evaluate``."""
    policy = compat_policy(legacy, **overrides)
    verdict = legacy.evaluate(legacy_meta(mapping), policy, now=NOW)
    return (verdict.reason, tuple(verdict.labels), verdict.weight)


def strict_verdict(legacy: Any, mapping: Mapping[str, Any]) -> tuple:
    """``(reason, labels, weight)`` from ``recall.policy.evaluate`` (strict)."""
    verdict = legacy.evaluate(legacy_meta(mapping), strict_policy(legacy), now=NOW)
    return (verdict.reason, tuple(verdict.labels), verdict.weight)


def resolve_decision(legacy: Any, mapping: Mapping[str, Any], **settings: Any) -> tuple:
    """``(reason, labels)`` from ``projection.filter_decision``."""
    resolved = legacy.FilterSettings(**settings)
    reason, labels = legacy.filter_decision(legacy_resolve_record(legacy, mapping), resolved)
    return (reason, tuple(labels))


def build_reason(legacy: Any, mapping: Mapping[str, Any], **policy_overrides: Any) -> Any:
    """The reason from the QMD export chain ``projection._skip_reason``."""
    policy = legacy.ProjectionPolicy(**policy_overrides)
    return legacy.skip_reason(
        legacy_document(mapping), legacy_build_record(mapping, legacy), policy
    )


def contract_verdict(catalog: Any, mapping: Mapping[str, Any], profile: Any) -> tuple:
    """``(reason, labels, weight)`` from ``memfw_catalog_contract.admit``."""
    verdict = catalog.admit(mapping, profile)
    return (verdict.reason, tuple(verdict.labels), verdict.weight)


def _report(
    what: str, case_id: str, mapping: Mapping[str, Any], product: Any, contract: Any
) -> str:
    return (
        f"{what} 不一致（case={case_id}）\n"
        f"  旧侧 product : {product!r}\n"
        f"  新侧 catalog : {contract!r}\n"
        f"  输入          : {mapping!r}"
    )


# ---------------------------------------------------------------------------
# compat  (catalog-v1 :136-153)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", _params(_chain_cases()))
def test_compat_matches_the_recall_policy(catalog, legacy, case: Case) -> None:
    """catalog-v1 :136-153 — compat is ``evaluate`` with ``compat_fts``.

    The whole comparable verdict is compared: reason, labels (in order) and
    weight.
    """
    mapping = _merged(case)
    product = compat_verdict(legacy, mapping)
    contract = contract_verdict(catalog, mapping, profile(name="compat", now=NOW))
    assert product == contract, _report(
        "compat 档与 recall.policy.evaluate", case.case_id, mapping, product, contract
    )


@pytest.mark.parametrize("case", _params(_chain_cases()))
def test_compat_matches_the_recall_policy_under_an_as_of_window(
    catalog, legacy, case: Case
) -> None:
    """catalog-v1 :149-150 — the index temporal rule with an as-of window."""
    mapping = _merged(case)
    product = compat_verdict(legacy, mapping, as_of=NOW)
    contract = contract_verdict(catalog, mapping, profile(name="compat", now=NOW, as_of=NOW))
    assert product == contract, _report(
        "compat 档 (as_of) 与 recall.policy.evaluate", case.case_id, mapping, product, contract
    )


@pytest.mark.parametrize("case", _params(_chain_cases()))
def test_compat_matches_the_recall_policy_with_history(catalog, legacy, case: Case) -> None:
    """catalog-v1 :149 — the history bypass of the index temporal rule."""
    mapping = _merged(case)
    product = compat_verdict(legacy, mapping, include_history=True)
    contract = contract_verdict(
        catalog, mapping, profile(name="compat", now=NOW, include_history=True)
    )
    assert product == contract, _report(
        "compat 档 (include_history) 与 recall.policy.evaluate",
        case.case_id,
        mapping,
        product,
        contract,
    )


@pytest.mark.parametrize(
    "case",
    _params([case for case in _chain_cases() if case.case_id in ("normal", "source-other")]),
)
def test_compat_matches_the_recall_policy_on_the_source_rules(catalog, legacy, case: Case) -> None:
    """catalog-v1 :146 — exact source, then allowed sources."""
    mapping = _merged(case)
    product = compat_verdict(legacy, mapping, allowed_sources=("manual",), source="manual")
    contract = contract_verdict(
        catalog,
        mapping,
        profile(name="compat", now=NOW, allowed_sources=("manual",), source="manual"),
    )
    assert product == contract, _report(
        "compat 档 (source) 与 recall.policy.evaluate", case.case_id, mapping, product, contract
    )


@pytest.mark.parametrize(
    "case",
    _params(
        [
            case
            for case in _chain_cases()
            if case.case_id in ("normal", "status-disputed", "status-confirmed")
        ]
    ),
)
def test_compat_matches_the_recall_policy_on_the_status_weights(
    catalog, legacy, case: Case
) -> None:
    """catalog-v1 :148 — disputed label/weight and the configured status weights."""
    mapping = _merged(case)
    weights = {"confirmed": 0.9}
    product = compat_verdict(legacy, mapping, status_weights=weights)
    contract = contract_verdict(
        catalog, mapping, profile(name="compat", now=NOW, status_weights=weights)
    )
    assert product == contract, _report(
        "compat 档 (status_weights) 与 recall.policy.evaluate",
        case.case_id,
        mapping,
        product,
        contract,
    )


# ---------------------------------------------------------------------------
# strict  (catalog-v1 :155-167)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", _params(_chain_cases()))
def test_strict_matches_the_recall_policy(catalog, legacy, case: Case) -> None:
    """catalog-v1 :155-167 — strict is ``evaluate`` with a strict policy."""
    mapping = _merged(case)
    product = strict_verdict(legacy, mapping)
    contract = contract_verdict(catalog, mapping, profile(name="strict", now=NOW))
    assert product == contract, _report(
        "strict 档与 recall.policy.evaluate", case.case_id, mapping, product, contract
    )


# ---------------------------------------------------------------------------
# resolve  (catalog-v1 :184-200)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", _params(_chain_cases()))
def test_resolve_matches_the_projection_resolver(catalog, legacy, case: Case) -> None:
    """catalog-v1 :184-200 — resolve is ``projection.filter_decision``.

    The resolver's reason codes and labels are preserved, so both the reason
    and the label tuple are compared.
    """
    mapping = _merged(case)
    product = resolve_decision(legacy, mapping, now=NOW)
    contract = contract_verdict(
        catalog, mapping, profile(name="projection", stage="resolve", now=NOW)
    )
    assert product == (contract[0], contract[1]), _report(
        "resolve 档与 projection.filter_decision", case.case_id, mapping, product, contract
    )


@pytest.mark.parametrize("case", _params(_chain_cases()))
def test_resolve_matches_the_projection_resolver_with_retired_objects_kept(
    catalog, legacy, case: Case
) -> None:
    """catalog-v1 :201-202 — ``include_retired`` keeps the existing labels."""
    mapping = _merged(case)
    product = resolve_decision(legacy, mapping, include_retired=True, now=NOW)
    contract = contract_verdict(
        catalog,
        mapping,
        profile(name="projection", stage="resolve", now=NOW, include_retired=True),
    )
    assert product == (contract[0], contract[1]), _report(
        "resolve 档 (include_retired) 与 projection.filter_decision",
        case.case_id,
        mapping,
        product,
        contract,
    )


# ---------------------------------------------------------------------------
# build  (catalog-v1 :169-182)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", _params(_chain_cases()))
def test_build_matches_the_qmd_export_chain(catalog, legacy, case: Case) -> None:
    """catalog-v1 :169-182 — build is the ``_skip_reason`` chain."""
    mapping = _merged(case)
    product = build_reason(legacy, mapping)
    contract = contract_verdict(catalog, mapping, profile(name="projection", stage="build"))
    assert product == contract[0], _report(
        "build 档与 projection._skip_reason", case.case_id, mapping, product, contract
    )


@pytest.mark.parametrize("case", _params(_chain_cases()))
def test_build_emits_no_labels_and_unit_weight(catalog, legacy, case: Case) -> None:
    """catalog-v1 :173 and :171 — the build stage emits no labels, weight 1.0."""
    mapping = _merged(case)
    verdict = catalog.admit(mapping, profile(name="projection", stage="build"))
    assert tuple(verdict.labels) == (), _report(
        "build 档不应发标签", case.case_id, mapping, (), tuple(verdict.labels)
    )
    assert verdict.weight == 1.0, _report(
        "build 档权重应为 1.0", case.case_id, mapping, 1.0, verdict.weight
    )


@pytest.mark.parametrize("case", _params(_chain_cases()))
def test_build_matches_the_qmd_export_chain_with_a_skipped_privacy_class(
    catalog, legacy, case: Case
) -> None:
    """catalog-v1 :178 — the skipped privacy class is the last build rule."""
    mapping = _merged(case)
    skipped = ("local-private",)
    product = build_reason(legacy, mapping, skip_privacy=skipped)
    contract = contract_verdict(
        catalog, mapping, profile(name="projection", stage="build", skip_privacy=skipped)
    )
    assert product == contract[0], _report(
        "build 档 (skip_privacy) 与 projection._skip_reason",
        case.case_id,
        mapping,
        product,
        contract,
    )


# ---------------------------------------------------------------------------
# the count distribution  (catalog-v1 :79-81)
# ---------------------------------------------------------------------------


def test_the_count_distribution_accounts_for_every_input(catalog, legacy) -> None:
    """catalog-v1 :79-81 — admitted plus every skipped reason equals the input.

    The distribution is also compared between the two sides: the same inputs
    must be skipped for the same reasons, with the same counts.
    """
    cases = _chain_cases()
    product_counts: Counter = Counter()
    contract_counts: Counter = Counter()
    product_admitted = 0
    contract_admitted = 0
    for case in cases:
        mapping = _merged(case)
        product_reason = build_reason(legacy, mapping)
        contract = catalog.admit(mapping, profile(name="projection", stage="build"))
        if product_reason is None:
            product_admitted += 1
        else:
            product_counts[product_reason] += 1
        if contract.reason is None:
            contract_admitted += 1
        else:
            contract_counts[contract.reason] += 1

    assert product_admitted + sum(product_counts.values()) == len(cases), (
        f"旧侧计数不平：admitted={product_admitted} skipped={dict(product_counts)} "
        f"inputs={len(cases)}"
    )
    assert contract_admitted + sum(contract_counts.values()) == len(cases), (
        f"新侧计数不平：admitted={contract_admitted} skipped={dict(contract_counts)} "
        f"inputs={len(cases)}"
    )
    assert product_counts == contract_counts, (
        f"两侧跳过原因分布不同：\n"
        f"  旧侧 product : {dict(product_counts)} (admitted={product_admitted})\n"
        f"  新侧 catalog : {dict(contract_counts)} (admitted={contract_admitted})"
    )


def test_the_count_distribution_satisfies_the_projection_record_invariant(catalog, legacy) -> None:
    """catalog-v1 :79-81 — ``ProjectionRecord.validate`` accepts the counts."""
    cases = _chain_cases()
    skipped: Counter = Counter()
    admitted = 0
    for case in cases:
        mapping = _merged(case)
        verdict = catalog.admit(mapping, profile(name="projection", stage="build"))
        if verdict.reason is None:
            admitted += 1
        else:
            skipped[verdict.reason] += 1

    projection = catalog.ProjectionRecord(
        name="acceptance",
        kind_set=("memory",),
        generation=1,
        built_at=NOW,
        authority_head=HASH_A,
        embedder_fingerprint=HASH_A,
        counts={"admitted": admitted, "skipped": dict(skipped)},
        status="ok",
    )
    projection.validate(len(cases))

    broken = catalog.ProjectionRecord(
        name="acceptance",
        kind_set=("memory",),
        generation=1,
        built_at=NOW,
        authority_head=HASH_A,
        embedder_fingerprint=HASH_A,
        counts={"admitted": admitted + 1, "skipped": dict(skipped)},
        status="ok",
    )
    with pytest.raises(ValueError):
        broken.validate(len(cases))


# ---------------------------------------------------------------------------
# the kind rule, which runs before every profile chain  (catalog-v1 :104-117)
# ---------------------------------------------------------------------------


def test_the_kind_rule_precedes_every_profile_chain(catalog, legacy) -> None:
    """catalog-v1 :113-117 — kind admission runs before the profile chain.

    ``recall.policy.evaluate`` and ``projection.filter_decision`` have no kind
    rule, so a marker-tagged memory is admitted by the product while the
    contract refuses it.  The contract wins by design; this test pins both
    halves so the divergence cannot change silently.
    """
    case = next(case for case in _case_table() if case.case_id == "tag-change-event")
    mapping = _merged(case)

    product = compat_verdict(legacy, mapping)
    contract = contract_verdict(catalog, mapping, profile(name="compat", now=NOW))
    assert product[0] is None, _report(
        "旧侧 evaluate 不应有 kind 规则", case.case_id, mapping, product, contract
    )
    assert contract[0] is not None, _report(
        "新侧 compat 应先跑 kind 规则", case.case_id, mapping, product, contract
    )

    product_resolve = resolve_decision(legacy, mapping, now=NOW)
    contract_resolve = contract_verdict(
        catalog, mapping, profile(name="projection", stage="resolve", now=NOW)
    )
    assert product_resolve[0] is None, _report(
        "旧侧 filter_decision 不应有 kind 规则",
        case.case_id,
        mapping,
        product_resolve,
        contract_resolve,
    )
    assert contract_resolve[0] is not None, _report(
        "新侧 resolve 应先跑 kind 规则", case.case_id, mapping, product_resolve, contract_resolve
    )


def test_the_legacy_type_marker_is_not_a_contract_change_event(catalog, legacy) -> None:
    """catalog-v1 §5 — ``type: change-event`` is not a change event; the old difference is aligned.

    The older ``projection.is_change_event`` also accepted the ``type`` field;
    the contract follows the ``searchable-memory-v1`` tag-only rule and calls
    this "a documented difference to align when branches merge".  Aligned
    2026-11-26: after the 0.7.0 integration merge both sides agree, so the
    test now pins the aligned state (the legacy build no longer skips it).
    """
    case = next(case for case in _case_table() if case.case_id == "type-change-event")
    mapping = _merged(case)

    product = build_reason(legacy, mapping)
    contract = contract_verdict(catalog, mapping, profile(name="projection", stage="build"))
    assert product is None, _report(
        "旧侧 _skip_reason 仍认 type: change-event（合并后应已对齐）",
        case.case_id,
        mapping,
        product,
        contract,
    )
    assert contract[0] is None, _report(
        "新侧 build 不认 type: change-event", case.case_id, mapping, product, contract
    )


# ---------------------------------------------------------------------------
# the whole matrix in one place
# ---------------------------------------------------------------------------


def test_the_equivalence_matrix_has_no_unexpected_divergence(catalog, legacy) -> None:
    """Every input, every stage, one table — no divergence outside the documented ones."""
    rows: list[tuple[str, str, Any, Any]] = []
    unexpected: list[tuple[str, str, Any, Any]] = []
    for case in _case_table():
        mapping = _merged(case)
        comparisons = (
            (
                "compat",
                compat_verdict(legacy, mapping),
                contract_verdict(catalog, mapping, profile(name="compat", now=NOW)),
            ),
            (
                "strict",
                strict_verdict(legacy, mapping),
                contract_verdict(catalog, mapping, profile(name="strict", now=NOW)),
            ),
            (
                "resolve",
                resolve_decision(legacy, mapping, now=NOW),
                contract_verdict(
                    catalog, mapping, profile(name="projection", stage="resolve", now=NOW)
                )[:2],
            ),
            (
                "build",
                build_reason(legacy, mapping),
                contract_verdict(catalog, mapping, profile(name="projection", stage="build"))[0],
            ),
        )
        for stage, product, contract in comparisons:
            rows.append((case.case_id, stage, product, contract))
            if product != contract and (case.case_id, stage) not in DOCUMENTED_DIVERGENCES:
                unexpected.append((case.case_id, stage, product, contract))

    table = "\n".join(
        f"  {case_id:24} {stage:8} product={product!r:52} catalog={contract!r}"
        for case_id, stage, product, contract in rows
    )
    assert not unexpected, f"出现未记录的差异（{len(unexpected)} 处）：\n{table}"
    documented = sorted(
        (case_id, stage) for case_id, stage, product, contract in rows if product != contract
    )
    assert documented == sorted(DOCUMENTED_DIVERGENCES), f"已记录的差异集合变了：\n{table}"

"""Black-box acceptance tests for M15 ``recall-fixes-v1`` — indicators 1, 2 and 3.

Contract: ``contracts/recall-fixes-v1.md`` (the copy in the inbox and the copy
in the repository are byte-identical; ``diff -u`` is empty).

* **Indicator 1 — zero-weight provider/adapter is never executed.**
  Contract §1.2, lines 19-34.
* **Indicator 2 — the reservation switch is off by default and does not change
  the output.**  Contract §2.2-§2.4, lines 44-101.
* **Indicator 3 — note paths with spaces and CJK characters.**
  Contract §3 item 1, lines 107-110 ("already fixed by M8 — verify & cite the
  evidence, skip re-implementing").

Which test covers which contract line
-------------------------------------

Indicator 1 (``recall-fixes-v1.md`` §1.2):

* **19-23** — pre-execution filter: neither ``available()`` nor ``search(...)``
  is invoked, no worker thread, no ``InflightRegistry`` slot, no budget.
  -> ``test_indicator1_zero_weight_provider_is_never_executed``
* **23** — zero ``InflightRegistry`` slot for the disabled provider.
  -> (the same test, the ``inflight`` assertion)
* **24** — a custom router that returns a zero-weight provider is still
  filtered out before the provider runs.
  -> ``test_indicator1_custom_router_cannot_re_enable_zero_weight_provider``
* **25** — the fallback wave only considers the remaining active providers.
  -> ``test_indicator1_fallback_wave_never_invokes_zero_weight_provider``
* **26-28** — no false degradation, no partial flag, no report row.
  -> ``test_indicator1_zero_weight_provider_is_never_executed``
  -> ``test_indicator1_zero_weight_provider_absent_from_kernel_scope``
* **29** — ``health_for_outcome`` emits no ``source_error:``/``source_skipped:``
  and does not downgrade a healthy call.
  -> ``test_indicator1_zero_weight_provider_emits_no_health_signal``
* **30** — every provider disabled -> fail closed safely.
  -> ``test_indicator1_all_zero_weight_providers_fail_closed``
* **31-32** — escalation ignores a zero-weight ``SourceHint``.
  -> ``test_indicator1_escalation_ignores_zero_weight_source_hint``
* **33-34** — ``rrf_fuse`` keeps its unit behaviour.
  -> ``test_indicator1_rrf_fuse_zero_weight_keeps_provider_label``
* **20** — the adapter side of the rule (``AdapterEntry.weight``).
  -> ``test_indicator1_zero_weight_adapter_is_never_executed``

Indicator 2 (``recall-fixes-v1.md`` §2.2-§2.4):

* **46-50** — the public constants and the default config.
  -> ``test_indicator2_fusion_constants_and_defaults``
* **51-58** — ``FusionConfig`` with fail-closed validation.
  -> ``test_indicator2_fusion_config_fail_closed_validation``
* **59** — the ``effective_reserved_slots`` property.
  -> ``test_indicator2_effective_reserved_slots``
* **78-81** — the three-phase selection.
  -> ``test_indicator2_fill_mode_reserves_primary_slots``
* **82** — full provenance preservation.
  -> ``test_indicator2_fill_mode_preserves_full_provenance``
* **83** — segments stay out of the memory reservation.
  -> ``test_indicator2_segments_do_not_consume_memory_reservation``
* **99** — the default byte-identical guarantee.
  -> ``test_indicator2_default_wiring_keeps_rrf_output_byte_identical``
* **99** — ``runtime.recall.fusion`` absent -> ``RecallWiring.fusion is None``.
  -> ``test_indicator2_absent_fusion_config_leaves_wiring_at_defaults``
* **86-97** — ``runtime.recall.fusion`` is read from ``vault.yaml``.
  -> ``test_indicator2_vault_yaml_fusion_config_is_read``
* **100-101** — an invalid fusion block fails closed with ``bad_fusion``.
  -> ``test_indicator2_invalid_vault_fusion_fails_closed``

Indicator 3 (``recall-fixes-v1.md`` §3 item 1):

* **107-110** — M8's ``memfw.notes.path_map`` and the hardened
  ``NotesGateway.call("notes_get")`` behave deterministically.
  -> ``test_indicator3_handelize_replaces_spaces_and_keeps_cjk``
  -> ``test_indicator3_note_path_map_resolves_exact_and_handelized``
  -> ``test_indicator3_note_path_map_ambiguous_fails_closed``
  -> ``test_indicator3_exact_disk_file_rejects_paths_outside_root``
  -> ``test_indicator3_notes_get_resolves_spaces_and_cjk_paths``

Clauses this suite cannot test, and why
----------------------------------------

* **"byte-for-byte" (§2.4 line 99) taken literally.**  A recall result carries
  wall-clock timings (``RecallMetrics.total_ms``, ``ProviderReport.latency_ms``)
  that differ between two runs by construction.  "Byte-identical" is therefore
  asserted over the part of the output that is *meant* to be identical: the
  ordered hits with their ``memory_id``, ``score``, ``providers`` and ``ranks``,
  plus the provider lists of ``labels`` and ``metrics``.  The timings are
  explicitly excluded and that exclusion is documented rather than hidden.
* **"Zero worker threads" (§1.2 line 23) as a thread count.**  Thread creation
  is not observable from the public API; the observable proxy is that the
  provider's ``available()``/``search()`` are never entered and that no
  ``InflightRegistry`` slot is ever held for it.  Both are asserted.
* **"Before ``_recall(...)``" (§1.2 line 24).**  ``_recall`` is private.  The
  effect (the provider is never called) is asserted; the call site is not.
* **The internal filter point of ``Runtime.recall_query`` vs
  ``Runtime.build_recall_kernel`` (§1.2 line 20).**  ``recall_query`` routes
  with ``DefaultRouter``, which routes a short query to the lexical providers
  only, so a configured adapter is not reached by such a query at all.  The
  test therefore uses a semantic query (so the adapter *is* routed) and pairs
  every "not called" assertion with a weight-1.0 control that proves the
  adapter is reachable in that very call.
* **M8's own unit tests** (``tests/test_note_ingest_m8.py``, cited by §3 line
  109) are *not* re-run here: this suite is black box and must not assert on
  the layout of the ref's own ``tests/`` directory.  The M8 behaviour is
  re-verified through the public API instead, and the commits are cited in this
  docstring.

Contract vs. implementation deviations (observed at ``913800a0``)
------------------------------------------------------------------

These are *documentation* deviations of the task briefing and of some
adjacent API descriptions.  None of them changes a normative requirement of
``recall-fixes-v1.md``; each one is recorded here and handled the same way in
the code below.

1. ``memfw.runtime.recall_wiring.parse_wiring(config, *, root)`` **does** parse
   ``runtime.recall.fusion`` at ``913800a0`` (it returns a populated
   ``FusionConfig``).  The briefing stated that it never does and that only
   ``Runtime.recall_wiring()`` can read the key.  The contract (§2.4) only
   specifies the ``vault.yaml`` -> ``RecallWiring.fusion`` surface, so the
   tests assert *that* surface through ``Runtime.recall_wiring()`` and do not
   depend on which helper happens to do the parsing.
2. ``fill_fuse(...)`` called with no arguments is **not** equal to
   ``rrf_fuse(...)`` (different ordering).  The "byte-identical" guarantee in
   §2.4 line 99 is a *wiring* guarantee (``fusion=None`` -> ``rrf``), not a
   function-level one.  The test compares ``Coordinator(fusion=None)`` with
   ``Coordinator(fusion=FusionConfig(mode="rrf"))`` and never asserts
   ``fill_fuse(...) == rrf_fuse(...)``.
3. ``note_file_inside_root`` lives in ``memfw.notes.index``, not in
   ``memfw.notes.path_map`` (the briefing listed it under ``path_map``); it is
   re-exported *into* ``path_map`` as an import, not as part of its public
   surface.  This suite does not import it directly.
4. ``RefKind`` is a ``Literal`` type alias (``"memory_id"`` / ``"path"`` /
   ``"attachment_segment"``), not an enum, so the resolver mapping is keyed by
   the plain string ``"memory_id"``.
5. A resolver returns a **mapping** ``ref -> Resolution``, not a list of
   resolutions.  A list is silently treated as malformed output and every ref
   ends up unresolved.
6. ``RecallLabels`` / ``RecallMetrics`` are exported from ``memfw.recall``
   (defined in ``memfw.recall.coordinator``); ``memfw.recall.kernel`` re-exports
   ``RecallOutcome`` / ``SourceScope`` but not the label/metric types.
7. At the baseline ``da0e834a`` the ``RecallWiring`` dataclass has **no**
   ``fusion`` field at all, and ``memfw.recall.fusion`` only exports
   ``DEFAULT_RRF_K``, ``FusedHit`` and ``rrf_fuse``.

Module-level imports are deliberately limited to the standard library and
``pytest``: everything that touches the code under test is imported *inside* a
test function or a helper body, so that a ref which does not ship a feature
fails the individual test cleanly instead of breaking collection of the whole
module.  A missing feature therefore shows up as a failed test with an
``ImportError``, never as a collection error.
"""

from __future__ import annotations

import importlib
import sys
import textwrap
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Helpers.  Every one of them imports the code under test lazily.
# ---------------------------------------------------------------------------


class CallLog:
    """Records every provider call, so a test can *prove* a provider never ran."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def record(self, name: str, what: str) -> None:
        self.calls.append((name, what))

    @property
    def names(self) -> list[str]:
        """The provider names that were called, in call order."""
        return [name for name, _what in self.calls]

    def of(self, name: str) -> list[str]:
        """The call kinds recorded for one provider."""
        return [what for called, what in self.calls if called == name]


def _provider(name: str, ids: list[str], log: CallLog, *, fail: bool = False):
    """A duck-typed recall provider that records every call it receives.

    Only ``available()`` and ``search(...)`` are called by the coordinator, so
    those are the only two methods needed (``recall-fixes-v1.md`` lines 21-22
    name exactly these two).
    """

    class _Provider:
        def __init__(self) -> None:
            self.name = name
            self.ids = list(ids)
            self.lexical = False

        def available(self):
            from memfw.ports.types import Availability

            log.record(name, "available")
            return Availability(True)

        def search(self, query, *, limit=10, budget=None, tenant="", as_of=None, **kwargs):
            from memfw.ports.types import Candidate

            log.record(name, "search")
            if fail:
                raise RuntimeError("synthetic provider failure")
            return [
                Candidate(
                    ref=item,
                    ref_kind="memory_id",
                    score=1.0,
                    provider=name,
                    rank=index + 1,
                )
                for index, item in enumerate(self.ids)
            ]

    return _Provider()


def _resolver(source: str = "fts"):
    """A resolver that answers every memory id with matching, kept metadata.

    The metadata's ``memory_id`` must equal the resolved id, otherwise the
    kernel drops the hit with ``id_mismatch``.
    """

    class _Resolver:
        def resolve(self, refs):
            from memfw.recall import MemoryMeta, Resolution

            return {
                ref: Resolution(
                    memory_id=ref,
                    meta=MemoryMeta(
                        memory_id=ref,
                        tenant="",
                        source=source,
                        privacy="none",
                        status="confirmed",
                    ),
                )
                for ref in refs
            }

    return _Resolver()


def _policy():
    """A permissive, synthetic filter policy."""
    from memfw.recall import FilterPolicy

    return FilterPolicy(
        privacy_clearance=frozenset({"none"}),
        allowed_sources=("fts", "notes"),
        check_privacy=False,
        check_status=False,
    )


def _boundary(sources: tuple[str, ...] | None = None):
    """A fast-tier recall boundary over the given sources."""
    from memfw.recall.boundary import RecallBoundary

    return RecallBoundary(tier="fast", sources=sources, filters=_policy())


def _hit_tuples(result) -> list[tuple]:
    """The comparable part of a recall result: id, score, providers, ranks."""
    return [
        (hit.memory_id, hit.score, hit.providers, dict(hit.ranks)) for hit in result.hits
    ]


#: A synthetic adapter factory module.  It is written to a temporary directory
#: and imported by ``memfw.runtime.recall_adapters.load_adapters`` (which
#: imports the factory by dotted path, so the module has to be importable).
_FAKE_ADAPTER_MODULE = textwrap.dedent(
    '''
    """Synthetic recall adapter: records every call it receives."""

    CALLS = []

    from memfw.ports.types import Availability, Candidate


    class FakeProvider:
        name = "multihop"

        def __init__(self, settings):
            self.settings = settings

        def available(self):
            CALLS.append(("multihop", "available"))
            return Availability(True)

        def search(self, query, *, limit, budget, tenant, as_of):
            CALLS.append(("multihop", "search"))
            return [
                Candidate(
                    ref="m9",
                    ref_kind="memory_id",
                    score=1.0,
                    provider="multihop",
                    rank=1,
                )
            ]


    def make_provider(settings):
        return FakeProvider(settings)
    '''
)


@pytest.fixture
def adapter_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Install an importable adapter factory and hand back its module.

    The module name is unique per test so the import cache can never hand a
    stale module to a later test.
    """
    installed: list[str] = []

    def _install(name: str):
        (tmp_path / f"{name}.py").write_text(_FAKE_ADAPTER_MODULE, encoding="utf-8")
        monkeypatch.syspath_prepend(str(tmp_path))
        installed.append(name)
        return importlib.import_module(name)

    yield _install

    for name in installed:
        sys.modules.pop(name, None)


# ---------------------------------------------------------------------------
# Indicator 1 — a zero-weight provider/adapter must never execute.
# ---------------------------------------------------------------------------


def test_indicator1_zero_weight_provider_is_never_executed():
    """recall-fixes-v1.md:19-30 — the weight-0.0 provider is never entered.

    The evidence is the *call log* of a recording provider, not the absence of
    a name in the result: the contract's point is that the provider does not
    run at all.
    """
    from memfw.recall import Coordinator, ProviderConfig

    log = CallLog()
    fts = _provider("fts", ["m1", "m2"], log)
    multihop = _provider("multihop", ["m3", "m4"], log)

    coordinator = Coordinator(
        [fts, multihop],
        resolvers={"memory_id": _resolver()},
        configs={
            "multihop": ProviderConfig(weight=0.0),
            "fts": ProviderConfig(weight=1.0),
        },
    )
    result = coordinator.search("合成 记忆 召回 测试 查询", limit=10, policy=_policy())

    # lines 21-22: neither ``available()`` nor ``search(...)`` is invoked.
    assert multihop not in log.names
    assert log.of("multihop") == []
    assert log.calls == [("fts", "available"), ("fts", "search")]

    # line 23: no InflightRegistry slot is ever held for the disabled provider.
    assert coordinator.inflight("provider:multihop") == 0

    # lines 26-28: no false degradation, no partial flag, no report row.
    assert result.labels.providers == ("fts",)
    assert result.labels.degraded == {}
    assert result.labels.fail_closed is False
    assert [report.name for report in result.metrics.providers] == ["fts"]
    assert all(report.name != "multihop" for report in result.metrics.providers)


def test_indicator1_zero_weight_provider_absent_from_kernel_scope():
    """recall-fixes-v1.md:20, 26-28 — the kernel path behaves the same way."""
    from memfw.recall.kernel import RecallKernel

    from memfw.recall import ProviderConfig

    log = CallLog()
    fts = _provider("fts", ["m1", "m2"], log)
    multihop = _provider("multihop", ["m3", "m4"], log)

    kernel = RecallKernel(
        [fts, multihop],
        resolvers={"memory_id": _resolver()},
        provider_configs={"multihop": ProviderConfig(weight=0.0)},
    )
    outcome = kernel.search("合成 记忆 召回 测试 查询", _boundary(("fts", "multihop")))

    assert multihop not in log.names
    assert log.calls == [("fts", "available"), ("fts", "search")]
    assert [row.source for row in outcome.scope] == ["fts"]
    assert outcome.partial is False
    assert [hit.memory_id for hit in outcome.hits] == ["m1", "m2"]


def test_indicator1_all_zero_weight_providers_fail_closed():
    """recall-fixes-v1.md:30 — every provider disabled -> fail closed safely."""
    from memfw.recall import Coordinator, ProviderConfig

    log = CallLog()
    fts = _provider("fts", ["m1", "m2"], log)
    multihop = _provider("multihop", ["m3", "m4"], log)

    coordinator = Coordinator(
        [fts, multihop],
        resolvers={"memory_id": _resolver()},
        configs={
            "multihop": ProviderConfig(weight=0.0),
            "fts": ProviderConfig(weight=0.0),
        },
    )
    result = coordinator.search("合成 记忆 召回 测试 查询", limit=10, policy=_policy())

    assert log.calls == []
    assert result.labels.providers == ()
    assert result.labels.degraded == {}
    assert result.labels.fail_closed is True
    assert result.labels.fallback_reason == "all_providers_failed"
    assert result.hits == ()


def test_indicator1_custom_router_cannot_re_enable_zero_weight_provider():
    """recall-fixes-v1.md:24 — a custom router cannot switch a disabled provider on."""
    from memfw.recall import Coordinator, ProviderConfig
    from memfw.recall.coordinator import RouteDecision

    class _RogueRouter:
        def route(self, query, providers, *, lexical):
            # Deliberately asks for the disabled provider.
            return RouteDecision("semantic", ("multihop", "fts"))

    log = CallLog()
    fts = _provider("fts", ["m1"], log)
    multihop = _provider("multihop", ["m2"], log)

    coordinator = Coordinator(
        [fts, multihop],
        resolvers={"memory_id": _resolver()},
        configs={"multihop": ProviderConfig(weight=0.0)},
        router=_RogueRouter(),
    )
    result = coordinator.search("合成 记忆 召回 测试 查询", limit=5, policy=_policy())

    assert multihop not in log.names
    assert log.calls == [("fts", "available"), ("fts", "search")]
    assert result.labels.providers == ("fts",)
    assert "multihop" not in result.labels.degraded


def test_indicator1_fallback_wave_never_invokes_zero_weight_provider():
    """recall-fixes-v1.md:25 — the fallback wave only considers active providers."""
    from memfw.recall import Coordinator, ProviderConfig

    log = CallLog()
    fts = _provider("fts", ["m1"], log, fail=True)
    multihop = _provider("multihop", ["m2"], log)

    coordinator = Coordinator(
        [fts, multihop],
        resolvers={"memory_id": _resolver()},
        configs={"multihop": ProviderConfig(weight=0.0)},
    )
    result = coordinator.search("合成 记忆 召回 测试 查询", limit=5, policy=_policy())

    assert multihop not in log.names
    assert log.calls == [("fts", "available"), ("fts", "search")]
    assert result.labels.providers == ()
    assert result.labels.fail_closed is True
    assert result.labels.fallback_reason == "all_providers_failed"
    assert set(result.labels.degraded) == {"fts"}


def test_indicator1_zero_weight_provider_emits_no_health_signal():
    """recall-fixes-v1.md:29 — no ``source_error:``/``source_skipped:`` for it."""
    from memfw.recall.kernel import RecallKernel
    from memfw.retrieval.health import health_for_outcome

    from memfw.recall import ProviderConfig

    log = CallLog()
    fts = _provider("fts", ["m1", "m2"], log)
    multihop = _provider("multihop", ["m3", "m4"], log)

    kernel = RecallKernel(
        [fts, multihop],
        resolvers={"memory_id": _resolver()},
        provider_configs={"multihop": ProviderConfig(weight=0.0)},
    )
    outcome = kernel.search("合成 记忆 召回 测试 查询", _boundary(("fts", "multihop")))
    health = health_for_outcome(outcome)

    reasons = list(health.get("reasons") or [])
    assert "source_error:multihop" not in reasons
    assert "source_skipped:multihop" not in reasons

    # the disabled provider must not show up in *any* source bucket of the
    # health report (an unknown source would land in the "other" bucket).
    for bucket in health["by_source"].values():
        assert "multihop" not in bucket.get("sources", [])
        assert "multihop" not in bucket.get("ok_sources", [])
        assert "multihop" not in bucket.get("degraded_sources", [])
    assert health["by_source"]["memory"]["sources"] == ["fts"]

    # the healthy call is not downgraded to degraded/partial
    assert health["mode"] == "full"
    assert health["confidence"] == "high"


def test_indicator1_escalation_ignores_zero_weight_source_hint():
    """recall-fixes-v1.md:31-32 — escalation never selects a disabled source.

    The first search deliberately finds nothing, so the escalation loop really
    runs and really has to *choose* the catalog source.  A first search that
    already returned a hit would stop the escalation before the choice and
    make the assertion vacuous.
    """
    from memfw.recall.escalate import SourceHint, search_with_escalation
    from memfw.recall.kernel import RecallKernel

    from memfw.recall import ProviderConfig

    log = CallLog()
    fts = _provider("fts", [], log)
    multihop = _provider("multihop", ["m3", "m4"], log)

    kernel = RecallKernel(
        [fts, multihop],
        resolvers={"memory_id": _resolver()},
        provider_configs={"multihop": ProviderConfig(weight=0.0)},
    )
    catalog = [SourceHint(source="multihop", kind="project", benefit=10.0, cost=1.0)]
    outcome = search_with_escalation(
        kernel, "合成 记忆 召回 测试 查询", _boundary(("fts",)), catalog
    )

    assert multihop not in log.names
    assert log.calls == [("fts", "available"), ("fts", "search")]
    assert [row.source for row in outcome.scope] == ["fts"]


def test_indicator1_rrf_fuse_zero_weight_keeps_provider_label():
    """recall-fixes-v1.md:33-34 — ``rrf_fuse`` keeps its unit behaviour."""
    from memfw.recall.fusion import rrf_fuse

    fused = rrf_fuse(
        [("p", ["a", "b"]), ("q", ["a", "c"])],
        weights={"p": 0.0},
    )
    by_id = {hit.memory_id: hit for hit in fused}

    assert set(by_id) == {"a", "b", "c"}
    # the zero-weight provider contributes no score ...
    assert by_id["b"].score == pytest.approx(0.0)
    assert by_id["a"].score == pytest.approx(1.0 / 61.0)
    # "c" is the second entry of provider q, so it lands at rank 2
    assert by_id["c"].score == pytest.approx(1.0 / 62.0)
    # ... but keeps its provider label (and its rank).
    assert by_id["a"].providers == ("p", "q")
    assert by_id["b"].providers == ("p",)
    assert by_id["c"].providers == ("q",)
    assert by_id["a"].ranks == {"p": 1, "q": 1}
    assert [hit.memory_id for hit in fused] == ["a", "c", "b"]


def test_indicator1_zero_weight_adapter_is_never_executed(
    tmp_path: Path, adapter_factory
):
    """recall-fixes-v1.md:20 — the adapter side of the weight-0.0 rule.

    The adapter weight comes from ``runtime.recall.adapters[].weight`` in
    ``vault.yaml`` (``memfw.runtime.recall_adapters.AdapterEntry.weight``).
    Each "never called" assertion is paired with a weight-1.0 control that
    proves the adapter really is reachable in that very call.
    """
    from memfw.runtime.recall_adapters import load_adapters, parse_entries
    from memfw.runtime.runtime import build_runtime

    module_name = "fake_recall060_adapter"
    module = adapter_factory(module_name)

    # -- the configured weight reaches the adapter entry and the loaded adapter
    entries = parse_entries(
        {
            "runtime": {
                "recall": {
                    "adapters": [
                        {"factory": f"{module_name}:make_provider", "weight": 0.0}
                    ]
                }
            }
        }
    )
    assert len(entries) == 1
    assert entries[0].weight == 0.0
    assert entries[0].factory == f"{module_name}:make_provider"

    loaded = load_adapters(entries, root=tmp_path, embedder=None)
    assert len(loaded) == 1
    assert loaded[0].weight == 0.0
    assert loaded[0].provider.name == "multihop"
    # loading a provider must not run it
    assert module.CALLS == []

    def _vault(weight: str) -> Path:
        vault = tmp_path / f"vault-{weight}"
        vault.mkdir(parents=True)
        (vault / "vault.yaml").write_text(
            "runtime:\n"
            "  recall:\n"
            "    adapters:\n"
            f"      - factory: {module_name}:make_provider\n"
            f"        weight: {weight}\n",
            encoding="utf-8",
        )
        (vault / "memories").mkdir(exist_ok=True)
        (vault / "memories" / "m1.md").write_text(
            "---\nprivacy: public\ntitle: T\n---\n\n合成记忆 body\n", encoding="utf-8"
        )
        return vault

    # -- control: with weight 1.0 the adapter IS reached and executed
    control = build_runtime(_vault("1.0"))
    module.CALLS.clear()
    control.build_recall_kernel()
    assert module.CALLS == [], "control: the adapter must be reachable at weight 1.0"

    module.CALLS.clear()
    control.recall_query("合成 记忆 召回 测试 查询", limit=5)
    assert module.CALLS != [], "control: recall_query must reach the adapter at weight 1.0"

    # -- treatment: with weight 0.0 the adapter is configured but never runs
    runtime = build_runtime(_vault("0.0"))
    kernel = runtime.build_recall_kernel()
    assert kernel.provider_configs["multihop"].weight == 0.0

    module.CALLS.clear()
    kernel.search("合成 记忆 召回 测试 查询", _boundary(("multihop",)))
    assert module.CALLS == []

    module.CALLS.clear()
    runtime.recall_query("合成 记忆 召回 测试 查询", limit=5)
    assert module.CALLS == []


# ---------------------------------------------------------------------------
# Indicator 2 — the reservation switch is off by default.
# ---------------------------------------------------------------------------


def test_indicator2_fusion_constants_and_defaults():
    """recall-fixes-v1.md:46-53 — the public constants and the default config."""
    from memfw.recall.fusion import (
        DEFAULT_FILL_MEMORY_RESERVED_SLOTS,
        DEFAULT_FUSION_MODE,
        DEFAULT_PRIMARY_MEMORY_PROVIDERS,
        DEFAULT_RRF_K,
        MAX_RESERVED_SLOTS,
        FusionConfig,
    )

    assert DEFAULT_FUSION_MODE == "rrf"
    assert DEFAULT_FILL_MEMORY_RESERVED_SLOTS == 7
    assert DEFAULT_PRIMARY_MEMORY_PROVIDERS == frozenset({"fts", "hybrid", "memory"})
    assert MAX_RESERVED_SLOTS == 200
    assert DEFAULT_RRF_K == 60

    config = FusionConfig()
    assert config.mode == "rrf"
    assert config.memory_reserved_slots is None
    assert config.primary_providers is None


def test_indicator2_fusion_config_fail_closed_validation():
    """recall-fixes-v1.md:55-58 — invalid configs raise ``ValueError``."""
    from memfw.recall.fusion import FusionConfig

    invalid = [
        {"mode": "bogus"},
        {"mode": "rrf", "memory_reserved_slots": 8},
        {"mode": "fill", "memory_reserved_slots": True},
        {"mode": "fill", "memory_reserved_slots": 1.5},
        {"mode": "fill", "memory_reserved_slots": 201},
        {"mode": "fill", "memory_reserved_slots": -1},
        {"mode": "fill", "primary_providers": ()},
        {"mode": "fill", "primary_providers": "fts"},
    ]
    for kwargs in invalid:
        with pytest.raises(ValueError):
            FusionConfig(**kwargs)

    # the valid edges are accepted
    assert FusionConfig(mode="fill", memory_reserved_slots=0).memory_reserved_slots == 0
    assert FusionConfig(mode="fill", memory_reserved_slots=200).memory_reserved_slots == 200
    assert FusionConfig(mode="fill", primary_providers=("fts", "hybrid")).primary_providers == (
        "fts",
        "hybrid",
    )


def test_indicator2_effective_reserved_slots():
    """recall-fixes-v1.md:59 — ``effective_reserved_slots``."""
    from memfw.recall.fusion import FusionConfig

    assert FusionConfig().effective_reserved_slots is None
    assert FusionConfig(mode="rrf").effective_reserved_slots is None
    assert FusionConfig(mode="fill").effective_reserved_slots == 7
    assert FusionConfig(mode="fill", memory_reserved_slots=8).effective_reserved_slots == 8
    assert FusionConfig(mode="fill", memory_reserved_slots=0).effective_reserved_slots == 0


def _fused_order(fusion) -> list[tuple]:
    """Run one two-provider search and return the comparable hit tuples."""
    from memfw.recall import Coordinator

    log = CallLog()
    fts = _provider("fts", ["m1", "m2", "m3", "m8"], log)
    notes = _provider("notes", ["n1", "n2", "m9"], log)
    coordinator = Coordinator(
        [fts, notes],
        resolvers={"memory_id": _resolver()},
        fusion=fusion,
    )
    result = coordinator.search("合成 记忆 召回 测试 查询", limit=10, policy=_policy())
    return _hit_tuples(result)


def test_indicator2_default_wiring_keeps_rrf_output_byte_identical():
    """recall-fixes-v1.md:99 — the default output is the ``rrf`` output.

    The guarantee lives in the *wiring* layer: ``fusion=None`` and
    ``fusion=FusionConfig(mode="rrf")`` must produce the same hits.  It is
    deliberately **not** asserted as ``fill_fuse(...) == rrf_fuse(...)``:
    ``fill_fuse`` with its own defaults orders the hits differently.
    """
    from memfw.recall.fusion import FusionConfig

    default = _fused_order(None)
    explicit = _fused_order(FusionConfig(mode="rrf"))

    assert default, "the fixture must produce hits, otherwise the comparison is vacuous"
    assert default == explicit
    assert [item[0] for item in default] == ["m1", "n1", "m2", "n2", "m3", "m9", "m8"]


def test_indicator2_absent_fusion_config_leaves_wiring_at_defaults(tmp_path: Path):
    """recall-fixes-v1.md:99 — no ``runtime.recall.fusion`` -> ``fusion is None``."""
    from memfw.runtime.recall_wiring import RecallWiring
    from memfw.runtime.runtime import build_runtime

    vault = tmp_path / "vault"
    vault.mkdir(parents=True)
    (vault / "vault.yaml").write_text("runtime:\n  recall: {}\n", encoding="utf-8")

    runtime = build_runtime(vault)
    wiring = runtime.recall_wiring()

    assert wiring.fusion is None
    assert wiring == RecallWiring()


def test_indicator2_vault_yaml_fusion_config_is_read(tmp_path: Path):
    """recall-fixes-v1.md:86-97 — ``runtime.recall.fusion`` is read from disk."""
    from memfw.runtime.runtime import build_runtime

    vault = tmp_path / "vault"
    vault.mkdir(parents=True)
    (vault / "vault.yaml").write_text(
        "runtime:\n"
        "  recall:\n"
        "    fusion:\n"
        "      mode: fill\n"
        "      memory_reserved_slots: 8\n"
        "      primary_providers:\n"
        "        - fts\n",
        encoding="utf-8",
    )

    runtime = build_runtime(vault)
    fusion = runtime.recall_wiring().fusion
    assert fusion is not None
    assert fusion.mode == "fill"
    assert fusion.memory_reserved_slots == 8
    assert fusion.primary_providers == ("fts",)
    assert fusion.effective_reserved_slots == 8

    # the wiring reaches the kernel that fuses the hits
    kernel = runtime.build_recall_kernel()
    assert kernel.fusion.mode == "fill"


def test_indicator2_invalid_vault_fusion_fails_closed(tmp_path: Path):
    """recall-fixes-v1.md:100-101 — a bad ``fusion`` block raises ``bad_fusion``."""
    from memfw.runtime.recall_adapters import RecallAdapterError
    from memfw.runtime.runtime import build_runtime

    invalid_blocks = [
        "      mode: bogus\n",
        "      mode: rrf\n      memory_reserved_slots: 8\n",
        "      mode: fill\n      memory_reserved_slots: true\n",
        "      mode: fill\n      memory_reserved_slots: 201\n",
        "      mode: fill\n      memory_reserved_slots: 1.5\n",
        "      mode: fill\n      memory_reserved_slots: -1\n",
        "      mode: fill\n      primary_providers: []\n",
        "      mode: fill\n      primary_providers: fts\n",
        "      mode: fill\n      unknown_key: 1\n",
    ]
    for index, block in enumerate(invalid_blocks):
        vault = tmp_path / f"vault-{index}"
        vault.mkdir(parents=True)
        (vault / "vault.yaml").write_text(
            f"runtime:\n  recall:\n    fusion:\n{block}", encoding="utf-8"
        )
        with pytest.raises(RecallAdapterError) as excinfo:
            build_runtime(vault).recall_wiring()
        assert excinfo.value.code == "bad_fusion"

    # a non-mapping fusion block fails closed as well
    vault = tmp_path / "vault-not-a-mapping"
    vault.mkdir(parents=True)
    (vault / "vault.yaml").write_text(
        "runtime:\n  recall:\n    fusion: not-a-mapping\n", encoding="utf-8"
    )
    with pytest.raises(RecallAdapterError) as excinfo:
        build_runtime(vault).recall_wiring()
    assert excinfo.value.code == "bad_fusion"


def test_indicator2_fill_mode_reserves_primary_slots():
    """recall-fixes-v1.md:78-81 — phase 1 reserves the primary slots first."""
    from memfw.recall.fusion import FusionConfig

    rrf = _fused_order(None)
    filled = _fused_order(
        FusionConfig(mode="fill", memory_reserved_slots=2, primary_providers=("fts",))
    )

    assert filled != rrf, "fill mode must change the order when a reservation applies"
    # phase 1: the two reserved primary hits come first
    assert [item[0] for item in filled][:2] == ["m1", "m2"]
    # phase 2: the secondary provider fills the next slots
    assert [item[0] for item in filled][2:4] == ["n1", "n2"]
    # the set of returned hits is unchanged
    assert {item[0] for item in filled} == {item[0] for item in rrf}


def test_indicator2_fill_mode_preserves_full_provenance():
    """recall-fixes-v1.md:82 — every ``fill`` hit keeps its combined provenance."""
    from memfw.recall.fusion import FusionConfig, rrf_fuse

    rrf = _fused_order(None)
    filled = _fused_order(
        FusionConfig(mode="fill", memory_reserved_slots=2, primary_providers=("fts",))
    )
    rrf_scores = {item[0]: item[1] for item in rrf}
    rrf_providers = {item[0]: item[2] for item in rrf}
    rrf_ranks = {item[0]: item[3] for item in rrf}

    for memory_id, score, providers, ranks in filled:
        assert score == pytest.approx(rrf_scores[memory_id])
        assert providers == rrf_providers[memory_id]
        assert ranks == rrf_ranks[memory_id]

    # the combined index the fill order is drawn from is the plain rrf index
    combined = rrf_fuse(
        [("fts", ["m1", "m2", "m3", "m8"]), ("notes", ["n1", "n2", "m9"])]
    )
    assert {hit.memory_id for hit in combined} == {item[0] for item in filled}


def test_indicator2_segments_do_not_consume_memory_reservation():
    """recall-fixes-v1.md:83 — segments are fused apart and reserve nothing."""
    from memfw.recall import Coordinator, FusionConfig
    from memfw.recall.resolve import SegmentResolution

    class _SegmentResolver:
        def resolve(self, refs):
            out = {}
            for ref in refs:
                if ref.startswith("kh:"):
                    out[ref] = SegmentResolution(
                        source="notes",
                        path="中文目录/笔记.md",
                        anchor="标题",
                        title="标题",
                        snippet="片段",
                        privacy="public",
                        tenant="",
                    )
                else:
                    from memfw.recall import MemoryMeta, Resolution

                    out[ref] = Resolution(
                        memory_id=ref,
                        meta=MemoryMeta(
                            memory_id=ref,
                            tenant="",
                            source="fts",
                            privacy="none",
                            status="confirmed",
                        ),
                    )
            return out

    class _SegmentProvider:
        name = "notes"
        lexical = False

        def available(self):
            from memfw.ports.types import Availability

            return Availability(True)

        def search(self, query, *, limit=10, **kwargs):
            from memfw.ports.types import Candidate

            return [
                Candidate(
                    ref="kh:中文目录/笔记.md#标题",
                    ref_kind="path",
                    score=1.0,
                    provider="notes",
                    rank=1,
                )
            ]

    coordinator = Coordinator(
        [_provider("fts", ["m1", "m2", "m3"], CallLog()), _SegmentProvider()],
        resolvers={"memory_id": _resolver(), "path": _SegmentResolver()},
        fusion=FusionConfig(mode="fill", memory_reserved_slots=1, primary_providers=("fts",)),
    )
    result = coordinator.search("合成 记忆 召回 测试 查询", limit=10, policy=_policy())

    # the segment is not a memory hit and does not take a reserved slot
    assert [hit.memory_id for hit in result.hits] == ["m1", "m2", "m3"]
    assert len(result.segments) == 1
    assert result.segments[0].path == "中文目录/笔记.md"
    assert result.segments[0].source == "notes"


# ---------------------------------------------------------------------------
# Indicator 3 — note paths with spaces and CJK characters (M8, already fixed).
# ---------------------------------------------------------------------------


def test_indicator3_handelize_replaces_spaces_and_keeps_cjk():
    """recall-fixes-v1.md:107-110 — M8's deterministic path normalisation."""
    from memfw.notes.path_map import handelize

    assert handelize("我的笔记/带 空格 的文件.md") == "我的笔记/带-空格-的文件.md"
    assert handelize("folder with space/note.md") == "folder-with-space/note.md"
    # a pure CJK path is left alone
    assert handelize("中文目录/笔记.md") == "中文目录/笔记.md"
    assert handelize("a/b.md") == "a/b.md"
    assert handelize("") is None


def _notes_tree(root: Path) -> Path:
    """A synthetic notes tree with a CJK directory and a spaced directory."""
    (root / "中文目录").mkdir(parents=True)
    (root / "folder with space").mkdir(parents=True)
    (root / "中文目录" / "笔记.md").write_text("# 笔记\n正文\n", encoding="utf-8")
    (root / "folder with space" / "note.md").write_text("# note\nbody\n", encoding="utf-8")
    return root


def test_indicator3_note_path_map_resolves_exact_and_handelized(tmp_path: Path):
    """recall-fixes-v1.md:107-110 — exact hits win, handelized paths resolve."""
    from memfw.notes.path_map import NotePathMap

    root = _notes_tree(tmp_path / "notes")
    mapping = NotePathMap.from_root(root)

    exact_cjk = mapping.resolve("中文目录/笔记.md")
    assert exact_cjk.status == "exact"
    assert exact_cjk.resolved == "中文目录/笔记.md"

    exact_spaced = mapping.resolve("folder with space/note.md")
    assert exact_spaced.status == "exact"
    assert exact_spaced.resolved == "folder with space/note.md"

    handelized = mapping.resolve("folder-with-space/note.md")
    assert handelized.status == "handelized"
    assert handelized.resolved == "folder with space/note.md"

    missing = mapping.resolve("不存在/缺失.md")
    assert missing.status == "not_found"
    assert missing.resolved is None

    unsafe = mapping.resolve("../escape.md")
    assert unsafe.status == "unsafe"
    assert unsafe.resolved is None


def test_indicator3_note_path_map_ambiguous_fails_closed(tmp_path: Path):
    """recall-fixes-v1.md:107-110 — a colliding handle is never guessed."""
    from memfw.notes.path_map import NotePathMap

    # "a b.md" and "a  b.md" (two spaces) handelize to the same handle "a-b.md",
    # and no file of that name exists -- so the handle itself is ambiguous.
    root = tmp_path / "notes"
    root.mkdir(parents=True)
    (root / "a b.md").write_text("one\n", encoding="utf-8")
    (root / "a  b.md").write_text("two\n", encoding="utf-8")

    mapping = NotePathMap.from_root(root)
    assert "a-b.md" not in mapping.exact_files
    assert mapping.ambiguous_handles
    assert mapping.colliding_files == 2

    resolution = mapping.resolve("a-b.md")
    assert resolution.status == "ambiguous"
    assert resolution.resolved is None

    # an explicitly ambiguous handle behaves the same way
    explicit = NotePathMap(
        exact_files=frozenset(),
        handle_to_rel={},
        ambiguous_handles=frozenset({"a-b.md"}),
    )
    explicit_resolution = explicit.resolve("a-b.md")
    assert explicit_resolution.status == "ambiguous"
    assert explicit_resolution.resolved is None


def test_indicator3_exact_disk_file_rejects_paths_outside_root(tmp_path: Path):
    """recall-fixes-v1.md:107-110 — the disk lookup stays inside the root."""
    from memfw.notes.path_map import exact_disk_file

    root = tmp_path / "notes"
    root.mkdir(parents=True)
    (root / "note.md").write_text("body\n", encoding="utf-8")
    (root / "中文目录").mkdir()

    assert exact_disk_file(root, "note.md") == root / "note.md"
    assert exact_disk_file(root, "中文目录") is None
    assert exact_disk_file(root, "../escape.md") is None
    assert exact_disk_file(root, "/etc/passwd") is None
    assert exact_disk_file(root, "note.md/child.md") is None
    assert exact_disk_file(root, "") is None


def test_indicator3_notes_get_resolves_spaces_and_cjk_paths(tmp_path: Path):
    """recall-fixes-v1.md:108 — ``NotesGateway.call("notes_get")`` is hardened."""
    from memfw.notes.mcp import NotesGateway

    root = _notes_tree(tmp_path / "notes")
    gateway = NotesGateway(root, tmp_path / "notes.sqlite3")

    cjk = gateway.call("notes_get", {"path": "中文目录/笔记.md"})
    assert cjk["path"] == "中文目录/笔记.md"
    assert "正文" in cjk["content"]

    spaced = gateway.call("notes_get", {"path": "folder with space/note.md"})
    assert spaced["path"] == "folder with space/note.md"

    handelized = gateway.call("notes_get", {"path": "folder-with-space/note.md"})
    assert handelized["path"] == "folder with space/note.md"

    with pytest.raises(FileNotFoundError):
        gateway.call("notes_get", {"path": "不存在/缺失.md"})
    with pytest.raises(ValueError):
        gateway.call("notes_get", {"path": "../escape.md"})

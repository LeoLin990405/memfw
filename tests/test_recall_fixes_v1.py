"""Acceptance and unit tests for 0.6.0 recall fixes (``recall-fixes-v1``)."""

from __future__ import annotations

import itertools
import threading
import time
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.notes.index import NotesIndex
from memfw.ports import Availability, Candidate, ProviderUnavailable, RecallBudget
from memfw.recall import (
    DEFAULT_FILL_MEMORY_RESERVED_SLOTS,
    DEFAULT_FUSION_MODE,
    DEFAULT_PRIMARY_MEMORY_PROVIDERS,
    Coordinator,
    FilterPolicy,
    FusionConfig,
    InflightRegistry,
    ProviderConfig,
    fill_fuse,
    rrf_fuse,
)
from memfw.recall.boundary import RecallBoundary
from memfw.recall.builtin import MultihopProvider, NotesSegmentResolver, default_resolvers
from memfw.recall.escalate import SourceHint, search_with_escalation
from memfw.recall.kernel import RecallKernel
from memfw.recall.routing import AllProvidersRouter, RouteDecision
from memfw.retrieval.health import health_for_outcome
from memfw.runtime import build_runtime
from memfw.runtime.recall_adapters import RecallAdapterError
from memfw.runtime.recall_wiring import RecallWiring, parse_wiring


class _StubProvider:
    lexical = False
    projection_version = ""

    def __init__(
        self,
        name: str,
        refs: Sequence[str] = (),
        *,
        fail: Exception | None = None,
        delay: float = 0.0,
        block_event: threading.Event | None = None,
    ) -> None:
        self.name = name
        self.refs = tuple(refs)
        self.fail = fail
        self.delay = delay
        self.block_event = block_event
        self.available_calls = 0
        self.search_calls = 0

    def available(self) -> Availability:
        self.available_calls += 1
        if self.fail is not None and isinstance(self.fail, ProviderUnavailable):
            raise self.fail
        return Availability.ok()

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: datetime | None,
    ) -> list[Candidate]:
        del query, budget, tenant, as_of
        self.search_calls += 1
        if self.block_event is not None:
            self.block_event.wait(timeout=2.0)
        if self.delay > 0:
            time.sleep(self.delay)
        if self.fail is not None:
            raise self.fail
        return [
            Candidate(ref=ref, ref_kind="path", score=1.0 / rank, provider=self.name, rank=rank)
            for rank, ref in enumerate(self.refs[:limit], start=1)
        ]


def _setup_vault(tmp_path: Path, count: int = 10) -> tuple[Repository, list[str], dict[str, str]]:
    repo = Repository(tmp_path / "vault")
    repo.init()
    ids: list[str] = []
    ref_to_id: dict[str, str] = {}
    for idx in range(1, count + 1):
        mid = f"mem-{idx:02d}"
        doc = repo.add(
            f"Quarry Memory {idx:02d}",
            f"Quarry turbine note {idx:02d} common token calibration.",
            memory_id=mid,
            privacy="public",
        )
        ids.append(doc.id)
        ref_to_id[f"memories/{doc.id}.md"] = doc.id
    MemoryIndex(repo.index_path).rebuild(repo)
    return repo, ids, ref_to_id


def _build_coordinator_with_vault(
    repo: Repository,
    providers: Sequence[Any],
    configs: dict[str, ProviderConfig],
    *,
    router: Any = None,
    fusion: FusionConfig | None = None,
    inflight: InflightRegistry | None = None,
) -> Coordinator:
    return Coordinator(
        providers,
        resolvers=default_resolvers(repo.root),
        configs=configs,
        router=router,
        fusion=fusion,
        inflight=inflight,
    )


# ---------------------------------------------------------------------------
# Item 1: Zero-Weight Provider / Adapter Execution Skip
# ---------------------------------------------------------------------------


def test_coordinator_skips_zero_weight_providers_and_never_marks_degraded(
    tmp_path: Path,
) -> None:
    repo, ids, _ = _setup_vault(tmp_path, count=4)
    active = _StubProvider("fts", [f"memories/{ids[0]}.md", f"memories/{ids[1]}.md"])
    block = threading.Event()
    disabled_multihop = _StubProvider(
        "multihop", [f"memories/{ids[2]}.md"], fail=RuntimeError("boom"), block_event=block
    )
    inflight = InflightRegistry()
    coord = _build_coordinator_with_vault(
        repo,
        [active, disabled_multihop],
        {
            "fts": ProviderConfig(weight=1.0),
            "multihop": ProviderConfig(weight=0.0, budget=RecallBudget(timeout_seconds=0.05)),
        },
        router=AllProvidersRouter(),
        inflight=inflight,
    )

    result = coord.search("calibration", limit=5, policy=FilterPolicy())
    assert result.ids == [ids[0], ids[1]]
    assert active.available_calls == 1 and active.search_calls == 1
    assert disabled_multihop.available_calls == 0
    assert disabled_multihop.search_calls == 0
    assert result.labels.degraded == {}
    assert result.labels.providers == ("fts",)
    assert [r.name for r in result.metrics.providers] == ["fts"]
    assert inflight.counts.get("provider:multihop", 0) == 0
    block.set()


def test_coordinator_skips_real_multihop_provider_when_weight_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, ids, _ = _setup_vault(tmp_path, count=3)
    called = False

    def _forbid_multihop(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("search_multihop must not be invoked when weight == 0")

    import memfw.retrieval.multihop as multihop_mod

    monkeypatch.setattr(multihop_mod, "search_multihop", _forbid_multihop)

    active = _StubProvider("fts", [f"memories/{ids[0]}.md"])
    mh = MultihopProvider(repo.root, name="multihop")
    coord = _build_coordinator_with_vault(
        repo,
        [active, mh],
        {"fts": ProviderConfig(weight=1.0), "multihop": ProviderConfig(weight=0.0)},
        router=AllProvidersRouter(),
    )
    result = coord.search("calibration", limit=5, policy=FilterPolicy())
    assert called is False
    assert result.ids == [ids[0]]
    assert result.labels.degraded == {}


def test_coordinator_filters_zero_weight_from_custom_router_fallback_wave_and_all_zero(
    tmp_path: Path,
) -> None:
    repo, ids, _ = _setup_vault(tmp_path, count=3)

    class _PushyRouter:
        seen_providers: tuple[str, ...] = ()

        def route(
            self, query: str, providers: Sequence[str], *, lexical: frozenset[str]
        ) -> RouteDecision:
            del query, lexical
            self.seen_providers = tuple(providers)
            return RouteDecision("exact", ("fts", "multihop"))

    active_fail = _StubProvider("fts", fail=ProviderUnavailable("down", code="unavailable"))
    fallback_ok = _StubProvider("qdrant", [f"memories/{ids[0]}.md"])
    disabled = _StubProvider("multihop", [f"memories/{ids[1]}.md"], fail=RuntimeError("boom"))
    router = _PushyRouter()

    coord = _build_coordinator_with_vault(
        repo,
        [active_fail, disabled, fallback_ok],
        {
            "fts": ProviderConfig(weight=1.0),
            "multihop": ProviderConfig(weight=0.0),
            "qdrant": ProviderConfig(weight=0.5),
        },
        router=router,
    )
    res = coord.search("exact query", limit=5, policy=FilterPolicy())
    # Router only saw active providers; custom-returned disabled provider stayed unexecuted,
    # and fallback wave picked qdrant rather than multihop.
    assert set(router.seen_providers) == {"fts", "qdrant"}
    assert disabled.available_calls == 0 and disabled.search_calls == 0
    assert res.ids == [ids[0]]
    assert "multihop" not in res.labels.degraded

    # All providers weight == 0 -> safe fail-closed without running any provider
    zero_only = _StubProvider("only_zero", [f"memories/{ids[0]}.md"])
    coord_empty = _build_coordinator_with_vault(
        repo,
        [zero_only],
        {"only_zero": ProviderConfig(weight=0.0)},
    )
    empty_res = coord_empty.search("calibration", limit=5, policy=FilterPolicy())
    assert zero_only.available_calls == 0 and zero_only.search_calls == 0
    assert empty_res.ids == []
    assert empty_res.labels.fail_closed is True
    assert empty_res.labels.degraded == {}
    assert empty_res.labels.fallback_reason == "all_providers_failed"


def test_recall_kernel_and_escalation_skip_zero_weight_without_partial_or_degraded(
    tmp_path: Path,
) -> None:
    repo, ids, _ = _setup_vault(tmp_path, count=4)
    fts = _StubProvider("fts", [f"memories/{ids[0]}.md"])
    multihop = _StubProvider("multihop", [f"memories/{ids[1]}.md"], fail=RuntimeError("boom"))
    bm25s = _StubProvider("bm25s", [f"memories/{ids[2]}.md"])

    kernel = RecallKernel(
        [fts, multihop, bm25s],
        resolvers=default_resolvers(repo.root),
        provider_configs={
            "fts": ProviderConfig(weight=1.0),
            "multihop": ProviderConfig(weight=0.0),
            "bm25s": ProviderConfig(weight=0.8),
        },
    )
    outcome = kernel.search(
        "calibration",
        RecallBoundary(tier="fast", sources=("fts", "multihop"), limit=5),
    )
    assert multihop.available_calls == 0 and multihop.search_calls == 0
    assert outcome.ids == [ids[0]]
    assert outcome.partial is False
    assert [row.source for row in outcome.scope] == ["fts"]

    rh = health_for_outcome(outcome)
    assert rh["mode"] == "full"
    assert not any("multihop" in code for code in rh["reasons"])
    assert rh["by_source"]["memory"]["status"] == "ok"

    # Escalation ignores zero-weight multihop in catalog and picks bm25s if needed.
    empty_fts = _StubProvider("fts", [])
    kernel_esc = RecallKernel(
        [empty_fts, multihop, bm25s],
        resolvers=default_resolvers(repo.root),
        provider_configs={
            "fts": ProviderConfig(weight=1.0),
            "multihop": ProviderConfig(weight=0.0),
            "bm25s": ProviderConfig(weight=0.8),
        },
    )
    catalog = [
        SourceHint(source="multihop", kind="category", benefit=10.0, cost=1.0),
        SourceHint(source="bm25s", kind="category", benefit=1.0, cost=1.0),
    ]
    esc_outcome = search_with_escalation(
        kernel_esc,
        "calibration",
        RecallBoundary(tier="fast", sources=("fts",), limit=5),
        catalog,
        max_steps=1,
    )
    assert multihop.available_calls == 0 and multihop.search_calls == 0
    assert esc_outcome.ids == [ids[2]]
    assert [row.source for row in esc_outcome.scope] == ["fts", "bm25s"]


def test_runtime_wiring_skips_zero_weight_adapter_end_to_end(tmp_path: Path) -> None:
    repo, ids, _ = _setup_vault(tmp_path, count=2)
    repo.configure(
        {
            "runtime": {
                "recall": {
                    "adapters": [
                        {
                            "factory": "tests.recall_adapter_stub:down_factory",
                            "weight": 0.0,
                            "timeout_seconds": 0.05,
                        }
                    ]
                }
            }
        }
    )
    runtime = build_runtime(repo.root)
    payload = runtime.recall_query("calibration", limit=5)
    assert payload["recall"]["degraded"] == {}
    assert payload["recall"]["providers"] == ["fts"]
    assert ids[0] in [r["id"] for r in payload["results"]]

    kernel = runtime.build_recall_kernel()
    k_outcome = kernel.search(
        "calibration",
        RecallBoundary(tier="fast", sources=("fts", "down"), limit=5),
    )
    assert k_outcome.partial is False
    assert [row.source for row in k_outcome.scope] == ["fts"]
    rh = health_for_outcome(k_outcome)
    assert rh["mode"] == "full"


def test_direct_rrf_fuse_zero_weight_retains_provider_labels() -> None:
    fused = rrf_fuse([("fts", ["a"]), ("qmd", ["a"])], weights={"qmd": 0.0})
    assert fused[0].providers == ("fts", "qmd")
    assert fused[0].score == pytest.approx(1 / 61)


# ---------------------------------------------------------------------------
# Item 2: Configurable Fill Fusion & memory_reserved_slots
# ---------------------------------------------------------------------------


def test_fill_fuse_c02_preservation_backfill_and_overlap_provenance() -> None:
    primary = [f"m{i:02d}" for i in range(1, 11)]  # m01..m10 (m08 == C02 scenario)
    adapter_bm25 = [f"a{i:02d}" for i in range(1, 6)]

    # Default fill reserves 7 primary slots -> m08 is pushed out of top 10
    res7 = fill_fuse(
        [("fts", primary), ("bm25s", adapter_bm25)],
        limit=10,
    )
    assert [h.memory_id for h in res7] == [
        "m01", "m02", "m03", "m04", "m05", "m06", "m07", "a01", "a02", "a03"
    ]
    assert "m08" not in {h.memory_id for h in res7}

    # Increasing memory_reserved_slots=8 preserves m08 (C02) while leaving 2 adapter slots
    res8 = fill_fuse(
        [("fts", primary), ("bm25s", adapter_bm25)],
        memory_reserved_slots=8,
        limit=10,
    )
    assert [h.memory_id for h in res8] == [
        "m01", "m02", "m03", "m04", "m05", "m06", "m07", "m08", "a01", "a02"
    ]

    # Reserving all 10 keeps all 10 primary
    res10 = fill_fuse(
        [("fts", primary), ("bm25s", adapter_bm25)],
        memory_reserved_slots=10,
        limit=10,
    )
    assert [h.memory_id for h in res10] == primary

    # Reserving 0 puts secondary first, then backfills remaining slots from primary
    res0 = fill_fuse(
        [("fts", primary), ("bm25s", adapter_bm25)],
        memory_reserved_slots=0,
        limit=10,
    )
    assert [h.memory_id for h in res0] == [
        "a01", "a02", "a03", "a04", "a05", "m01", "m02", "m03", "m04", "m05"
    ]

    # Primary short (< reserved): secondary fills the gap
    short_pri = fill_fuse(
        [("fts", ["m01", "m02"]), ("bm25s", ["a01", "a02", "a03", "a04"])],
        memory_reserved_slots=7,
        limit=5,
    )
    assert [h.memory_id for h in short_pri] == ["m01", "m02", "a01", "a02", "a03"]

    # Secondary short: remaining primary backfills up to limit
    short_sec = fill_fuse(
        [("fts", primary), ("bm25s", ["a01"])],
        memory_reserved_slots=7,
        limit=10,
    )
    assert [h.memory_id for h in short_sec] == [
        "m01", "m02", "m03", "m04", "m05", "m06", "m07", "a01", "m08", "m09"
    ]

    # Overlap item in both primary and secondary is deduplicated and keeps full provenance
    overlap = fill_fuse(
        [("fts", ["m01", "shared_x", "m03"]), ("bm25s", ["a01", "shared_x", "a02"])],
        primary_providers=("fts",),
        memory_reserved_slots=2,
        limit=5,
    )
    assert [h.memory_id for h in overlap] == ["m01", "shared_x", "a01", "a02", "m03"]
    shared_hit = overlap[1]
    assert shared_hit.providers == ("fts", "bm25s")
    assert shared_hit.ranks == {"fts": 2, "bm25s": 2}

    # Determinism regardless of input list permutation
    lists = [("fts", ["m1", "m2", "m3"]), ("hybrid", ["m2", "m4"]), ("qdrant", ["q1", "q2"])]
    expected_ids = [h.memory_id for h in fill_fuse(lists, memory_reserved_slots=2, limit=4)]
    for perm in itertools.permutations(lists):
        got = [h.memory_id for h in fill_fuse(list(perm), memory_reserved_slots=2, limit=4)]
        assert got == expected_ids


def test_fusion_config_and_parse_wiring_validation_fail_closed(tmp_path: Path) -> None:
    assert DEFAULT_FUSION_MODE == "rrf"
    assert DEFAULT_FILL_MEMORY_RESERVED_SLOTS == 7
    assert "fts" in DEFAULT_PRIMARY_MEMORY_PROVIDERS
    assert "hybrid" in DEFAULT_PRIMARY_MEMORY_PROVIDERS
    assert "memory" in DEFAULT_PRIMARY_MEMORY_PROVIDERS

    cfg = FusionConfig(mode="fill", memory_reserved_slots=None)
    assert cfg.effective_reserved_slots == 7
    assert FusionConfig().effective_reserved_slots is None

    bad_configs: tuple[dict[str, Any], ...] = (
        {"mode": "weighted"},
        {"mode": "rrf", "memory_reserved_slots": 5},
        {"mode": "fill", "memory_reserved_slots": -1},
        {"mode": "fill", "memory_reserved_slots": 201},
        {"mode": "fill", "memory_reserved_slots": True},
        {"mode": "fill", "memory_reserved_slots": 1.5},
        {"mode": "fill", "primary_providers": ()},
        {"mode": "fill", "primary_providers": "fts"},
        {"mode": "fill", "primary_providers": ("bad name!",)},
    )
    for bad_kwargs in bad_configs:
        with pytest.raises(ValueError):
            FusionConfig(**bad_kwargs)

    # Unset fusion preserves exact RecallWiring() equality
    assert parse_wiring({}, root=tmp_path) == RecallWiring()
    assert parse_wiring({"runtime": {"recall": {}}}, root=tmp_path) == RecallWiring()
    assert parse_wiring({"runtime": {"recall": {"fusion": None}}}, root=tmp_path) == RecallWiring()

    ok = parse_wiring(
        {
            "runtime": {
                "recall": {
                    "fusion": {
                        "mode": "fill",
                        "memory_reserved_slots": 8,
                        "primary_providers": ["fts", "hybrid"],
                    }
                }
            }
        },
        root=tmp_path,
    )
    assert ok.fusion == FusionConfig(
        mode="fill", memory_reserved_slots=8, primary_providers=("fts", "hybrid")
    )

    bad_fusion_cases: tuple[Any, ...] = (
        "fill",
        123,
        [],
        {"mode": "fill", "unknown_key": 1},
        {"mode": "rrf", "memory_reserved_slots": 7},
        {"mode": "fill", "memory_reserved_slots": True},
        {"mode": "fill", "memory_reserved_slots": "8"},
        {"mode": "fill", "memory_reserved_slots": -1},
        {"mode": "fill", "memory_reserved_slots": 201},
        {"mode": "fill", "primary_providers": "fts"},
        {"mode": "fill", "primary_providers": []},
        {"mode": "fill", "primary_providers": [123]},
    )
    for bad_fusion in bad_fusion_cases:
        with pytest.raises(RecallAdapterError) as exc_info:
            parse_wiring({"runtime": {"recall": {"fusion": bad_fusion}}}, root=tmp_path)
        assert exc_info.value.code == "bad_fusion"


def test_default_rrf_byte_identical_and_fill_end_to_end_keeps_segments_separate(
    tmp_path: Path,
) -> None:
    repo, ids, _ = _setup_vault(tmp_path, count=6)

    # Notes setup for segment verification
    notes_root = tmp_path / "notes"
    notes_root.mkdir(parents=True, exist_ok=True)
    (notes_root / "guide.md").write_text(
        "---\ntitle: Guide Note\nprivacy: public\n---\n\n# Overview\n\nPump guide.\n",
        encoding="utf-8",
    )
    notes_db = tmp_path / "notes.sqlite"
    NotesIndex(notes_db).index(notes_root)

    class _SecWithSeg:
        name = "qdrant"
        lexical = False
        projection_version = ""

        def available(self) -> Availability:
            return Availability.ok()

        def search(self, query: str, *, limit: int, **kwargs: Any) -> list[Candidate]:
            del query, limit, kwargs
            return [
                Candidate(
                    ref="kh:guide.md#Overview",
                    ref_kind="path",
                    score=0.95,
                    provider="qdrant",
                    rank=1,
                ),
                Candidate(
                    ref=f"memories/{ids[4]}.md",
                    ref_kind="path",
                    score=0.9,
                    provider="qdrant",
                    rank=2,
                ),
                Candidate(
                    ref=f"memories/{ids[5]}.md",
                    ref_kind="path",
                    score=0.8,
                    provider="qdrant",
                    rank=3,
                ),
            ]

    pri = _StubProvider(
        "fts",
        [
            f"memories/{ids[0]}.md",
            f"memories/{ids[1]}.md",
            f"memories/{ids[2]}.md",
            f"memories/{ids[3]}.md",
        ],
    )
    sec = _SecWithSeg()

    # Coordinator fill mode: reserved=3 keeps top 3 primary, fills 2 secondary; segments separate
    coord_fill = Coordinator(
        [pri, sec],
        resolvers=default_resolvers(
            repo.root,
            schemes={
                "kh": NotesSegmentResolver(
                    notes_root,
                    notes_db,
                    clearance=frozenset({"public", "shared"}),
                    legacy_privacy_default="public",
                    tenant="",
                )
            },
        ),
        configs={"fts": ProviderConfig(weight=1.0), "qdrant": ProviderConfig(weight=1.0)},
        router=AllProvidersRouter(),
        fusion=FusionConfig(mode="fill", memory_reserved_slots=3, primary_providers=("fts",)),
    )
    res = coord_fill.search("calibration", limit=5, policy=FilterPolicy())
    assert res.ids == [ids[0], ids[1], ids[2], ids[4], ids[5]]
    assert len(res.segments) == 1
    assert res.segments[0].ref == "kh:guide.md#Overview"

    # Runtime default vs explicit rrf config (byte-identical results + scores)
    vault_rrf = tmp_path / "vault"
    rt_default = build_runtime(vault_rrf)
    baseline_out = rt_default.recall_query("calibration", limit=5)

    repo.configure(
        {
            "runtime": {
                "recall": {
                    "fusion": {"mode": "rrf", "primary_providers": ["fts", "hybrid"]}
                }
            }
        }
    )
    rt_explicit_rrf = build_runtime(vault_rrf)
    explicit_out = rt_explicit_rrf.recall_query("calibration", limit=5)
    assert [r["id"] for r in baseline_out["results"]] == [
        r["id"] for r in explicit_out["results"]
    ]
    assert [r["score"] for r in baseline_out["results"]] == [
        r["score"] for r in explicit_out["results"]
    ]

    # Runtime end-to-end with fill mode + adapter configured in vault.yaml
    repo.configure(
        {
            "runtime": {
                "recall": {
                    "adapters": [{"factory": "tests.recall_adapter_stub:factory", "weight": 1.0}],
                    "fusion": {"mode": "fill", "memory_reserved_slots": 4},
                }
            }
        }
    )
    rt_fill = build_runtime(vault_rrf)
    fill_out = rt_fill.recall_query("calibration", limit=5)
    assert len(fill_out["results"]) == 5
    assert fill_out["recall"]["degraded"] == {}

    # Kernel + escalation with fill fusion
    k_fill = RecallKernel(
        [pri, _StubProvider("bm25s", [f"memories/{ids[4]}.md", f"memories/{ids[5]}.md"])],
        resolvers=default_resolvers(repo.root),
        provider_configs={"fts": ProviderConfig(weight=1.0), "bm25s": ProviderConfig(weight=1.0)},
        fusion=FusionConfig(mode="fill", memory_reserved_slots=2, primary_providers=("fts",)),
    )
    k_out = search_with_escalation(
        k_fill,
        "calibration",
        RecallBoundary(tier="fast", sources=("fts", "missing_src"), limit=4),
        [SourceHint(source="bm25s", kind="category", benefit=1.0, cost=1.0)],
        max_steps=1,
    )
    # Escalation fused fts + bm25s with reserved=2 -> top 2 fts, remaining 2 bm25s
    assert k_out.ids == [ids[0], ids[1], ids[4], ids[5]]

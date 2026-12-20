"""Opt-in recall tiers, including the live Markdown resolver."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.recall.boundary import HEAVY_SOURCES, RecallBoundary
from memfw.recall.kernel import RecallKernel, SourceScope
from memfw.recall.policy import FilterPolicy, MemoryMeta
from memfw.recall.sag import StructureEdge
from memfw.runtime import build_runtime
from memfw.runtime.search import memory_search
from tests.test_recall_kernel import FakeProvider, MetaResolver


def test_sag_filters_before_and_after_expansion() -> None:
    class Resolver(MetaResolver):
        def structure_edges(self, seeds, policy, expired):
            assert seeds == ("seed",)
            yield StructureEdge(
                "seed", "related", ("one", "private", "foreign", "future", "deleted")
            )
            yield StructureEdge("one", "related", ("two",))
            yield StructureEdge("seed", "card", ("pending",))
            yield StructureEdge("seed", "wiki", ("wiki",), approved=True)

    metas = {key: MemoryMeta(key, "") for key in ("seed", "one", "two", "pending", "wiki")}
    metas.update(
        private=MemoryMeta("private", "", privacy="local-private"),
        foreign=MemoryMeta("foreign", "other"),
        future=MemoryMeta("future", "", valid_from="2027-01-01"),
        deleted=MemoryMeta("deleted", "", lifecycle="deleted"),
    )
    kernel = RecallKernel(
        [FakeProvider("fts", ["seed", "private"])], resolvers={"memory_id": Resolver(metas)}
    )
    result = kernel.search(
        "needle",
        RecallBoundary(
            tier="balanced",
            filters=FilterPolicy(as_of=datetime(2026, 1, 1, tzinfo=UTC)),
        ),
    )
    assert set(result.ids) == {"seed", "one", "wiki"}
    assert [row.source for row in result.scope] == ["fts", "sag"]


def test_balanced_reports_explicit_heavy_sources_without_running_them() -> None:
    class Resolver(MetaResolver):
        def structure_edges(self, seeds, policy, expired):
            return ()

    heavy = FakeProvider("pageindex", ["hidden"])
    kernel = RecallKernel(
        [FakeProvider("fts", ["seed"]), heavy],
        resolvers={"memory_id": Resolver({"seed": MemoryMeta("seed", "")})},
    )
    default = kernel.search("needle", RecallBoundary(tier="balanced"))
    assert [row.source for row in default.scope] == ["fts", "sag"]
    sources = ("fts", *HEAVY_SOURCES, "pageindex")
    result = kernel.search("needle", RecallBoundary(tier="balanced", sources=sources))
    assert result.ids == default.ids and not result.partial
    assert [row for row in result.scope if row.source in HEAVY_SOURCES] == [
        SourceScope(name, "skipped", "tier", 0, 0) for name in HEAVY_SOURCES
    ]
    failed = kernel.search(
        "needle", RecallBoundary(tier="balanced", sources=("missing", "pageindex"), scope="events")
    )
    assert failed.partial
    assert SourceScope("pageindex", "skipped", "tier", 0, 0) in failed.scope
    assert heavy.calls == 0


def test_accurate_has_one_ordered_bounded_wave() -> None:
    calls = []

    class Ordered(FakeProvider):
        def available(self):
            calls.append(self.name)
            return super().available()

    names = ["fts", "dense", "pageindex", "lightrag", "graphrag"]
    providers = [Ordered(name, [name]) for name in reversed(names)]
    resolver = MetaResolver({name: MemoryMeta(name, "") for name in names})
    kernel = RecallKernel(providers, resolvers={"memory_id": resolver})
    kernel.search("needle", RecallBoundary(tier="fast"))
    assert calls == ["fts"]
    calls.clear()
    result = kernel.search("needle", RecallBoundary(tier="accurate"))
    assert sorted(calls[:2]) == ["dense", "fts"]
    assert calls[2:] == ["pageindex", "lightrag"]
    assert set(result.ids) == set(names[:-1])
    assert result.scope[-1].reason == "step_limit"
    calls.clear()
    result = kernel.search("needle", RecallBoundary(tier="accurate", deadline_monotonic=0))
    assert not calls and not result.hits
    assert result.scope[-1].reason == "deadline"
    with pytest.raises(ValueError, match="tier"):
        kernel.search("needle", RecallBoundary(tier="ACCURATE"))
    assert not calls


def test_runtime_markdown_edges_and_unconfigured_views(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Far", "third", memory_id="far")
    repo.add("Next", "second", memory_id="next", related=["far"])
    repo.add("Sibling", "other", memory_id="sibling", about=["concept:abc"])
    repo.add("Secret", "hidden", memory_id="secret", privacy="local-private")
    repo.add(
        "Seed", "uniqueneedle", memory_id="seed", about=["concept:abc"], related=["next", "secret"]
    )
    runtime = build_runtime(repo.root)
    payload = memory_search(
        runtime,
        repo,
        "uniqueneedle",
        10,
        tier="accurate",
        mode="two_stage",
        source="",
        include_history=False,
        as_of=None,
        rounds=None,
        scope="",
        policy="strict",
        labels=False,
        client_message=lambda text, root: text,
    )
    assert {row["id"] for row in payload["results"]} == {"seed", "next", "sibling"}
    assert payload["tier"] == "accurate"
    assert payload["scopes"][-3:] == [
        {"source": name, "status": "skipped", "reason": "not_configured"}
        for name in ("pageindex", "lightrag", "graphrag")
    ]


@pytest.mark.parametrize("tier", ["balanced", "accurate"])
def test_fixed_waves_reject_rounds_and_ignore_shadow_hooks(tmp_path: Path, tier: str) -> None:
    from unittest.mock import Mock

    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Seed", "uniqueneedle", memory_id="seed")
    runtime = build_runtime(repo.root)
    with pytest.raises(ValueError, match=f"rounds is not supported for tier={tier}"):
        runtime.search("uniqueneedle", tier=tier, rounds=1)

    keep, event_keep, runner = Mock(), Mock(), Mock()
    payload = runtime.search(
        "uniqueneedle", tier=tier, search_scope="all",
        shadow_keep=keep, shadow_event_keep=event_keep, shadow_log_runner=runner,
    )
    assert [row["id"] for row in payload["results"]] == ["seed"]
    assert "events" in payload
    assert not keep.mock_calls and not event_keep.mock_calls and not runner.mock_calls


def test_fleet_dispatch_and_tombstones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3

    from memfw.mcp.server import Gateway
    from memfw.runtime.fleet_compat import FleetCompatEngine

    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Allowed", "child", memory_id="allowed", privacy="public")
    repo.add("Blocked", "child", memory_id="blocked", privacy="public")
    repo.add(
        "Seed", "uniqueneedle", memory_id="seed", related=["allowed", "blocked"], privacy="public"
    )
    build_runtime(repo.root).ensure_index(repo)
    database = tmp_path / "catalog.sqlite"
    with sqlite3.connect(database) as conn:
        conn.execute("create table tombstones(ref, reason, time)")
        conn.execute(
            "insert into tombstones values('mem:blocked','removed','2026-01-01T00:00:00Z')"
        )
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    gateway = Gateway(repo.root, tenant="", entity_enabled=False, allowed_sources=())
    engine = FleetCompatEngine(gateway, client_message=lambda text, root: text)
    args = {"query": "uniqueneedle", "tier": "balanced"}
    result = engine._compat_memory_search(args)
    assert {row["id"] for row in result["results"]} == {"seed", "allowed"}
    assert result["tier"] == "balanced"
    recall = engine._compat_recall(args)
    assert recall["tier"] == "balanced"
    for payload in (result, recall):
        assert not any(row["source"] in HEAVY_SOURCES for row in payload["scopes"])
    assert any(row["source"] == "sag" and row["status"] == "ok" for row in recall["scopes"])
    assert "blocked" not in str(recall["results"])
    assert engine._compat_recall(dict(args, tier="wrong"))["ok"] is False


def test_approved_markdown_only_and_all_citations_must_clear(tmp_path: Path) -> None:
    import yaml

    from memfw.recall.builtin import VaultIdResolver

    repo = Repository(tmp_path / "vault")
    repo.init()
    for ref in ("seed", "cardhit", "wikihit", "pending", "hiddenlink", "expired", "secret"):
        repo.add(
            ref,
            ref,
            memory_id=ref,
            about=["concept:abc"] if ref == "seed" else [],
            privacy="local-private" if ref == "secret" else "public",
        )
    for ref in ("cardhit", "wikihit", "pending", "hiddenlink", "expired"):
        card = ref == "cardhit"
        directory = repo.root / ("knowledge/cards" if card else "wiki/concepts")
        directory.mkdir(parents=True, exist_ok=True)
        header = dict(
            approved=ref != "pending",
            tenant="",
            privacy="public",
            source_refs=["seed", ref],
            concept="concept:abc",
        )
        if card:
            header.update(id=ref, kind="insight", status="complete")
        if ref == "hiddenlink":
            header["source_refs"].append("secret")
        if ref == "expired":
            header["valid_to"] = "2001-01-01"
        (directory / f"{ref}.md").write_text("---\n" + yaml.safe_dump(header) + "---\nClaim\n")
    kernel = RecallKernel(
        [FakeProvider("fts", ["seed"])], resolvers={"memory_id": VaultIdResolver(repo.root)}
    )
    result = kernel.search("needle", RecallBoundary(tier="balanced"))
    assert set(result.ids) == {"seed", "cardhit", "wikihit"}


def test_skips_and_deadline_do_not_start_later_work() -> None:
    import threading

    gate = threading.Event()
    first = FakeProvider("pageindex", ["seed"], block=gate)
    last = FakeProvider("graphrag", ["seed"])
    kernel = RecallKernel([first, last], resolvers={"memory_id": MetaResolver({})})
    try:
        result = kernel.search(
            "needle",
            RecallBoundary(
                tier="accurate", total_timeout_seconds=0.08, skip=frozenset({"lightrag"})
            ),
        )
        assert last.calls == 0
        assert [(s.source, s.reason) for s in result.scope[-2:]] == [
            ("lightrag", "caller_skip"),
            ("graphrag", "deadline"),
        ]
    finally:
        gate.set()


def test_fast_wire_shape_and_explicit_source_boundary() -> None:
    from dataclasses import asdict

    fts = FakeProvider("fts", ["seed"])
    graph = FakeProvider("graphrag", ["other"])
    resolver = MetaResolver({name: MemoryMeta(name, "") for name in ("seed", "other")})
    kernel = RecallKernel([fts, graph], resolvers={"memory_id": resolver})
    fast = kernel.search("needle", RecallBoundary(tier="fast"))
    assert fast.tier == "fast"
    assert "tier" not in asdict(fast) and "segments" not in asdict(fast)
    assert [row.source for row in fast.scope] == ["fts", "conversations"]
    restricted = kernel.search("needle", RecallBoundary(tier="accurate", sources=("fts",)))
    assert restricted.tier == "accurate"
    assert restricted.ids == ["seed"] and graph.calls == 0
    with pytest.raises(ValueError, match="strict"):
        kernel.search(
            "needle", RecallBoundary(tier="balanced", filters=FilterPolicy.compat_fts(tenant=""))
        )


def test_caller_admission_cannot_be_evaded_by_a_second_source() -> None:
    class Resolver(MetaResolver):
        def structure_edges(self, seeds, policy, expired):
            yield StructureEdge("seed", "related", ("hidden",))

    resolver = Resolver({name: MemoryMeta(name, "") for name in ("seed", "hidden")})
    kernel = RecallKernel(
        [FakeProvider("fts", ["seed"]), FakeProvider("graphrag", ["hidden"])],
        resolvers={"memory_id": resolver},
        candidate_admit_for_query=lambda query: lambda ref: ref != "hidden",
        candidate_admit_providers=frozenset({"fts"}),
    )
    result = kernel.search("needle", RecallBoundary(tier="accurate"))
    assert result.ids == ["seed"]
    assert result.scope[-1].source == "graphrag" and result.scope[-1].status == "ok"

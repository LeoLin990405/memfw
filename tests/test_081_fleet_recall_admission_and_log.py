"""Fleet entry point regressions for 0.8.1 recall admission and trace isolation."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Thread
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex, readonly
from memfw.mcp.server import Gateway
from memfw.ports.types import Candidate, RecallBudget
from memfw.recall import Coordinator, FilterPolicy, MemoryMeta, ProviderConfig, RecallResult
from memfw.runtime import fleet_compat as fleet_module
from memfw.runtime import recall_shadow
from tests.test_cursor_081_shadowlog_hold import ONLY_IDS, _read_shadow_row
from tests.test_recall_coordinator import FakeProvider, MetaResolver
from tests.test_wire_fleet_notes_gateway import _call_tool


def _configure(repo: Repository, recall: dict[str, Any]) -> None:
    config = repo.read_config()
    config["runtime"] = {"recall": recall}
    repo.configure(config)


def _gateway(repo: Repository) -> Gateway:
    return Gateway(repo.root, app="codex", fleet_compat=True, clearance="public")


def test_fleet_two_stage_cjk_scores_ignore_excluded_adapter_candidate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = Repository(tmp_path.resolve() / "vault")
    repo.init()
    repo.add("Visible A", "Calibrator 迁移方法。", memory_id="visible-a", privacy="public",
             tags=["fleet_path:visible-a.md"])
    repo.add("Visible B", "Calibrator Calibrator 迁移迁移，继续迁移。",
             memory_id="visible-b", privacy="public", tags=["fleet_path:visible-b.md"])
    sidecar = repo.root / "status" / "memory-meta-index.json"
    sidecar.parent.mkdir(exist_ok=True)
    sidecar.write_text(json.dumps({"items": [
        {"path": "visible-a.md", "okf_status": "confirmed"},
        {"path": "visible-b.md", "okf_status": "confirmed"},
        {"path": "excluded.md", "okf_status": "deprecated"},
    ]}), encoding="utf-8")
    _configure(repo, {"adapter_mode": "on", "adapters": [{
        "factory": ONLY_IDS, "weight": 10.0,
        "options": {"name": "test-adapter", "ids": ["excluded", "visible-a", "visible-b"]},
    }]})
    gateway = _gateway(repo)

    def search(mode: str) -> list[tuple[str, float, tuple[str, ...]]]:
        page, error = _call_tool(gateway, "memory_search", {
            "query": "迁移 Calibrator", "mode": mode, "status": "confirmed", "limit": 2,
        }, capsys=capsys)
        assert not error, page
        return [(row["id"], row["score"], tuple(row.get("providers", ())))
                for row in page["results"]]

    MemoryIndex(repo.index_path).rebuild(repo)
    baseline_fts = search("fts")
    baseline_two_stage = search("two_stage")
    assert {row[0] for row in baseline_two_stage} == {"visible-a", "visible-b"}
    assert all("test-adapter" in row[2] for row in baseline_two_stage)

    repo.add("Calibrator", "Calibrator 迁移 " * 30, memory_id="excluded", privacy="public",
             tags=["fleet_path:excluded.md"])
    MemoryIndex(repo.index_path).rebuild(repo)

    assert search("fts") == baseline_fts
    assert search("two_stage") == baseline_two_stage


@pytest.mark.parametrize(
    ("query", "older_body"),
    [("迁移 Calibrator", "迁移 Calibrator"), ("Calibration", "Older fixture")],
    ids=["mixed-cjk", "english"],
)
def test_fleet_recall_since_admission_uses_adapter_candidate_budget(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], query: str, older_body: str,
) -> None:
    repo = Repository(tmp_path.resolve() / "vault", clock=lambda: datetime(2026, 2, 1, tzinfo=UTC))
    repo.init()
    repo.add("Lexical match", query, memory_id="visible-lexical", privacy="public")
    repo.add("Adapter match", "Standalone fixture", memory_id="visible-adapter", privacy="public")
    old_ids = [f"old-{index:02d}" for index in range(51)]
    older = Repository(repo.root, clock=lambda: datetime(2025, 1, 1, tzinfo=UTC))
    for identifier in old_ids:
        older.add("Old match", older_body, memory_id=identifier, privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)

    hits: dict[int, list[tuple[str, float, tuple[str, ...]]]] = {}
    counts: dict[int, tuple[int, int | None, int | None, int]] = {}
    for num_old in (0, 19, 20, 48, 49, 50, 51):
        _configure(repo, {"adapter_mode": "on", "adapters": [{
            "factory": ONLY_IDS, "weight": 1.0,
            "options": {"name": "test-adapter", "ids": [*old_ids[:num_old], "visible-adapter"]},
        }]})
        page, error = _call_tool(_gateway(repo), "recall", {
            "query": query, "since": "2026-01-01T00:00:00Z", "limit": 2,
        }, capsys=capsys)
        assert not error and page["ok"] and page["degraded"] == {}, page
        hits[num_old] = [
            (row["id"], row["score"], tuple(row["providers"])) for row in page["results"]
        ]
        category = page["retrieval_health"]["by_source"]["other"]
        adapter = category.get("adapter_admission", {}).get("test-adapter", {})
        counts[num_old] = (
            category["candidate_count"], adapter.get("candidate_count"),
            adapter.get("admitted_count"), category["hit_count"],
        )

    lexical = [("visible-lexical", 0.016393, ("fts",))]
    combined = [*lexical, ("visible-adapter", 0.016129, ("test-adapter",))]
    assert hits == {0: combined, 19: combined, 20: combined, 48: combined, 49: combined,
                    50: lexical, 51: lexical}
    assert counts == {
        0: (1, 1, 1, 1), 19: (20, 20, 1, 1), 20: (21, 21, 1, 1), 48: (49, 49, 1, 1),
        49: (50, 50, 1, 1), 50: (50, 50, 0, 0), 51: (50, 50, 0, 0),
    }


@pytest.mark.parametrize("query", ["Calibration", "迁移 Calibrator"], ids=["english", "mixed-cjk"])
def test_fleet_recall_reports_withheld_adapter_ids_once_across_rounds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, query: str,
) -> None:
    repo = Repository(tmp_path.resolve() / "vault", clock=lambda: datetime(2025, 1, 1, tzinfo=UTC))
    repo.init()
    repo.add("Older fixture", "Past procedure", memory_id="old-adapter", privacy="public")
    latest = Repository(repo.root, clock=lambda: datetime(2026, 2, 1, tzinfo=UTC))
    latest.add("Matching fixture", query, memory_id="visible-lexical", privacy="public")
    latest.add("Adapter fixture", "Unique synthetic text", memory_id="visible-adapter",
               privacy="public")
    latest.add("Private fixture", "Standalone restricted material", memory_id="private-adapter",
               privacy="local-private")
    latest.add("Retired fixture", "Standalone archived material", memory_id="retired-adapter",
               privacy="public", tags=["lifecycle:retired"])
    latest.add("Unmatched fixture", "Unrelated material", memory_id="unmatched-private",
               privacy="local-private")
    _configure(repo, {"adapter_mode": "on", "adapters": [
        {"factory": ONLY_IDS, "options": {"name": name, "ids": [
            "private-adapter", "retired-adapter", "old-adapter", "visible-adapter",
        ]}} for name in ("first-adapter", "second-adapter")
    ]})
    MemoryIndex(repo.index_path).rebuild(repo)
    monkeypatch.setattr(fleet_module, "_expand_ontology_terms", lambda *_a, **_kw: {
        "expanded": ["synthetic alias"], "matched_oids": ["synthetic-concept"],
    })

    page, error = _call_tool(_gateway(repo), "recall", {
        "query": query, "since": "2026-01-01T00:00:00Z", "limit": 2,
    }, capsys=capsys)

    assert not error and page["ok"] and page["degraded"] == {}, page
    assert {row["id"] for row in page["results"]} == {"visible-lexical", "visible-adapter"}
    assert page["output_meta"]["withheld"] == {"privacy": 1, "tenant": 0, "retired": 1, "other": 0}
    reasons = {
        reason for reason in page["retrieval_health"]["reasons"] if reason.startswith("withheld:")
    }
    assert reasons == {"withheld:privacy:1", "withheld:retired:1"}
    encoded = json.dumps(page)
    assert all(identifier not in encoded for identifier in (
        "old-adapter", "private-adapter", "retired-adapter", "unmatched-private",
    ))


def test_adapter_diagnostics_count_raw_rows_without_scanning_past_budget() -> None:
    class ExcessCandidates(list[Candidate]):
        def __iter__(self) -> Iterator[Candidate]:
            yield from self[:2]
            raise AssertionError("tried to read the response beyond the candidate budget")

    candidates = ExcessCandidates(
        Candidate(ref=ref, ref_kind="memory_id", score=1.0 / rank, provider="adapter", rank=rank)
        for rank, ref in enumerate(("old", "eligible", "beyond"), start=1)
    )
    provider = FakeProvider("adapter", result=candidates)
    coordinator = Coordinator(
        [provider],
        resolvers={"memory_id": MetaResolver({
            ref: MemoryMeta(memory_id=ref, tenant="", source="manual")
            for ref in ("old", "eligible", "beyond")
        })},
        configs={provider.name: ProviderConfig(budget=RecallBudget(max_candidates=2))},
        candidate_admit=lambda ref: ref != "old",
        candidate_admit_providers=frozenset({provider.name}),
    )

    result = coordinator.search("calibration", limit=1, policy=FilterPolicy())

    assert provider.calls[0]["limit"] == 2
    assert result.ids == ["eligible"]
    (report,) = result.metrics.providers
    assert (report.candidates, report.kept) == (3, 1)


def test_adapter_output_validation_uses_provider_deadline_and_slot() -> None:
    entered, release, completed = Event(), Event(), Event()
    results: list[RecallResult] = []

    class SlowCandidates(list[Candidate]):
        def __len__(self) -> int:
            entered.set()
            assert release.wait(7)
            return super().__len__()

    provider = FakeProvider("adapter", result=SlowCandidates())
    coordinator = Coordinator(
        [provider], resolvers={},
        configs={provider.name: ProviderConfig(budget=RecallBudget(timeout_seconds=0.75))},
        candidate_admit=lambda _ref: True,
        candidate_admit_providers=frozenset({provider.name}),
    )

    def search() -> None:
        results.append(coordinator.search("calibration", policy=FilterPolicy()))
        completed.set()

    caller = Thread(target=search, daemon=True)
    caller.start()
    try:
        assert entered.wait(2)
        assert completed.wait(3)
        assert results[0].labels.degraded == {provider.name: "timeout"}
        assert coordinator.inflight("provider:adapter") == 1
        again = coordinator.search("calibration", policy=FilterPolicy())
        assert again.labels.degraded == {provider.name: "busy"}
        assert len(provider.calls) == 1
    finally:
        release.set()
        caller.join(2)


def test_resolved_candidate_admission_obeys_deadline_and_keeps_worker_slot() -> None:
    entered, release, completed = Event(), Event(), Event()
    attempted: list[str] = []
    results: list[RecallResult] = []

    def admit(memory_id: str) -> bool:
        attempted.append(memory_id)
        entered.set()
        assert release.wait(5)
        return True

    coordinator = Coordinator(
        [FakeProvider("fts", ["mismatch", "valid"], lexical=True)],
        resolvers={"memory_id": MetaResolver({
            "mismatch": MemoryMeta(memory_id="other", tenant="", source="manual"),
            "valid": MemoryMeta(memory_id="valid", tenant="", source="manual"),
        })},
        candidate_admit=admit,
        total_timeout=0.4,
    )

    def search() -> None:
        try:
            results.append(coordinator.search("迁移 Calibrator", policy=FilterPolicy()))
        finally:
            completed.set()

    caller = Thread(target=search, daemon=True)
    caller.start()
    try:
        assert entered.wait(1.5)
        assert completed.wait(1.5)
        assert results[0].ids == []
        assert results[0].labels.resolvers_degraded == {"candidate_admission": "timeout"}
        again = coordinator.search("迁移 Calibrator", policy=FilterPolicy())
        assert again.ids == []
        assert again.labels.resolvers_degraded == {"candidate_admission": "busy"}
        assert attempted == ["valid"]
    finally:
        release.set()
        caller.join(2)


@pytest.mark.parametrize("failure", ["busy", "error", "timeout"])
def test_fleet_recall_reports_failed_adapter_admission_and_keeps_lexical_hit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    repo = Repository(tmp_path.resolve() / "vault", clock=lambda: datetime(2026, 2, 1, tzinfo=UTC))
    repo.init()
    repo.add("Lexical match", "迁移 Calibrator", memory_id="visible-lexical", privacy="public")
    repo.add("Adapter match", "Standalone fixture", memory_id="visible-adapter", privacy="public")
    repo.add("Private fixture", "Unrelated material", memory_id="private-adapter",
             privacy="local-private")
    older = Repository(repo.root, clock=lambda: datetime(2025, 1, 1, tzinfo=UTC))
    older.add("Old alias", "Standalone fixture", memory_id="old-fts-alias", privacy="public")
    _configure(repo, {"adapter_mode": "on", "adapters": [{
        "factory": ONLY_IDS,
        "options": {"name": "test-adapter", "ids": [
            "private-adapter", "visible-adapter", "visible-lexical",
        ]},
    }]})
    MemoryIndex(repo.index_path).rebuild(repo)
    gateway = _gateway(repo)
    request = {"query": "迁移 Calibrator", "since": "2026-01-01T00:00:00Z", "limit": 2}
    search_vault = readonly.search_vault

    def append_old_alias(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = search_vault(*args, **kwargs)
        # Mimic an alias row appended after corpus admission inside the read-only search.
        result["results"].append({"id": "old-fts-alias", "score": 1.0, "source": "manual"})
        return result

    monkeypatch.setattr(readonly, "search_vault", append_old_alias)
    page, error = _call_tool(gateway, "recall", request, capsys=capsys)
    assert not error and page["degraded"] == {}
    assert {row["id"] for row in page["results"]} == {"visible-lexical", "visible-adapter"}
    assert page["output_meta"]["withheld"]["privacy"] == 1

    rejected_private, entered, release, finished = Event(), Event(), Event(), Event()

    def fail_admission(_admission: Any, _root: Path, memory_id: str) -> bool | str:
        if memory_id == "private-adapter":
            rejected_private.set()
            return "privacy"
        if failure == "error":
            raise OSError("synthetic hidden failure")
        entered.set()
        try:
            assert release.wait(10)
            return True
        finally:
            finished.set()

    reserve_key = "resolver:candidate_admission"
    if failure == "busy":
        assert gateway.runtime.recall_inflight.reserve(reserve_key, 1)
    monkeypatch.setattr(
        fleet_module._FleetSearchAdmission, "adapter_candidate_decision", fail_admission,
    )
    started = time.monotonic()
    try:
        page, error = _call_tool(gateway, "recall", request, capsys=capsys)
        if failure == "timeout":
            assert entered.is_set() and not finished.is_set()
            assert time.monotonic() - started < 7
    finally:
        if failure == "busy":
            gateway.runtime.recall_inflight.release(reserve_key)
        release.set()
        if entered.is_set():
            assert finished.wait(2)

    assert not error and page["ok"]
    assert rejected_private.is_set() is (failure != "busy")
    assert page["degraded"] == {"test-adapter": f"candidate_admission_{failure}"}
    health = page["retrieval_health"]
    assert f"source_{failure}:test-adapter" in health["reasons"]
    assert not any(reason.startswith("withheld:") for reason in health["reasons"])
    assert page["output_meta"]["withheld"] == {"privacy": 0, "tenant": 0, "retired": 0, "other": 0}
    assert health["by_source"]["memory"]["candidate_count"] == 1
    assert [(row["id"], row["providers"]) for row in page["results"]] == [
        ("visible-lexical", ["fts"]),
    ]
    assert "synthetic hidden failure" not in json.dumps(page)


def test_fleet_recall_hung_log_keeps_main_slot_available(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    area = tmp_path.resolve()
    repo = Repository(area / "vault")
    repo.init()
    repo.add("Calibration", "Calibration procedure", memory_id="mem-cal-01", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    log = area / "outside" / "trace.jsonl"
    _configure(repo, {"adapter_mode": "on", "total_timeout_seconds": 0.4,
                      "max_inflight": 1, "shadow_log": str(log)})
    gateway = _gateway(repo)
    entered, release = Event(), Event()
    finished = (Event(), Event())
    real_append = recall_shadow.append_recall_shadow
    append_count = 0

    def stalled_append(*args: Any, **kwargs: Any) -> None:
        nonlocal append_count
        attempt = append_count
        append_count += 1
        entered.set()
        try:
            assert release.wait(6)
            real_append(*args, **kwargs)
        finally:
            finished[attempt].set()

    def recall(gw: Gateway) -> tuple[list[str], Any]:
        page, error = _call_tool(gw, "recall", {"query": "calibration"}, capsys=capsys)
        assert not error, page
        return [row["id"] for row in page["results"]], page["degraded"].get("memory")

    monkeypatch.setattr(recall_shadow, "_warned_reasons", set())
    monkeypatch.setattr(recall_shadow, "append_recall_shadow", stalled_append)
    try:
        assert recall(gateway) == (["mem-cal-01"], None)
        assert entered.wait(2) and not finished[0].is_set()
        assert recall(gateway) == (["mem-cal-01"], None)
        assert recall(gateway) == (["mem-cal-01"], None)
        assert not finished[0].is_set()
        assert append_count == 1
        assert recall(_gateway(repo)) == (["mem-cal-01"], None)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and append_count < 2:
            time.sleep(0.01)
        assert append_count == 2
        assert [record.message for record in caplog.records].count("shadow_log_failed") >= 1
    finally:
        time.sleep(0.45)
        release.set()
        assert all(event.wait(3) for event in finished[:append_count])
    assert not log.exists()


def test_fleet_shadow_log_rechecks_since_lifecycle_and_keeps_shadow_only_hit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    area = tmp_path.resolve()
    repo = Repository(area / "vault", clock=lambda: datetime(2025, 1, 1, tzinfo=UTC))
    repo.init()
    old_ids = [f"old-public-{index:02d}" for index in range(20)]
    for memory_id in old_ids:
        repo.add("Older public match", "迁移 Calibrator", memory_id=memory_id, privacy="public")
    latest = Repository(repo.root, clock=lambda: datetime(2026, 2, 1, tzinfo=UTC))
    latest.add("Current public match", "迁移 Calibrator", memory_id="new-public", privacy="public")
    latest.add("Current private match", "迁移 Calibrator", memory_id="new-private",
               privacy="local-private")
    latest.add("Current retired match", "迁移 Calibrator", memory_id="retired-public",
               privacy="public", tags=["lifecycle:retired"])
    latest.add("Adapter-only match", "Standalone fixture", memory_id="shadow-only",
               privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    log = area / "outside" / "trace.jsonl"
    _configure(repo, {"adapter_mode": "shadow", "shadow_log": str(log), "adapters": [{
        "factory": ONLY_IDS, "weight": 50.0,
        "options": {"ids": [*old_ids, "retired-public", "new-private", "shadow-only"]},
    }]})

    page, error = _call_tool(_gateway(repo), "recall", {
        "query": "迁移 Calibrator", "since": "2026-01-01T00:00:00Z", "limit": 2,
    }, capsys=capsys)
    assert not error, page
    assert [row["id"] for row in page["results"]] == ["new-public"]
    row = _read_shadow_row(log)
    assert set(row["ids"]) == {"new-public", "shadow-only"}
    assert row["count"] == 2

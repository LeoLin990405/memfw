"""Paired-corpus regressions for Fleet short-CJK ranking admission."""

from __future__ import annotations

import json
import sqlite3
import statistics
import subprocess
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex, readonly
from memfw.mcp.server import Gateway
from memfw.memory_hybrid import MemoryHybridRetriever
from memfw.runtime import fleet_compat
from memfw.runtime.runtime import Runtime


def stamp_memory(repo: Repository, identifier: str, stamp: str) -> None:
    path = repo.root / "memories" / f"{identifier}.md"
    lines = path.read_text(encoding="utf-8").splitlines()
    for n, line in enumerate(lines):
        if line.startswith(("recorded_at:", "created_at:", "updated_at:")):
            lines[n] = f"{line.split(':', 1)[0]}: {stamp}"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.mark.parametrize("query", ["迁移", "迁移 Calibrator"])
@pytest.mark.parametrize(
    "case",
    [
        "default", "strict", "status", "supplement", "two_stage", "since", "as_of",
        "hybrid_as_of", "fresh",
    ],
)
def test_fleet_short_cjk_filtered_matches_leave_scores_unchanged(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    query: str,
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    for identifier, body in (
        ("visible-a", "Calibrator 迁移方法。"),
        ("visible-b", "Calibrator Calibrator 迁移迁移，继续迁移。"),
    ):
        repo.add(
            identifier, body, memory_id=identifier, privacy="public",
            tags=[f"fleet_path:{identifier}.md"],
        )
    tool = "memory_search"
    args: dict[str, Any] = {"query": query, "mode": "fts", "limit": 10}
    if case == "strict":
        args.update(policy="strict", mode="two_stage")
    elif case == "fresh":
        args["fresh_only"] = True
    elif case in ("status", "supplement"):
        args["status"] = "confirmed"
        sidecar = repo.root / "status" / "memory-meta-index.json"
        sidecar.parent.mkdir(exist_ok=True)
        sidecar.write_text(json.dumps({"items": [
            {"path": f"{identifier}.md", "okf_status": "confirmed"}
            for identifier in ("visible-a", "visible-b")
        ]}), encoding="utf-8")
    elif case == "two_stage":
        args["mode"] = "two_stage"
    elif case in ("as_of", "hybrid_as_of"):
        args["as_of"] = "2020-01-01T00:00:00Z"
        for identifier in ("visible-a", "visible-b"):
            stamp_memory(repo, identifier, "2000-01-01T00:00:00Z")
        MemoryIndex(repo.index_path).rebuild(repo)
        if case == "hybrid_as_of":
            args["mode"] = "hybrid"
            MemoryHybridRetriever(repo).rebuild()
    elif case == "since":
        tool = "recall"
        args = {"query": query, "since": "2020-01-01T00:00:00Z", "limit": 10}

    provider_scores: list[tuple[str, float, float | None]] = []
    if case in ("strict", "since"):
        search_index = readonly.search_vault

        def trace_index(*args: Any, **kwargs: Any) -> dict[str, Any]:
            result = search_index(*args, **kwargs)
            provider_scores.extend(
                (row["id"], row["score"], row.get("raw_score"))
                for row in result["results"]
                if row["id"].startswith("visible-")
            )
            return result

        monkeypatch.setattr(readonly, "search_vault", trace_index)

    if case == "supplement":
        search = Runtime.search

        def empty_primary(self: Runtime, *args: Any, **kwargs: Any) -> dict[str, Any]:
            result = search(self, *args, **kwargs)
            return {**result, "results": []}

        monkeypatch.setattr(Runtime, "search", empty_primary)

    gateway = Gateway(repo.root, fleet_compat=True, clearance="public", app="codex")

    def search_page() -> tuple[list[tuple[str, float, float | None]], dict[str, int]]:
        gateway.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": tool, "arguments": args,
        }})
        envelope = json.loads(capsys.readouterr().out.splitlines()[-1])["result"]
        assert not envelope.get("isError", False), envelope
        payload = json.loads(envelope["content"][0]["text"])
        return (
            [(hit["id"], hit["score"], hit.get("raw_score")) for hit in payload["results"]],
            payload["output_meta"]["withheld"],
        )

    before, _ = search_page()
    assert {identifier for identifier, _, _ in before} == {"visible-a", "visible-b"}

    before_provider_scores = provider_scores.copy()
    provider_scores.clear()
    identifier = "excluded"
    tags = []
    if case in ("default", "strict", "two_stage"):
        tags = ["lifecycle:retired"]
    elif case == "fresh":
        tags = ["fleet_path:excluded.md"]
        sidecar = repo.root / "status" / "memory-meta-index.json"
        sidecar.parent.mkdir(exist_ok=True)
        sidecar.write_text(json.dumps({"items": [
            {"path": "visible-a.md", "okf_status": "confirmed"},
            {"path": "visible-b.md", "okf_status": "confirmed"},
            {"path": "excluded.md", "okf_status": "deprecated"},
        ]}), encoding="utf-8")
    repo.add(
        "Calibrator", "Calibrator 迁移 " * 30, memory_id=identifier, privacy="public", tags=tags,
    )
    if case == "since":
        stamp_memory(repo, identifier, "2000-01-01T00:00:00Z")
    MemoryIndex(repo.index_path).rebuild(repo)
    if case == "hybrid_as_of":
        MemoryHybridRetriever(repo).rebuild()
    after, withheld = search_page()

    assert after == before
    if case in ("strict", "since"):
        assert before_provider_scores
        assert provider_scores == before_provider_scores
    if case in ("default", "two_stage"):
        assert withheld["retired"] == 1


_WARM_QUERIES = ("迁移", "迁移 Calibrator", "Calibrator")


def _search_scores(root: Path, query: str) -> list[list[str | float]]:
    result = readonly.search_vault(root, query, clearance="public")
    scores = [[row["id"], row["score"], row["raw_score"]] for row in result["results"]]
    assert len(scores) == (1 if query == "Calibrator" else 2)
    return scores


def _measure_warm_search(root: Path) -> dict[str, Any]:
    scores = {}
    medians = {}
    for query in _WARM_QUERIES:
        scores[query] = _search_scores(root, query)
        samples = []
        for _ in range(5):
            start = time.perf_counter()
            found = _search_scores(root, query)
            samples.append((time.perf_counter() - start) * 1000)
            assert found == scores[query]
        medians[query] = statistics.median(samples)
    return {"scores": scores, "medians": medians}


# 50 ms median threshold; the G3 r3 re-audit saw it fail at load1 >= 25 on the baseline too.
@pytest.mark.load_sensitive
def test_warm_short_cjk_503_row_audit(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    for identifier, body in (
        ("match-a", "迁移备份。Calibrator report."),
        ("match-b", "迁移迁移。Auxiliary calibration."),
        ("benchmark-filler", "An unrelated synthetic memory about ordinary English."),
    ):
        repo.add(identifier, body, memory_id=identifier, privacy="public")
    memories = repo.root / "memories"
    template = (memories / "benchmark-filler.md").read_text(encoding="utf-8")
    for index in range(500):
        identifier = f"filler-{index:05d}"
        (memories / f"{identifier}.md").write_text(
            template.replace("benchmark-filler", identifier), encoding="utf-8"
        )
    MemoryIndex(repo.index_path).rebuild(repo)
    with sqlite3.connect(repo.index_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM memory_fts").fetchone()[0] == 503
        schema = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'memory_fts'"
        ).fetchone()[0]
        assert "trigram" in schema
    guarded_scores = {query: _search_scores(repo.root, query) for query in _WARM_QUERIES}

    # Keep pytest's file-access guard active for fixture creation and correctness.
    # Only the warmed timing runs in a fresh process with an isolated environment.
    home = tmp_path / "benchmark-home"
    home.mkdir()
    checkout = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, "-m", "tests.test_cjk_fleet_admission_snapshot", str(repo.root)],
        cwd=checkout,
        env={
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / "config"),
            "XDG_CACHE_HOME": str(home / "cache"),
            "XDG_DATA_HOME": str(home / "data"),
            "XDG_STATE_HOME": str(home / "state"),
            "TMPDIR": str(tmp_path),
            "PYTHONPATH": str(checkout / "src"),
            "PYTHONNOUSERSITE": "1",
            "PYTHONUTF8": "1",
        },
        encoding="utf-8",
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    measured = json.loads(completed.stdout)
    assert measured["scores"] == guarded_scores
    medians = measured["medians"]
    print(f"503-row warmed median ms: {medians}")
    assert medians["迁移"] <= 50 and medians["迁移 Calibrator"] <= 50


def test_short_cjk_cache_invalidates_on_markdown_and_index_revision(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    for identifier in ("visible", "mutable"):
        repo.add("Calibrator", "迁移 Calibrator", memory_id=identifier, privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    search = readonly.search_vault

    def query(clearance: str = "public") -> list[tuple[str, float, float]]:
        return [
            (row["id"], row["score"], row["raw_score"])
            for row in search(repo.root, "迁移 Calibrator", clearance=clearance)["results"]
        ]

    assert {row[0] for row in query()} == {"visible", "mutable"}
    initial = readonly._cached_cjk_document_payload.cache_info()
    query()
    warm = readonly._cached_cjk_document_payload.cache_info()
    assert warm.hits == initial.hits + 2
    assert warm.misses == initial.misses

    path = repo.root / "memories" / "mutable.md"
    original = path.read_text(encoding="utf-8")
    path.write_text(original.replace("privacy: public", "privacy: shared"), encoding="utf-8")
    public = query()
    assert [row[0] for row in public] == ["visible"]
    narrowed = readonly._cached_cjk_document_payload.cache_info()
    assert {row[0] for row in query("public,shared")} == {"visible", "mutable"}
    widened = readonly._cached_cjk_document_payload.cache_info()
    assert widened.misses == narrowed.misses + 2
    assert query() == public
    assert readonly._cached_cjk_document_payload.cache_info().misses == widened.misses

    path.write_text(original, encoding="utf-8")
    MemoryIndex(repo.index_path).rebuild(repo)
    reindexed = readonly._cached_cjk_document_payload.cache_info()
    assert {row[0] for row in query()} == {"visible", "mutable"}
    assert readonly._cached_cjk_document_payload.cache_info().misses == reindexed.misses + 2

    path.write_text(original.replace("privacy: public", "privacy: public\nprivacy: public"),
                    encoding="utf-8")
    assert query() == public


def test_fleet_short_cjk_cache_rechecks_sidecar_without_reindex(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Calibrator", "迁移 Calibrator", memory_id="visible", privacy="public")
    gateway = Gateway(repo.root, fleet_compat=True, clearance="public", app="codex")

    def query(*, fresh_only: bool = False) -> list[tuple[str, float, float | None]]:
        gateway.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "memory_search",
            "arguments": {
                "query": "迁移 Calibrator", "mode": "fts", "fresh_only": fresh_only,
            },
        }})
        envelope = json.loads(capsys.readouterr().out.splitlines()[-1])["result"]
        assert not envelope.get("isError", False)
        payload = json.loads(envelope["content"][0]["text"])
        return [(row["id"], row["score"], row.get("raw_score")) for row in payload["results"]]

    single = query()
    cached_before = fleet_compat._cached_cjk_live_metadata.cache_info()
    assert query() == single
    cached_after = fleet_compat._cached_cjk_live_metadata.cache_info()
    assert cached_after.hits > cached_before.hits
    assert cached_after.misses == cached_before.misses
    repo.add(
        "Calibrator Calibrator", "迁移 Calibrator", memory_id="mutable", privacy="public",
        tags=["fleet_path:mutable.md"],
    )
    before = query()
    assert {row[0] for row in before} == {"visible", "mutable"}
    sidecar = repo.root / "status" / "memory-meta-index.json"
    sidecar.parent.mkdir(exist_ok=True)
    sidecar.write_text(json.dumps({"items": [
        {"path": "mutable.md", "lifecycle": "retired"},
    ]}), encoding="utf-8")
    assert query() == single
    sidecar.write_text(json.dumps({"items": [
        {"path": "mutable.md", "privacy": "local-private"},
    ]}), encoding="utf-8")
    assert query() == single
    sidecar.write_text(json.dumps({"items": [
        {"path": "mutable.md", "privacy": "public", "lifecycle": "active"},
    ]}), encoding="utf-8")
    assert query() == before

    sidecar.write_text(json.dumps({"items": [
        {"path": "mutable.md", "stale_after": "2030-01-03T00:00:00Z"},
    ]}), encoding="utf-8")
    clock_now = datetime(2030, 1, 2, tzinfo=UTC)

    class RequestDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock_now.astimezone(tz) if tz is not None else clock_now.replace(tzinfo=None)

    monkeypatch.setattr(fleet_compat, "datetime", RequestDatetime)
    assert query(fresh_only=True) == before
    before_expiry = fleet_compat._cached_cjk_live_metadata.cache_info()
    clock_now = datetime(2030, 1, 4, tzinfo=UTC)
    assert query(fresh_only=True) == single
    assert fleet_compat._cached_cjk_live_metadata.cache_info().misses == before_expiry.misses


class _SyntheticEmbeddings:
    model = "synthetic-cjk-vectors"
    model_version = "1"
    dimension = 2
    fingerprint = "synthetic-cjk-vectors-v1"

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        del role
        return [[1.0, 0.1] for _ in texts]


@pytest.mark.parametrize("query", ["迁移", "迁移 Calibrator"])
@pytest.mark.parametrize(
    "case", ["default_hybrid", "embedded_hybrid", "multihop", "embedded_two_stage"]
)
def test_fleet_short_cjk_ranking_admits_before_lexical_or_semantic_fusion(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    query: str,
    case: str,
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Zeta plan", "Calibrator 迁移方法。", memory_id="visible-a", privacy="public")
    repo.add(
        "Zeta note", "Calibrator 迁移迁移，继续迁移。", memory_id="visible-b", privacy="public"
    )
    embedder = _SyntheticEmbeddings() if case.startswith("embedded") else None

    def rebuild() -> None:
        MemoryIndex(repo.index_path).rebuild(repo)
        if case != "multihop":
            MemoryHybridRetriever(repo, embedder=embedder).rebuild()

    rebuild()
    gateway = Gateway(
        repo.root, fleet_compat=True, clearance="public", app="codex", embedder=embedder
    )
    args: dict[str, Any] = {"query": query, "limit": 10}
    if case == "multihop":
        args["mode"] = "multihop"
    elif case == "embedded_two_stage":
        args["mode"] = "two_stage"

    def search() -> list[tuple[str, float, float | None]]:
        gateway.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "memory_search", "arguments": args,
        }})
        envelope = json.loads(capsys.readouterr().out.splitlines()[-1])["result"]
        assert not envelope.get("isError", False), envelope
        payload = json.loads(envelope["content"][0]["text"])
        if case == "embedded_hybrid":
            assert payload["mode"] == "hybrid", payload
        return [(row["id"], row["score"], row.get("raw_score")) for row in payload["results"]]

    before = search()
    assert {row[0] for row in before} == {"visible-a", "visible-b"}
    identifier = "a-excluded"
    repo.add(
        "Calibrator", "迁移 Calibrator " * 25, memory_id=identifier, privacy="public",
        tags=["lifecycle:retired"],
    )
    memories = repo.root / "memories"
    template = (memories / f"{identifier}.md").read_text(encoding="utf-8")
    for index in range(51):
        other_id = f"excluded-{index:03d}"
        (memories / f"{other_id}.md").write_text(
            template.replace(identifier, other_id), encoding="utf-8",
        )
    rebuild()

    assert search() == before



if __name__ == "__main__":
    print(json.dumps(_measure_warm_search(Path(sys.argv[1]))))

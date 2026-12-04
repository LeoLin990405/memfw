"""Synthetic retrieval diagnostics, including their write and privacy boundaries."""

import json
import sqlite3
from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.runtime import Runtime
from memfw.runtime.status_overview_probe import collect_retrieval

CANARY = "status-private-canary"
QUERY = "memfw-status-probe-synthetic"


@pytest.fixture
def vault(tmp_path, monkeypatch):
    for key in (
        "MEMFW_CATALOG_DB", "MEMFW_CATALOG_ADMIT_FTS", "MEMFW_CATALOG_ADMIT_RECALL",
        "MEMFW_EMBEDDING_URL", "MEMFW_MCP_CLEARANCE", "MEMFW_TENANT",
        "MEMFW_ALLOWED_SOURCES", "MEMFW_ENTITY_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    repository = Repository(tmp_path / "vault")
    repository.init()
    return repository


def _snapshot(root):
    return {
        path.relative_to(root): (path.stat().st_mtime_ns, path.read_bytes())
        for path in root.rglob("*") if path.is_file()
    }


def test_uses_public_recall_once_and_publishes_only_safe_health(vault, monkeypatch, capsys):
    calls = []

    def recall(self, query, *, limit, **kwargs):
        calls.append((query, limit))
        assert self.record_access() is False
        assert self.usage_enabled() is False
        return {
            "results": [{"id": CANARY, "title": CANARY}],
            "retrieval_health": {
                "mode": "fallback",
                "reasons": [f"source_error:notes-{CANARY}", "route_fallback", CANARY],
                "note": CANARY,
            },
            "recall_metrics": {
                "providers": [
                    {"name": f"notes-{CANARY}", "status": "error", "latency_ms": 7},
                    {"name": CANARY, "status": "ok", "latency_ms": 2, "kept": 1},
                ],
            },
        }

    monkeypatch.setattr(Runtime, "recall_query", recall)
    report = collect_retrieval(vault.root)
    assert calls == [(QUERY, 1)]
    assert report == {
        "state": "degraded",
        "mode": "fallback",
        "reasons": ["source_degraded:notes"],
        "health_reasons": ["route_fallback", "source_error"],
        "elapsed_ms": report["elapsed_ms"],
        "by_provider": report["by_source"],
        "by_source": {
            "notes": {
                "mode": "empty", "reasons": ["all_sources_failed", "source_error"], "elapsed_ms": 7,
            },
            "other": {"mode": "full", "reasons": [], "elapsed_ms": 2},
        },
    }
    assert isinstance(report["elapsed_ms"], (int, float))
    assert report["elapsed_ms"] >= 0
    assert CANARY not in json.dumps(report)
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    ("mode", "reasons", "state"),
    [
        ("empty", ["no_match"], "ok"),
        ("empty", ["empty_degraded", f"source_timeout:{CANARY}"], "degraded"),
        ("empty", ["all_sources_failed"], "degraded"),
    ],
)
def test_distinguishes_empty_health(vault, monkeypatch, mode, reasons, state):
    monkeypatch.setattr(
        Runtime, "recall_query",
        lambda *a, **kw: {"retrieval_health": {"mode": mode, "reasons": reasons}},
    )
    assert collect_retrieval(vault.root)["state"] == state


def test_exception_and_unusable_health_have_fixed_reason(vault, monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise RuntimeError(CANARY)

    for recall in (fail, lambda *a, **kw: {"retrieval_health": {"mode": CANARY}}):
        monkeypatch.setattr(Runtime, "recall_query", recall)
        report = collect_retrieval(vault.root)
        assert report["state"] == "degraded"
        assert report["reasons"] == ["probe_failed"]
        assert CANARY not in json.dumps(report)
    assert capsys.readouterr() == ("", "")


def test_missing_projection_is_unavailable_and_does_not_trigger_writes(vault, monkeypatch):
    def unexpected(*a, **kw):
        pytest.fail("probe attempted a recall write")

    monkeypatch.setattr(Runtime, "ensure_index", unexpected)
    monkeypatch.setattr(Runtime, "record_recall_shadow", unexpected)
    monkeypatch.setattr(Runtime, "usage_sink", unexpected)
    before = _snapshot(vault.root)
    report = collect_retrieval(vault.root)
    assert report["state"] == "degraded"
    assert report["reasons"] == ["source_degraded:fts"]
    assert "source_unavailable" in report["health_reasons"]
    assert _snapshot(vault.root) == before


def test_fts_wal_cannot_create_sidecars_or_report_unsafe_snapshot(vault):
    MemoryIndex(vault.index_path).rebuild(vault)
    with sqlite3.connect(vault.index_path) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    connection.close()
    before = _snapshot(vault.root)
    assert not Path(f"{vault.index_path}-shm").exists()
    assert "memory" in collect_retrieval(vault.root)["by_source"]
    assert _snapshot(vault.root) == before


def test_configured_safe_notes_source_is_called_and_failure_is_sanitized(
    vault, monkeypatch, capsys,
):
    from memfw_adapter_qmd.mcp import McpHttpClient

    calls = []

    def fail(self, name, arguments, **kwargs):
        calls.append((name, arguments))
        raise RuntimeError(CANARY)

    monkeypatch.setattr(McpHttpClient, "call_tool", fail)
    vault.config_path.write_text(vault.config_path.read_text() + (
        "runtime:\n"
        "  recall:\n"
        "    adapter_mode: on\n"
        "    adapters:\n"
        "      - factory: memfw_adapter_qmd:notes_factory\n"
        "        options:\n"
        "          endpoint: http://127.0.0.1:9/mcp\n"
        f"          notes_root: {vault.root}\n"
    ).replace("adapter_mode: on", 'adapter_mode: "on"'))
    MemoryIndex(vault.index_path).rebuild(vault)

    before = _snapshot(vault.root)
    report = collect_retrieval(vault.root)
    assert len(calls) == 1
    assert calls[0][0] == "query"
    assert QUERY in json.dumps(calls[0][1])
    assert report["state"] == "degraded"
    assert report["reasons"] == ["source_degraded:qmd-notes"]
    assert report["by_source"]["notes"]["reasons"] == ["all_sources_failed", "source_error"]
    assert CANARY not in json.dumps(report)
    assert capsys.readouterr() == ("", "")
    assert _snapshot(vault.root) == before


def test_identifies_each_configured_source_without_exposing_secret_labels(vault, monkeypatch):
    import yaml
    from memfw_adapter_qdrant.http import QdrantClient, QdrantError

    from memfw.notes.index import HashEmbeddingProvider
    from memfw.runtime.settings import resolve_settings

    key_style = "-".join(("sk", "syntheticadaptersource0123456789"))
    names = ("audit-lexical", "audit-semantic", key_style)
    config = vault.read_config()
    config["runtime"] = {"recall": {
        "adapter_mode": "on",
        "adapters": [
            {
                "factory": "memfw_adapter_qdrant:factory",
                "options": {"name": name, "url": "http://127.0.0.1:9"},
            }
            for name in names
        ],
    }}
    vault.config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    MemoryIndex(vault.index_path).rebuild(vault)
    requests = []

    def fail(_client, method, path, **_kwargs):
        requests.append((method, path))
        raise QdrantError("unavailable")

    monkeypatch.setattr(QdrantClient, "call", fail)
    monkeypatch.setattr(
        "memfw.runtime.status_overview_probe.resolve_settings",
        lambda **kwargs: resolve_settings(embedder=HashEmbeddingProvider(), **kwargs),
    )
    report = collect_retrieval(vault.root)
    assert requests == [("GET", "/")] * len(names)
    assert report["state"] == "degraded"
    for name in ("audit-lexical", "audit-semantic", "other"):
        assert f"source_degraded:{name}" in report["reasons"]
        assert report["by_provider"][name]["mode"] == "empty"
    assert key_style not in json.dumps(report)


def test_unverified_adapters_are_reported_without_importing(vault, monkeypatch):
    from memfw.runtime import recall_adapters

    def unexpected(*args, **kwargs):
        pytest.fail("probe imported an unverified adapter")

    monkeypatch.setattr(recall_adapters, "import_factory", unexpected)
    vault.config_path.write_text(vault.config_path.read_text() + (
        "runtime:\n"
        "  recall:\n"
        "    adapters:\n"
        "      - factory: memfw_adapter_bm25s:factory\n"
        f"      - factory: {CANARY.replace('-', '_')}:factory\n"
    ))
    MemoryIndex(vault.index_path).rebuild(vault)

    before = _snapshot(vault.root)
    report = collect_retrieval(vault.root)
    assert report["by_source"]["other"]["reasons"] == ["all_sources_failed", "source_unavailable"]
    assert report["state"] == "degraded"
    assert _snapshot(vault.root) == before


def test_existing_semantic_projection_runs_without_index_or_repository_writes(vault, monkeypatch):
    from memfw.memory_hybrid import MemoryHybridRetriever
    from memfw.notes.index import HashEmbeddingProvider
    from memfw.runtime.settings import resolve_settings

    pytest.importorskip("sqlite_vec")
    calls = []
    fail = False

    class Embedder(HashEmbeddingProvider):
        def embed(self, texts, *, role="document"):
            calls.extend((text, role) for text in texts)
            if fail:
                raise RuntimeError(CANARY)
            return super().embed(texts, role=role)

    embedder = Embedder()
    vault.add(QUERY, f"{QUERY} {CANARY}", memory_id="synthetic-memory")
    MemoryIndex(vault.index_path).rebuild(vault)
    MemoryHybridRetriever(vault, embedder=embedder).rebuild()
    calls.clear()
    monkeypatch.setattr(
        "memfw.runtime.status_overview_probe.resolve_settings",
        lambda **kwargs: resolve_settings(embedder=embedder, **kwargs),
    )

    def unexpected(*args, **kwargs):
        pytest.fail("probe attempted a repository or projection write")

    monkeypatch.setattr(Runtime, "ensure_index", unexpected)
    monkeypatch.setattr(Runtime, "record_recall_shadow", unexpected)
    monkeypatch.setattr(Repository, "init", unexpected)
    monkeypatch.setattr(Repository, "capture_event", unexpected)
    monkeypatch.setattr(MemoryHybridRetriever, "rebuild", unexpected)
    before = _snapshot(vault.root)
    report = collect_retrieval(vault.root)
    assert report["state"] == "ok"
    assert report["by_source"]["memory"]["mode"] == "full"
    assert calls == [(QUERY, "query")]
    assert CANARY not in json.dumps(report)

    fail = True
    calls.clear()
    report = collect_retrieval(vault.root)
    assert report["state"] == "degraded"
    assert "source_unavailable" in report["by_source"]["memory"]["reasons"]
    assert calls == [(QUERY, "query")]
    assert CANARY not in json.dumps(report)
    assert _snapshot(vault.root) == before


def test_uncheckpointed_fts_reports_unavailable_and_never_touches_wal(vault):
    MemoryIndex(vault.index_path).rebuild(vault)
    connection = sqlite3.connect(vault.index_path)
    try:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        connection.execute("CREATE TABLE pending_wal_sample(value INTEGER)")
        connection.commit()
        assert Path(f"{vault.index_path}-wal").stat().st_size > 0
        before = _snapshot(vault.root)
        report = collect_retrieval(vault.root)
        assert report["state"] == "degraded"
        assert report["by_source"]["memory"]["reasons"] == [
            "all_sources_failed", "source_unavailable",
        ]
        assert _snapshot(vault.root) == before
    finally:
        connection.close()


def test_healthy_lexical_source_reports_an_empty_synthetic_lookup(vault):
    MemoryIndex(vault.index_path).rebuild(vault)
    report = collect_retrieval(vault.root)
    assert report["mode"] == "empty"
    # The overall public signal includes a missing embedder. The FTS source
    # itself answered the query successfully with no matches.
    assert "semantic_unavailable" in report["health_reasons"]
    assert report["by_source"]["memory"]["mode"] == "empty"
    assert report["by_source"]["memory"]["reasons"] == ["no_match"]


@pytest.mark.parametrize("metadata_case", ["malformed", "redirected", "unreadable"])
def test_probe_never_uses_unverifiable_adapter_metadata(tmp_path, monkeypatch, metadata_case):
    from importlib.metadata import EntryPoint
    from types import SimpleNamespace

    from memfw.runtime import recall_adapters

    value = "not a valid entry point" if metadata_case == "malformed" else (
        "synthetic_unverified:adapter_spec"
    )
    point = EntryPoint("qdrant", value, "memfw.adapters")
    point._for(SimpleNamespace(name="memfw-adapter-qdrant"))

    def discover(**_kwargs):
        if metadata_case == "unreadable":
            raise OSError(CANARY)
        return (point,)

    def unexpected(*args, **kwargs):
        pytest.fail("probe imported a module not belonging to the recorded distribution")

    monkeypatch.setattr(recall_adapters, "entry_points", discover)
    monkeypatch.setattr(recall_adapters, "import_factory", unexpected)
    (adapter,) = recall_adapters.load_diagnostic_adapters(
        (recall_adapters.AdapterEntry("synthetic_unverified:factory"),),
        root=tmp_path, embedder=None, taken=(),
    )
    assert not adapter.provider.available().available

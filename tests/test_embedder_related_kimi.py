"""Synthetic rev37 checks for embedder-fingerprinted semantic related edges."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from memfw_catalog_contract import embedder_fingerprint
from typer.testing import CliRunner

import scripts.memfw_readonly_service as readonly_service
from memfw.cli import app
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.notes import NotesIndex
from memfw.notes.index import canonical_embedder_fingerprint as notes_canonical_fingerprint
from memfw.related import RelatedIndex, _canonical_embedder_fingerprint
from memfw.runtime import build_runtime
from memfw.runtime.settings import embedder_from_env

RELATED_SWITCH = "MEMFW_CATALOG_EMBEDDER_RELATED"
VERSION_ENV = "MEMFW_EMBEDDING_VERSION"
QUERY_ENV = "MEMFW_EMBEDDING_QUERY_INSTRUCTION"
DOCUMENT_ENV = "MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION"
EMBEDDING_URL = "http://127.0.0.1:1/v1/embeddings"


class SyntheticEmbedder:
    """A local deterministic provider with the complete fingerprint inputs."""

    model = "synthetic-related"
    dimension = 2
    query_instruction = "query: "
    document_instruction = "document: "

    def __init__(self, version: str = "v1") -> None:
        self.version = version
        self.query_calls = 0

    @property
    def canonical_fingerprint(self) -> str:
        return embedder_fingerprint(
            self.model,
            self.version,
            self.dimension,
            self.query_instruction,
            self.document_instruction,
        )

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        if role == "query":
            self.query_calls += 1
            raise AssertionError("related reads must not embed a query")
        return [[1.0, 0.0] for _text in texts]


def _projection(repository: Repository, embedder: SyntheticEmbedder) -> RelatedIndex:
    index = RelatedIndex(repository.root / ".memfw-related.sqlite")
    index.rebuild_memory(repository)
    assert index.build_semantic(embedder, limit=5) > 0
    return index


def _repository(tmp_path: Path) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Alpha", "shared synthetic body", memory_id="a", related=["b"])
    repository.add("Beta", "shared synthetic body", memory_id="b")
    MemoryIndex(repository.index_path).rebuild(repository)
    return repository


def _semantic_models(path: Path) -> list[str]:
    with sqlite3.connect(path) as connection:
        rows = connection.execute(
            "SELECT evidence FROM related_edges WHERE method='semantic' ORDER BY src_id, dst_id"
        ).fetchall()
    assert rows
    return [str(json.loads(row[0]).get("model") or "") for row in rows]


def _edge_rows(path: Path) -> list[tuple[object, ...]]:
    with sqlite3.connect(path) as connection:
        return connection.execute(
            "SELECT src_source, src_id, dst_source, dst_id, method, score, evidence "
            "FROM related_edges ORDER BY src_source, src_id, dst_source, dst_id, method"
        ).fetchall()


def test_build_semantic_writes_full64_and_same_fingerprint_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(RELATED_SWITCH, "1")
    repository = _repository(tmp_path)
    embedder = SyntheticEmbedder()
    index = _projection(repository, embedder)

    assert set(_semantic_models(index.path)) == {embedder.canonical_fingerprint}
    models = _semantic_models(index.path)
    assert all(len(value) == 64 and value == value.lower() for value in models)
    runtime = build_runtime(repository.root, embedder=embedder)
    payload = runtime.related(repository, "a", 10)
    assert any(row["id"] == "b" and "semantic" in row["methods"] for row in payload["related"])

    monkeypatch.setattr(
        "memfw.notes.index.embedder_from_env", lambda _environ, **_kwargs: embedder
    )
    http_payload = readonly_service.related_vault(
        repository.root,
        "a",
        related_db=index.path,
        tenant="",
    )
    assert http_payload["mode"] == "edges"
    assert any(
        row["id"] == "b" and "semantic" in row["reasons"] for row in http_payload["results"]
    )


def test_version_only_mismatch_fails_closed_without_rebuild_or_warming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(RELATED_SWITCH, "1")
    repository = _repository(tmp_path)
    built_with = SyntheticEmbedder("v1")
    index = _projection(repository, built_with)
    before = _edge_rows(index.path)
    query_embedder = SyntheticEmbedder("v2")

    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("mismatch must not rebuild, supplement, warm, or log access")

    monkeypatch.setattr(RelatedIndex, "build_semantic", forbidden)
    monkeypatch.setattr(RelatedIndex, "rebuild_memory", forbidden)
    monkeypatch.setattr(repository, "autowarm", forbidden)
    monkeypatch.setattr(repository, "capture_event", forbidden)
    runtime = build_runtime(repository.root, embedder=query_embedder)
    with pytest.raises(ValueError, match="^embedder_mismatch$"):
        runtime.related(repository, "a", 10)

    assert query_embedder.query_calls == 0
    assert _edge_rows(index.path) == before


@pytest.mark.parametrize("stored_model", [None, "legacy-16-hex", "A" * 64])
def test_missing_legacy_and_malformed_projection_fingerprints_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored_model: str | None
) -> None:
    monkeypatch.setenv(RELATED_SWITCH, "1")
    repository = _repository(tmp_path)
    embedder = SyntheticEmbedder("v1")
    index = _projection(repository, embedder)
    with sqlite3.connect(index.path) as connection:
        semantic_rows = connection.execute(
            "SELECT rowid, evidence FROM related_edges WHERE method='semantic'"
        ).fetchall()
        for rowid, raw_evidence in semantic_rows:
            evidence = json.loads(raw_evidence)
            evidence["model"] = stored_model
            connection.execute(
                "UPDATE related_edges SET evidence=? WHERE rowid=?",
                (json.dumps(evidence), rowid),
            )
    before = _edge_rows(index.path)

    runtime = build_runtime(repository.root, embedder=embedder)
    with pytest.raises(ValueError, match="^embedder_mismatch$"):
        runtime.related(repository, "a", 10)
    assert _edge_rows(index.path) == before


def test_non_semantic_edges_are_unchanged_when_enabled_without_embedder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(RELATED_SWITCH, "1")
    monkeypatch.delenv("MEMFW_EMBEDDING_URL", raising=False)
    repository = _repository(tmp_path)
    index = RelatedIndex(repository.root / ".memfw-related.sqlite")
    index.rebuild_memory(repository)

    direct = index.related("memory", "a")
    runtime = build_runtime(repository.root, embedder=None)
    payload = runtime.related(repository, "a", 10)
    assert any(row["id"] == "b" for row in direct)
    assert any(row["id"] == "b" for row in payload["related"])

    def no_embedder_configuration(_environ: object) -> None:
        raise AssertionError("pure non-semantic related must not resolve an embedder")

    monkeypatch.setattr(
        "memfw.notes.index.embedder_from_env", no_embedder_configuration
    )
    http_payload = readonly_service.related_vault(
        repository.root, "a", related_db=index.path, tenant=""
    )
    assert http_payload["mode"] == "edges"
    assert any(row["id"] == "b" for row in http_payload["results"])


def test_http_mismatch_does_not_bypass_check_or_preserve_edges_only_by_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(RELATED_SWITCH, "1")
    repository = _repository(tmp_path)
    index = _projection(repository, SyntheticEmbedder("v1"))
    before = _edge_rows(index.path)
    monkeypatch.setattr(
        "memfw.notes.index.embedder_from_env",
        lambda _environ, **_kwargs: SyntheticEmbedder("v2"),
    )

    def no_fts(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("embedder mismatch must not fall back to FTS")

    monkeypatch.setattr(readonly_service, "_related_from_search", no_fts)
    with pytest.raises(readonly_service.ServiceError) as caught:
        readonly_service.related_vault(
            repository.root,
            "a",
            related_db=index.path,
            tenant="",
        )
    assert caught.value.code == "embedder_mismatch"
    assert caught.value.message == "embedder_mismatch"
    assert _edge_rows(index.path) == before


def test_default_off_still_reads_legacy_semantic_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(RELATED_SWITCH, raising=False)
    repository = _repository(tmp_path)
    embedder = SyntheticEmbedder("v1")
    index = _projection(repository, embedder)
    assert set(_semantic_models(index.path)) == {embedder.model}

    runtime = build_runtime(repository.root, embedder=SyntheticEmbedder("v2"))
    payload = runtime.related(repository, "a", 10)
    assert any(row["id"] == "b" and "semantic" in row["methods"] for row in payload["related"])


class _EmbeddingResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def __enter__(self) -> _EmbeddingResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


def _capture_embedding_requests(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def open_http(request: Any, *, timeout: float) -> _EmbeddingResponse:
        del timeout
        payload = json.loads(request.data.decode("utf-8"))
        calls.append(payload)
        return _EmbeddingResponse(
            {
                "data": [
                    {"index": index, "embedding": [1.0, 0.0]}
                    for index, _text in enumerate(payload["input"])
                ]
            }
        )

    monkeypatch.setattr("memfw.notes.index.notes_http.open_http", open_http)
    return calls


def _set_production_embedding_env(
    monkeypatch: pytest.MonkeyPatch, *, related_enabled: bool = True
) -> None:
    monkeypatch.setenv("MEMFW_EMBEDDING_URL", EMBEDDING_URL)
    monkeypatch.setenv("MEMFW_EMBEDDING_MODEL", "model-x")
    monkeypatch.setenv("MEMFW_EMBEDDING_DIMENSION", "2")
    monkeypatch.setenv(VERSION_ENV, "v7")
    monkeypatch.setenv(QUERY_ENV, "Q:")
    monkeypatch.setenv(DOCUMENT_ENV, "D:")
    if related_enabled:
        monkeypatch.setenv(RELATED_SWITCH, "1")
    else:
        monkeypatch.delenv(RELATED_SWITCH, raising=False)


def _assert_cli_semantic_configuration(
    index: RelatedIndex,
    calls: list[dict[str, Any]],
    *,
    related_enabled: bool,
) -> None:
    inputs = [text for call in calls for text in call["input"]]
    assert inputs
    if related_enabled:
        assert all(text.startswith("D:") for text in inputs)
        expected = embedder_fingerprint("model-x", "v7", 2, "Q:", "D:")
    else:
        assert all(not text.startswith("D:") for text in inputs)
        expected = hashlib.sha256(b"model-x|2||").hexdigest()[:16]
    assert set(_semantic_models(index.path)) == {expected}


def test_related_production_view_configures_runtime_http_and_actual_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_production_embedding_env(monkeypatch)
    calls = _capture_embedding_requests(monkeypatch)
    related_provider = embedder_from_env(dict(os.environ), switch=RELATED_SWITCH)
    hybrid_provider = embedder_from_env(dict(os.environ))
    assert related_provider.version == "v7"
    assert related_provider.query_instruction == "Q:"
    assert related_provider.document_instruction == "D:"
    assert hybrid_provider.version == ""
    assert hybrid_provider.query_instruction == ""
    assert hybrid_provider.document_instruction == ""

    related_provider.embed(["body"], role="document")
    related_provider.embed(["query"], role="query")
    hybrid_provider.embed(["body"], role="document")
    hybrid_provider.embed(["query"], role="query")
    assert [call["input"] for call in calls] == [["D:body"], ["Q:query"], ["body"], ["query"]]

    repository = _repository(tmp_path)
    index = _projection(repository, related_provider)
    runtime = build_runtime(repository.root)
    assert any(
        row["id"] == "b" and "semantic" in row["methods"]
        for row in runtime.related(repository, "a", 10)["related"]
    )
    http_payload = readonly_service.related_vault(
        repository.root, "a", related_db=index.path, tenant=""
    )
    assert any(
        row["id"] == "b" and "semantic" in row["reasons"]
        for row in http_payload["results"]
    )


@pytest.mark.parametrize("related_enabled", [False, True])
def test_memory_related_build_uses_only_the_related_configuration_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, related_enabled: bool
) -> None:
    _set_production_embedding_env(monkeypatch, related_enabled=related_enabled)
    calls = _capture_embedding_requests(monkeypatch)
    repository = _repository(tmp_path)
    related_db = tmp_path / "memory-related.sqlite"
    result = CliRunner().invoke(
        app,
        [
            "memory-related-build",
            "--root",
            str(repository.root),
            "--related-db",
            str(related_db),
            "--embedding-url",
            EMBEDDING_URL,
            "--embedding-model",
            "model-x",
            "--dimension",
            "2",
        ],
    )
    assert result.exit_code == 0, result.output
    _assert_cli_semantic_configuration(
        RelatedIndex(related_db), calls, related_enabled=related_enabled
    )


@pytest.mark.parametrize("related_enabled", [False, True])
def test_notes_related_build_uses_only_the_related_configuration_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, related_enabled: bool
) -> None:
    _set_production_embedding_env(monkeypatch, related_enabled=related_enabled)
    calls = _capture_embedding_requests(monkeypatch)
    notes_root = tmp_path / "notes"
    notes_root.mkdir()
    (notes_root / "a.md").write_text("# Alpha\nshared synthetic body\n", encoding="utf-8")
    (notes_root / "b.md").write_text("# Beta\nshared synthetic body\n", encoding="utf-8")
    notes_db = tmp_path / "notes.sqlite"
    NotesIndex(notes_db).index(notes_root)
    related_db = tmp_path / "notes-related.sqlite"
    result = CliRunner().invoke(
        app,
        [
            "notes",
            "related-build",
            "--notes-db",
            str(notes_db),
            "--related-db",
            str(related_db),
            "--embedding-url",
            EMBEDDING_URL,
            "--embedding-model",
            "model-x",
            "--dimension",
            "2",
        ],
    )
    assert result.exit_code == 0, result.output
    _assert_cli_semantic_configuration(
        RelatedIndex(related_db), calls, related_enabled=related_enabled
    )


def test_model_less_embedder_canonical_matches_notes_projection() -> None:
    class ModelLessEmbedder:
        dimension = 2
        version = "v1"
        query_instruction = "Q:"
        document_instruction = "D:"

    embedder = ModelLessEmbedder()
    expected = embedder_fingerprint("ModelLessEmbedder", "v1", 2, "Q:", "D:")
    assert _canonical_embedder_fingerprint(embedder) == expected
    assert notes_canonical_fingerprint(embedder) == expected

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from memfw_catalog_contract import embedder_fingerprint
from typer.testing import CliRunner

from memfw.cli import _notes_embedder, app
from memfw.core.models import Tier
from memfw.core.repository import Repository
from memfw.memory_hybrid import MemoryHybridRetriever
from memfw.notes import HttpEmbeddingProvider, NotesIndex, NotesRetriever, RetrievalConfig
from memfw.notes.mcp import NotesGateway, handle_request
from memfw.runtime.settings import embedder_from_env

NOTES_SWITCH = "MEMFW_CATALOG_EMBEDDER_NOTES"
HYBRID_SWITCH = "MEMFW_CATALOG_EMBEDDER_HYBRID"
VERSION_ENV = "MEMFW_EMBEDDING_VERSION"
QUERY_ENV = "MEMFW_EMBEDDING_QUERY_INSTRUCTION"
DOCUMENT_ENV = "MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION"


class SyntheticEmbedder:
    dimension = 4

    def __init__(
        self,
        *,
        model: str = "synthetic-model",
        version: str = "v1",
        query_instruction: str = "query: ",
        document_instruction: str = "document: ",
    ) -> None:
        self.model = model
        self.version = version
        self.query_instruction = query_instruction
        self.document_instruction = document_instruction
        marker = f"{model}|{self.dimension}|{query_instruction}|{document_instruction}"
        self.fingerprint = hashlib.sha256(marker.encode("utf-8")).hexdigest()[:16]
        self.calls: list[tuple[str, str]] = []

    @property
    def canonical(self) -> str:
        return embedder_fingerprint(
            self.model,
            self.version,
            self.dimension,
            self.query_instruction,
            self.document_instruction,
        )

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        instruction = self.query_instruction if role == "query" else self.document_instruction
        prepared = [instruction + text if instruction else text for text in texts]
        self.calls.extend((role, text) for text in prepared)
        return [[1.0, 0.0, 0.0, 0.0] for _ in prepared]


@pytest.fixture(autouse=True)
def clean_embedder_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (NOTES_SWITCH, HYBRID_SWITCH, VERSION_ENV, QUERY_ENV, DOCUMENT_ENV):
        monkeypatch.delenv(name, raising=False)


def _notes_root(tmp_path: Path) -> Path:
    root = tmp_path / "notes"
    root.mkdir()
    (root / "alpha.md").write_text("# Alpha\n\nsynthetic alpha body\n", encoding="utf-8")
    return root


def _set_stored_fingerprint(db: Path, value: str | None) -> None:
    with sqlite3.connect(db) as connection:
        if value is None:
            connection.execute("DELETE FROM meta WHERE key='embedding_fingerprint'")
        else:
            connection.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES ('embedding_fingerprint',?)",
                (value,),
            )


def _seed_notes_index(
    tmp_path: Path,
    provider: SyntheticEmbedder,
    stored: str | None,
) -> tuple[Path, Path]:
    root = _notes_root(tmp_path)
    db = tmp_path / "notes.sqlite"
    NotesIndex(db, embedder=provider).index(root)
    _set_stored_fingerprint(db, stored)
    return root, db


def _hybrid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Repository, SyntheticEmbedder, MemoryHybridRetriever]:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add(
        "Synthetic alpha",
        "synthetic alpha body",
        memory_id="m-alpha",
        tier=Tier.COLD,
    )
    provider = SyntheticEmbedder()
    monkeypatch.setenv(HYBRID_SWITCH, "1")
    hybrid = MemoryHybridRetriever(repository, embedder=provider, entity_enabled=True)
    hybrid.rebuild()
    _set_stored_fingerprint(hybrid.notes_index.db_path, provider.canonical)
    manifest = hybrid.notes_index_manifest()
    object.__setattr__(manifest, "embedding_fingerprint", provider.canonical)
    from memfw.notes.versioning import write_manifest

    write_manifest(hybrid.manifest_path, manifest)
    monkeypatch.setenv(HYBRID_SWITCH, "1")
    return repository, provider, hybrid


def test_default_off_preserves_legacy_fingerprint_inputs_and_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(VERSION_ENV, "ignored-version")
    monkeypatch.setenv(QUERY_ENV, "ignored query")
    monkeypatch.setenv(DOCUMENT_ENV, "ignored document")
    provider = _notes_embedder("http://example.invalid/v1/embeddings", "model-x", 4, 16)
    assert isinstance(provider, HttpEmbeddingProvider)
    assert provider.query_instruction == ""
    assert provider.document_instruction == ""
    assert getattr(provider, "version", "") == ""
    expected = hashlib.sha256(b"model-x|4||").hexdigest()[:16]
    assert provider.fingerprint == expected

    runtime_provider = embedder_from_env(
        {
            "MEMFW_EMBEDDING_URL": "http://example.invalid/v1/embeddings",
            "MEMFW_EMBEDDING_MODEL": "model-x",
            "MEMFW_EMBEDDING_DIMENSION": "4",
            VERSION_ENV: "ignored-version",
            QUERY_ENV: "ignored query",
            DOCUMENT_ENV: "ignored document",
        }
    )
    assert runtime_provider.query_instruction == ""
    assert runtime_provider.document_instruction == ""
    assert getattr(runtime_provider, "version", "") == ""

    root = _notes_root(tmp_path)
    db = tmp_path / "notes.sqlite"
    synthetic = SyntheticEmbedder(query_instruction="", document_instruction="")
    index = NotesIndex(db, embedder=synthetic)
    index.index(root)
    assert index.status()["embedding_fingerprint"] == synthetic.fingerprint
    assert index.search("alpha", mode="hybrid")
    assert synthetic.calls == [
        ("document", "Alpha\nAlpha\nsynthetic alpha body"),
        ("query", "alpha"),
    ]


def test_opt_in_writes_contract_full64_and_applies_both_instructions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(NOTES_SWITCH, "1")
    provider = SyntheticEmbedder(version="v7", query_instruction="Q>", document_instruction="D>")
    root = _notes_root(tmp_path)
    db = tmp_path / "notes.sqlite"
    index = NotesIndex(db, embedder=provider)
    index.index(root)

    assert index.status()["embedding_fingerprint"] == provider.canonical
    assert len(provider.canonical) == 64
    assert provider.canonical == provider.canonical.lower()
    assert index.search("alpha", mode="vector")
    assert provider.calls[0] == ("document", "D>Alpha\nAlpha\nsynthetic alpha body")
    assert provider.calls[-1] == ("query", "Q>alpha")


def test_environment_configures_only_the_selected_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(VERSION_ENV, "v9")
    monkeypatch.setenv(QUERY_ENV, "Q:")
    monkeypatch.setenv(DOCUMENT_ENV, "D:")
    monkeypatch.setenv(NOTES_SWITCH, "1")
    notes = _notes_embedder("http://example.invalid/v1/embeddings", "model-x", 4, 16)
    assert notes.version == "v9"
    assert notes.query_instruction == "Q:"
    assert notes.document_instruction == "D:"

    runtime_env = {
        "MEMFW_EMBEDDING_URL": "http://example.invalid/v1/embeddings",
        "MEMFW_EMBEDDING_MODEL": "model-x",
        "MEMFW_EMBEDDING_DIMENSION": "4",
        VERSION_ENV: "v9",
        QUERY_ENV: "Q:",
        DOCUMENT_ENV: "D:",
        NOTES_SWITCH: "1",
    }
    runtime_notes_only = embedder_from_env(runtime_env)
    assert runtime_notes_only.query_instruction == ""
    assert runtime_notes_only.document_instruction == ""
    assert getattr(runtime_notes_only, "version", "") == ""

    runtime_env[HYBRID_SWITCH] = "1"
    runtime_hybrid = embedder_from_env(runtime_env)
    assert runtime_hybrid.version == "v9"
    assert runtime_hybrid.query_instruction == "Q:"
    assert runtime_hybrid.document_instruction == "D:"

    monkeypatch.delenv(NOTES_SWITCH)
    monkeypatch.setenv(HYBRID_SWITCH, "1")
    assert NotesIndex(Path("unused.sqlite")).catalog_embedder_enabled is False


@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("version", "v2"),
        ("query_instruction", "changed query: "),
        ("document_instruction", "changed document: "),
    ],
)
def test_version_or_either_instruction_change_fails_before_embedding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    changed: str,
) -> None:
    original = SyntheticEmbedder()
    _root, db = _seed_notes_index(tmp_path, original, original.canonical)
    replacement = SyntheticEmbedder(**{field: changed})
    monkeypatch.setenv(NOTES_SWITCH, "1")
    index = NotesIndex(db, embedder=replacement)

    with pytest.raises(RuntimeError, match="^embedder_mismatch$"):
        index.search("alpha", mode="vector")
    assert replacement.calls == []


@pytest.mark.parametrize("stored", [None, "a" * 16, "not-a-fingerprint", "0" * 64])
def test_missing_legacy_malformed_or_different_fingerprint_closes_vector_and_hybrid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored: str | None,
) -> None:
    provider = SyntheticEmbedder()
    _root, db = _seed_notes_index(tmp_path, provider, stored)
    monkeypatch.setenv(NOTES_SWITCH, "1")
    index = NotesIndex(db, embedder=provider)
    before = db.read_bytes()

    class ForbiddenReranker:
        def rerank(self, *_args, **_kwargs):
            raise AssertionError("rerank must not run")

    retriever = NotesRetriever(
        index,
        config=RetrievalConfig(mode="hybrid", rerank_candidates=1),
        reranker=ForbiddenReranker(),
    )
    for mode in ("vector", "hybrid"):
        with pytest.raises(RuntimeError, match="^embedder_mismatch$"):
            if mode == "vector":
                index.search("alpha", mode=mode)
            else:
                retriever.search("alpha")
    assert provider.calls == [("document", "document: Alpha\nAlpha\nsynthetic alpha body")]
    assert db.read_bytes() == before


def test_explicit_index_adopts_changed_fingerprint_and_restores_search(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = SyntheticEmbedder()
    root, db = _seed_notes_index(tmp_path, original, original.canonical)
    replacement = SyntheticEmbedder(
        version="v2",
        query_instruction="new query: ",
        document_instruction="new document: ",
    )
    monkeypatch.setenv(NOTES_SWITCH, "1")
    index = NotesIndex(db, embedder=replacement)
    with pytest.raises(RuntimeError, match="^embedder_mismatch$"):
        index.search("alpha", mode="hybrid")

    counts = index.index(root)
    assert counts["embedded"] == 1
    assert index.status()["embedding_fingerprint"] == replacement.canonical
    assert index.search("alpha", mode="hybrid")
    assert ("document", "new document: Alpha\nAlpha\nsynthetic alpha body") in replacement.calls
    assert replacement.calls[-1] == ("query", "new query: alpha")


def test_pure_fts_ignores_mismatch_and_never_embeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = SyntheticEmbedder()
    _root, db = _seed_notes_index(tmp_path, provider, "legacy-16-value")
    monkeypatch.setenv(NOTES_SWITCH, "1")
    index = NotesIndex(db, embedder=provider)
    calls = list(provider.calls)

    hits = index.search("alpha", mode="fts")
    assert [hit.path for hit in hits] == ["alpha.md"]
    assert provider.calls == calls


def test_hybrid_mismatch_has_zero_results_and_no_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, _original, hybrid = _hybrid(tmp_path, monkeypatch)
    replacement = SyntheticEmbedder(version="v2")
    hybrid.embedder = replacement
    hybrid.notes_index.embedder = replacement
    events_before = list(repository.events())
    db_before = hybrid.notes_index.db_path.read_bytes()
    manifest_before = hybrid.manifest_path.read_bytes()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("fallback, rebuild, entity or access side effect")

    monkeypatch.setattr(hybrid, "rebuild", forbidden)
    monkeypatch.setattr(hybrid, "_fts_search", forbidden)
    monkeypatch.setattr(hybrid.entity_index, "search", forbidden)
    monkeypatch.setattr(repository, "capture_event", forbidden)
    monkeypatch.setattr(repository, "autowarm", forbidden)

    result = hybrid.search("alpha", mode="hybrid")
    assert result["results"] == []
    assert result["errors"] == ["embedder_mismatch"]
    assert result["mode"] == "hybrid"
    assert result["degraded"] is True
    assert replacement.calls == []
    assert list(repository.events()) == events_before
    assert hybrid.notes_index.db_path.read_bytes() == db_before
    assert hybrid.manifest_path.read_bytes() == manifest_before

    monkeypatch.undo()
    monkeypatch.setenv(HYBRID_SWITCH, "1")
    hybrid.rebuild()
    assert hybrid.notes_index.status()["embedding_fingerprint"] == replacement.canonical
    recovered = hybrid.search("alpha", mode="hybrid")
    assert recovered["results"]
    assert recovered["errors"] == []


def test_hybrid_pure_fts_remains_available_with_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _repository, _original, hybrid = _hybrid(tmp_path, monkeypatch)
    replacement = SyntheticEmbedder(version="v2")
    hybrid.embedder = replacement
    hybrid.notes_index.embedder = replacement

    result = hybrid.search("alpha", mode="fts")
    assert [item["id"] for item in result["results"]] == ["m-alpha"]
    assert "embedder_mismatch" not in result["errors"]
    assert replacement.calls == []


def test_mismatch_reason_propagates_through_mcp_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = SyntheticEmbedder(model="embedding-model")
    root, db = _seed_notes_index(tmp_path, original, original.canonical)
    monkeypatch.setenv(NOTES_SWITCH, "1")
    gateway = NotesGateway(root, db, embedder=original)
    _set_stored_fingerprint(db, "0" * 64)
    response = handle_request(
        gateway,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "notes_search",
                "arguments": {"query": "alpha", "mode": "hybrid"},
            },
        },
    )
    assert response is not None
    assert response["result"]["isError"] is True
    assert json.loads(response["result"]["content"][0]["text"])["error"] == "embedder_mismatch"

    def no_network(*_args, **_kwargs):
        raise AssertionError("query embedding must not run")

    monkeypatch.setattr("memfw.notes.http.open_http", no_network)
    monkeypatch.setenv(VERSION_ENV, "v2")
    completed = CliRunner().invoke(
        app,
        [
            "notes",
            "search",
            "alpha",
            "--db",
            str(db),
            "--endpoint",
            "http://example.invalid/v1/embeddings",
            "--dimension",
            "4",
            "--mode",
            "hybrid",
        ],
    )
    assert completed.exit_code == 0, completed.output
    payload = json.loads(completed.output)
    assert payload["errors"] == ["embedder_mismatch"]
    assert payload["results"] == []


def _runtime_with_changed_embedder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Repository, SyntheticEmbedder, Any]:
    from memfw.index import MemoryIndex
    from memfw.runtime import build_runtime

    repository = Repository(tmp_path / "runtime-vault")
    repository.init()
    repository.add(
        "Synthetic alpha",
        "synthetic alpha body",
        memory_id="m-alpha",
        about=["concept:tool:hammer"],
    )
    concept = repository.root / "concepts" / "Concept" / "hammer.md"
    concept.parent.mkdir(parents=True)
    concept.write_text(
        "---\n"
        "oid: concept:tool:hammer\n"
        "class: Concept\n"
        "pref_label: Hammer\n"
        "alt_labels: [alpha]\n"
        "same_as: []\n"
        "status: active\n"
        "merged_into:\n"
        "---\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(HYBRID_SWITCH, "1")
    original = SyntheticEmbedder()
    MemoryHybridRetriever(repository, embedder=original).rebuild()
    MemoryIndex(repository.index_path).rebuild(repository)
    replacement = SyntheticEmbedder(version="v2")
    runtime = build_runtime(
        repository.root,
        embedder=replacement,
        entity_enabled=True,
        record_access=False,
    )
    return repository, replacement, runtime


def test_runtime_hybrid_mismatch_closes_before_alias_expansion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _repository, replacement, runtime = _runtime_with_changed_embedder(tmp_path, monkeypatch)

    payload = runtime.search("alpha", mode="hybrid")

    assert payload["results"] == []
    assert payload["errors"] == ["embedder_mismatch"]
    assert replacement.calls == []


def test_runtime_two_stage_mismatch_is_fatal_not_an_empty_provider_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _repository, replacement, runtime = _runtime_with_changed_embedder(tmp_path, monkeypatch)

    payload = runtime.search("synthetic alpha body", mode="two_stage")

    assert payload["results"] == []
    assert payload.get("notes", []) == []
    assert payload["errors"] == ["embedder_mismatch"]
    assert payload["recall"]["providers"] == []
    assert payload["recall"]["fail_closed"] is True
    assert replacement.calls == []


def test_model_free_embedder_canonical_fallbacks_match_notes_and_related_contracts() -> None:
    from memfw.notes.index import canonical_embedder_fingerprint
    from memfw.related import _canonical_embedder_fingerprint as related_fingerprint

    class ModelFreeEmbedder:
        dimension = 4
        version = "v1"
        query_instruction = "Q:"
        document_instruction = "D:"

    provider = ModelFreeEmbedder()
    expected = embedder_fingerprint("ModelFreeEmbedder", "v1", 4, "Q:", "D:")

    assert canonical_embedder_fingerprint(provider) == expected
    assert related_fingerprint(provider) == expected

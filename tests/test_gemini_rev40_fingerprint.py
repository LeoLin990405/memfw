"""TDD tests for rev=40 Task A2: fail-closed embedder fingerprints & no-strip."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import memfw_catalog_contract
import memfw_catalog_contract.fingerprints as contract_fingerprints
import pytest
from memfw_adapter_qdrant import embed as qembed
from memfw_adapter_qdrant import factory as qdrant_factory
from memfw_adapter_qdrant import sync as qsync
from memfw_adapter_qdrant.fake import FakeQdrant
from memfw_adapter_qdrant.http import QdrantError
from memfw_adapter_qdrant.provider import QdrantProvider, Settings

from memfw.core.repository import Repository
from memfw.memory_hybrid import MemoryHybridRetriever
from memfw.notes import HttpEmbeddingProvider, NotesIndex, NotesRetriever, RetrievalConfig
from memfw.notes.index import (
    CATALOG_EMBEDDER_HYBRID_ENV,
    CATALOG_EMBEDDER_NOTES_ENV,
    EmbedderMismatchError,
    canonical_embedder_fingerprint,
    catalog_embedding_options,
)
from memfw.notes.index import (
    embedder_from_env as notes_embedder_from_env,
)
from memfw.ports import ProviderUnavailable, RecallBudget
from memfw.related import (
    EmbedderMismatchError as RelatedEmbedderMismatchError,
)
from memfw.related import (
    RelatedIndex,
    related_query_embedder,
)

SWITCHES = (
    "MEMFW_CATALOG_EMBEDDER_QDRANT",
    "MEMFW_CATALOG_EMBEDDER_NOTES",
    "MEMFW_CATALOG_EMBEDDER_HYBRID",
    "MEMFW_CATALOG_EMBEDDER_RELATED",
)
FP64 = "a" * 64
EMBEDDING_URL = "http://example.invalid/v1/embeddings"


class SyntheticEmbedder:
    """Deterministic in-memory embedding test double."""

    dimension = 4

    def __init__(
        self,
        *,
        model: str = "synthetic-model",
        version: str = "v1",
        query_instruction: str = "query: ",
        document_instruction: str = "document: ",
        fingerprint: str | None = None,
    ) -> None:
        self.model = model
        self.version = version
        self.query_instruction = query_instruction
        self.document_instruction = document_instruction
        marker = f"{model}|{self.dimension}|{query_instruction}|{document_instruction}"
        self.fingerprint = (
            fingerprint
            if fingerprint is not None
            else hashlib.sha256(marker.encode("utf-8")).hexdigest()[:16]
        )
        self.calls: list[tuple[str, tuple[str, ...]]] = []

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        instruction = self.query_instruction if role == "query" else self.document_instruction
        prepared = tuple(instruction + text if instruction else text for text in texts)
        self.calls.append((role, prepared))
        return [[1.0, 0.0, 0.0, 0.0] for _ in prepared]


class RawTextEmbedder(SyntheticEmbedder):
    """Test double that records exact strings handed to embed() without re-prefixing."""

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        prepared = tuple(texts)
        self.calls.append((role, prepared))
        return [[1.0, 0.0, 0.0, 0.0] for _ in prepared]


class _LocalQdrantClient:
    """In-process client routing straight into FakeQdrant without opening client sockets."""

    def __init__(self, fake: FakeQdrant) -> None:
        self.fake = fake

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        allow_missing: bool = False,
        envelope: bool = True,
        **_kwargs: Any,
    ) -> Any:
        status, payload = self.fake.route(method, path.split("?", 1)[0], body)
        if status == 404 and allow_missing:
            return None
        if status != 200:
            raise QdrantError(f"http_{status}", status=status)
        if not envelope:
            return payload
        if payload.get("status") != "ok":
            raise QdrantError("bad_response", status=status)
        return payload["result"]


class _HttpJsonResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def __enter__(self) -> _HttpJsonResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


@pytest.fixture(autouse=True)
def _clean_embedder_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        *SWITCHES,
        "MEMFW_EMBEDDING_VERSION",
        "MEMFW_EMBEDDING_QUERY_INSTRUCTION",
        "MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION",
        "MEMFW_EMBEDDING_URL",
        "MEMFW_EMBEDDING_MODEL",
        "MEMFW_EMBEDDING_DIMENSION",
        "MEMFW_EMBEDDING_ALLOW_REMOTE",
        "MEMFW_CATALOG_DB",
        "MEMFW_CATALOG_ADMIT_QDRANT",
        "MEMFW_CATALOG_ADMIT_HYBRID",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def fake_qdrant() -> Iterator[FakeQdrant]:
    server = FakeQdrant()
    try:
        yield server
    finally:
        server._server.server_close()


def _write_qdrant_vault(root: Path, *, memory_id: str = "m-leg") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "vault.yaml").write_text(
        "vault_id: 00000000-0000-0000-0000-000000000001\n",
        encoding="utf-8",
    )
    memories = root / "memories"
    memories.mkdir(exist_ok=True)
    (memories / f"{memory_id}.md").write_text(
        "---\n"
        f"id: {memory_id}\n"
        "title: Synthetic Memory\n"
        "privacy: public\n"
        "tenant: tenant-a\n"
        "---\n"
        "legacy synthetic memory body\n",
        encoding="utf-8",
    )
    return root


def _write_notes_tree(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "alpha.md").write_text(
        "# Alpha\n\nsynthetic alpha body\n",
        encoding="utf-8",
    )
    return root


def _mutate_meta_fingerprint(db_path: Path, case: str) -> None:
    with sqlite3.connect(db_path) as connection:
        if case == "empty":
            connection.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('embedding_fingerprint', '')"
            )
        elif case == "whitespace":
            connection.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('embedding_fingerprint', '   ')"
            )
        elif case == "absent":
            connection.execute("DELETE FROM meta WHERE key='embedding_fingerprint'")
        elif case == "null":
            rows = connection.execute("SELECT key, value FROM meta").fetchall()
            connection.execute("DROP TABLE meta")
            connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            for key, value in rows:
                connection.execute("INSERT INTO meta(key, value) VALUES (?, ?)", (key, value))
            connection.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('embedding_fingerprint', NULL)"
            )
        else:
            raise ValueError(f"unknown stored fingerprint case: {case}")
        connection.commit()


# --- 1. MX18-6 Item 7: check_embedder fail-closed -------------------------------


def test_check_embedder_reexport_identity() -> None:
    assert memfw_catalog_contract.check_embedder is contract_fingerprints.check_embedder
    assert "check_embedder" in memfw_catalog_contract.__all__
    assert "check_embedder" in contract_fingerprints.__all__


@pytest.mark.parametrize(
    ("query", "collection"),
    [
        pytest.param(None, None, id="none-none"),
        pytest.param(None, FP64, id="none-fp64"),
        pytest.param(FP64, None, id="fp64-none"),
        pytest.param("", "", id="empty-empty"),
        pytest.param("", FP64, id="empty-fp64"),
        pytest.param(FP64, "", id="fp64-empty"),
        pytest.param(" ", " ", id="space-space"),
        pytest.param("   ", "   ", id="spaces3-spaces3"),
        pytest.param("\t\n ", "\t\n ", id="tabs-newlines-both"),
        pytest.param("", "  ", id="empty-vs-spaces"),
        pytest.param("   ", FP64, id="spaces-fp64"),
        pytest.param(FP64, "   ", id="fp64-spaces"),
        pytest.param(123, 123, id="int-int"),
        pytest.param(True, True, id="bool-bool"),
        pytest.param(1, True, id="int-eq-bool"),
        pytest.param(b"abc", b"abc", id="bytes-bytes"),
        pytest.param(["x"], ["x"], id="list-list"),
        pytest.param(object(), FP64, id="object-fp64"),
        pytest.param("aaa", "bbb", id="distinct-strings"),
    ],
)
def test_check_embedder_fail_closed_on_invalid_or_mismatched_inputs(
    query: Any, collection: Any
) -> None:
    assert memfw_catalog_contract.check_embedder(query, collection) == "embedder_mismatch"
    assert contract_fingerprints.check_embedder(query, collection) == "embedder_mismatch"


@pytest.mark.parametrize("value", ["abc", FP64])
def test_check_embedder_accepts_matching_non_whitespace_str(value: str) -> None:
    assert memfw_catalog_contract.check_embedder(value, value) is None
    assert contract_fingerprints.check_embedder(value, value) is None


# --- 2. MX18-6 Item 8: No-strip rule -------------------------------------------


def test_check_embedder_no_strip_comparison() -> None:
    for fn in (memfw_catalog_contract.check_embedder, contract_fingerprints.check_embedder):
        assert fn("abc ", "abc") == "embedder_mismatch"
        assert fn(" abc", "abc") == "embedder_mismatch"
        assert fn("abc\n", "abc") == "embedder_mismatch"
        assert fn("abc ", "abc ") is None
        assert fn(" abc", " abc") is None


def test_embedder_fingerprint_hashes_all_fields_verbatim_without_stripping() -> None:
    version_variants = (" v1", "v1 ", "v1", "   ", "")
    version_digests = [
        memfw_catalog_contract.embedder_fingerprint("model-x", ver, 8, "q:", "d:")
        for ver in version_variants
    ]
    assert len(set(version_digests)) == len(version_variants)
    for ver, digest in zip(version_variants, version_digests, strict=True):
        expected = hashlib.sha256(f"model-x|{ver}|8|q:|d:".encode()).hexdigest()
        assert digest == expected
        assert len(digest) == 64
        assert digest == digest.lower()

    model_variants = (" m", "m ", "m", "   ")
    model_digests = [
        memfw_catalog_contract.embedder_fingerprint(m, "v1", 8, "q:", "d:")
        for m in model_variants
    ]
    assert len(set(model_digests)) == len(model_variants)
    for m, digest in zip(model_variants, model_digests, strict=True):
        assert digest == hashlib.sha256(f"{m}|v1|8|q:|d:".encode()).hexdigest()

    instr_variants = (" x", "x ", "x", "   ", "")
    query_digests = [
        memfw_catalog_contract.embedder_fingerprint("model-x", "v1", 8, qi, "d:")
        for qi in instr_variants
    ]
    doc_digests = [
        memfw_catalog_contract.embedder_fingerprint("model-x", "v1", 8, "q:", di)
        for di in instr_variants
    ]
    assert len(set(query_digests)) == len(instr_variants)
    assert len(set(doc_digests)) == len(instr_variants)
    for instr, qd, dd in zip(instr_variants, query_digests, doc_digests, strict=True):
        assert qd == hashlib.sha256(f"model-x|v1|8|{instr}|d:".encode()).hexdigest()
        assert dd == hashlib.sha256(f"model-x|v1|8|q:|{instr}".encode()).hexdigest()


@pytest.mark.parametrize(
    ("version", "query_instr", "doc_instr"),
    [
        (" v1", " q ", " d "),
        ("v1 ", "q\t", "\nd"),
        ("   ", "   ", "   "),
        ("", "", ""),
    ],
)
def test_options_http_provider_canonical_and_qdrant_preserve_whitespace(
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    query_instr: str,
    doc_instr: str,
) -> None:
    env = {
        "MEMFW_EMBEDDING_URL": EMBEDDING_URL,
        "MEMFW_EMBEDDING_MODEL": "model-x",
        "MEMFW_EMBEDDING_DIMENSION": "4",
        "MEMFW_EMBEDDING_VERSION": version,
        "MEMFW_EMBEDDING_QUERY_INSTRUCTION": query_instr,
        "MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION": doc_instr,
        CATALOG_EMBEDDER_NOTES_ENV: "1",
        "MEMFW_CATALOG_EMBEDDER_QDRANT": "1",
    }

    opts = catalog_embedding_options(env, switch=CATALOG_EMBEDDER_NOTES_ENV)
    assert opts == {
        "version": version,
        "query_instruction": query_instr,
        "document_instruction": doc_instr,
    }

    direct = HttpEmbeddingProvider(
        EMBEDDING_URL,
        model="model-x",
        dimension=4,
        version=version,
        query_instruction=query_instr,
        document_instruction=doc_instr,
    )
    assert direct.version == version
    assert direct.query_instruction == query_instr
    assert direct.document_instruction == doc_instr

    from_env = notes_embedder_from_env(env, switch=CATALOG_EMBEDDER_NOTES_ENV)
    assert from_env is not None
    assert from_env.version == version
    assert from_env.query_instruction == query_instr
    assert from_env.document_instruction == doc_instr

    expected_fp = hashlib.sha256(
        f"model-x|{version}|4|{query_instr}|{doc_instr}".encode()
    ).hexdigest()
    assert canonical_embedder_fingerprint(direct) == expected_fp
    assert canonical_embedder_fingerprint(from_env) == expected_fp

    sent_inputs: list[list[str]] = []

    def fake_open_http(request: Any, *, timeout: float) -> _HttpJsonResponse:
        del timeout
        payload = json.loads(request.data.decode("utf-8"))
        sent_inputs.append(list(payload["input"]))
        return _HttpJsonResponse(
            {
                "data": [
                    {"index": idx, "embedding": [1.0, 0.0, 0.0, 0.0]}
                    for idx in range(len(payload["input"]))
                ]
            }
        )

    monkeypatch.setattr("memfw.notes.index.notes_http.open_http", fake_open_http)
    from_env.embed(["body"], role="document")
    from_env.embed(["needle"], role="query")
    assert sent_inputs == [[f"{doc_instr}body"], [f"{query_instr}needle"]]

    view = qembed.embedder_view_of(from_env, env)
    assert view.version == version
    assert view.query_instruction == query_instr
    assert view.document_instruction == doc_instr
    assert view.execution_version == version
    assert view.execution_query_instruction == query_instr
    assert view.execution_document_instruction == doc_instr
    assert view.fingerprint == expected_fp
    assert view.texts(["body"], role="document") == [f"{doc_instr}body"]
    assert view.texts(["needle"], role="query") == [f"{query_instr}needle"]


# --- 3a. Strict default-off gating ---------------------------------------------


@pytest.mark.parametrize("flag_value", [None, "0"])
def test_default_off_makes_zero_check_embedder_calls_and_preserves_legacy(
    tmp_path: Path,
    fake_qdrant: FakeQdrant,
    monkeypatch: pytest.MonkeyPatch,
    flag_value: str | None,
) -> None:
    if flag_value is None:
        for switch in SWITCHES:
            monkeypatch.delenv(switch, raising=False)
    else:
        for switch in SWITCHES:
            monkeypatch.setenv(switch, flag_value)

    monkeypatch.setenv("MEMFW_EMBEDDING_VERSION", "ignored-version")
    monkeypatch.setenv("MEMFW_EMBEDDING_QUERY_INSTRUCTION", "ignored-q: ")
    monkeypatch.setenv("MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION", "ignored-d: ")

    spy_calls: list[tuple[Any, Any]] = []
    original_check = contract_fingerprints.check_embedder

    def spy_check(query: Any, collection: Any) -> str | None:
        spy_calls.append((query, collection))
        return original_check(query, collection)

    monkeypatch.setattr(memfw_catalog_contract, "check_embedder", spy_check)
    monkeypatch.setattr(contract_fingerprints, "check_embedder", spy_check)

    # 1) Qdrant available / sync / search
    q_vault = _write_qdrant_vault(tmp_path / "qdrant-vault", memory_id="m-leg")
    q_embedder = RawTextEmbedder(query_instruction="", document_instruction="")
    q_provider = qdrant_factory({"vault": str(q_vault), "embedder": q_embedder})
    q_provider.client = _LocalQdrantClient(fake_qdrant)
    assert q_provider.fingerprint_enabled is False

    assert q_provider.available().available is False
    sync_report = qsync.sync(q_provider)
    assert sync_report.upserted == 1
    assert set(fake_qdrant.collections) == {"memfw"}
    assert q_provider.available().available is True
    q_hits = q_provider.search(
        "legacy", limit=5, budget=RecallBudget(), tenant="tenant-a", as_of=None
    )
    assert [hit.ref for hit in q_hits] == ["m-leg"]

    # 2) NotesIndex initialize / embedder_mismatch / search
    notes_root = _write_notes_tree(tmp_path / "notes")
    notes_db = tmp_path / "notes.sqlite"
    n_embedder = SyntheticEmbedder(query_instruction="", document_instruction="")
    notes_index = NotesIndex(notes_db, embedder=n_embedder)
    assert notes_index.catalog_embedder_enabled is False
    notes_index.initialize()
    notes_index.index(notes_root)
    _mutate_meta_fingerprint(notes_db, "empty")
    notes_index_reopened = NotesIndex(notes_db, embedder=n_embedder)
    assert notes_index_reopened.embedder_mismatch() is None
    notes_index_reopened.initialize()
    assert [hit.path for hit in notes_index_reopened.search("alpha", mode="hybrid")] == ["alpha.md"]
    assert [hit.path for hit in notes_index_reopened.search("alpha", mode="vector")] == ["alpha.md"]

    # 3) MemoryHybridRetriever search
    hybrid_repo = Repository(tmp_path / "hybrid-vault")
    hybrid_repo.init()
    hybrid_repo.add("Alpha", "synthetic alpha body", memory_id="m-alpha")
    h_embedder = SyntheticEmbedder(query_instruction="", document_instruction="")
    hybrid = MemoryHybridRetriever(hybrid_repo, embedder=h_embedder)
    assert hybrid.notes_index.catalog_embedder_enabled is False
    for mode in ("hybrid", "vector"):
        hybrid_res = hybrid.search("alpha", mode=mode)
        assert [item["id"] for item in hybrid_res["results"]] == ["m-alpha"]
        assert hybrid_res["errors"] == []
        assert hybrid_res["degraded"] is False

    # 4) RelatedIndex related
    rel_repo = Repository(tmp_path / "related-vault")
    rel_repo.init()
    rel_repo.add("Alpha", "shared synthetic body", memory_id="a", related=["b"])
    rel_repo.add("Beta", "shared synthetic body", memory_id="b")
    rel_index = RelatedIndex(tmp_path / "related.sqlite")
    rel_index.rebuild_memory(rel_repo)
    r_embedder = SyntheticEmbedder(version="v1", query_instruction="", document_instruction="")
    assert rel_index.build_semantic(r_embedder, limit=5) > 0
    with related_query_embedder(SyntheticEmbedder(version="v2")):
        rel_rows = rel_index.related("memory", "a")
    assert any(row["id"] == "b" and "semantic" in row["methods"] for row in rel_rows)

    assert spy_calls == []


# --- 3b. Flag-on fail-closed enforcement ---------------------------------------


@pytest.mark.parametrize(
    "bad_collection",
    [
        pytest.param("", id="empty"),
        pytest.param("   ", id="spaces"),
        pytest.param(None, id="none"),
    ],
)
def test_qdrant_factory_rejects_invalid_collection_when_enabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_collection: Any,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_EMBEDDER_QDRANT", "1")
    vault = _write_qdrant_vault(tmp_path / "vault")
    with pytest.raises(ValueError):
        qdrant_factory(
            {
                "vault": str(vault),
                "embedder": RawTextEmbedder(),
                "collection": bad_collection,
            }
        )


@pytest.mark.parametrize(
    "collection",
    [
        pytest.param("", id="empty"),
        pytest.param("   ", id="spaces"),
        pytest.param("memfw", id="legacy-memfw"),
    ],
)
def test_qdrant_flag_on_empty_whitespace_or_missing_fp_fails_closed(
    tmp_path: Path,
    fake_qdrant: FakeQdrant,
    monkeypatch: pytest.MonkeyPatch,
    collection: str,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_EMBEDDER_QDRANT", "1")
    vault = _write_qdrant_vault(tmp_path / "vault")
    embedder = RawTextEmbedder()
    settings = Settings(vault=vault, collection=collection, collection_explicit=True)
    provider = QdrantProvider(settings, embedder=embedder)
    provider.client = _LocalQdrantClient(fake_qdrant)

    avail = provider.available()
    assert avail.available is False
    assert avail.reason == "embedder_mismatch"

    with pytest.raises(ProviderUnavailable, match="^embedder_mismatch$"):
        provider.search("legacy", limit=5, budget=RecallBudget(), tenant="tenant-a", as_of=None)

    with pytest.raises(ProviderUnavailable, match="^embedder_mismatch$"):
        qsync.sync(provider)

    assert embedder.calls == []
    assert fake_qdrant.collections == {}


def test_qdrant_flag_on_drops_points_with_empty_whitespace_or_missing_embedder(
    tmp_path: Path,
    fake_qdrant: FakeQdrant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_EMBEDDER_QDRANT", "1")
    vault = _write_qdrant_vault(tmp_path / "vault")
    embedder = RawTextEmbedder()
    provider = qdrant_factory({"vault": str(vault), "embedder": embedder})
    fp64 = provider.canonical_embedder_fingerprint()

    class UnfilteredQueryClient(_LocalQdrantClient):
        def call(
            self,
            method: str,
            path: str,
            body: Any = None,
            *,
            allow_missing: bool = False,
            envelope: bool = True,
            **kwargs: Any,
        ) -> Any:
            if method == "POST" and path.endswith("/points/query"):
                base_payload = {
                    "kind": "memory",
                    "tenant": "tenant-a",
                    "vault": provider.vault_key,
                    "sha": "abc",
                }
                return {
                    "points": [
                        {
                            "id": "p-empty",
                            "score": 0.9,
                            "payload": {
                                **base_payload,
                                "memory_id": "m1",
                                "ref": "mem:m1",
                                "embedder": "",
                            },
                        },
                        {
                            "id": "p-ws",
                            "score": 0.9,
                            "payload": {
                                **base_payload,
                                "memory_id": "m2",
                                "ref": "mem:m2",
                                "embedder": "   ",
                            },
                        },
                        {
                            "id": "p-none",
                            "score": 0.9,
                            "payload": {
                                **base_payload,
                                "memory_id": "m3",
                                "ref": "mem:m3",
                                "embedder": None,
                            },
                        },
                        {
                            "id": "p-absent",
                            "score": 0.9,
                            "payload": {
                                **base_payload,
                                "memory_id": "m4",
                                "ref": "mem:m4",
                            },
                        },
                        {
                            "id": "p-valid",
                            "score": 0.8,
                            "payload": {
                                **base_payload,
                                "memory_id": "m-leg",
                                "ref": "mem:m-leg",
                                "embedder": fp64,
                            },
                        },
                    ]
                }
            return super().call(
                method, path, body, allow_missing=allow_missing, envelope=envelope, **kwargs
            )

    provider.client = UnfilteredQueryClient(fake_qdrant)
    candidates = provider.search(
        "legacy", limit=10, budget=RecallBudget(), tenant="tenant-a", as_of=None
    )
    assert [c.ref for c in candidates] == ["m-leg"]


@pytest.mark.parametrize("stored_case", ["empty", "whitespace", "null", "absent"])
def test_notes_index_flag_on_fail_closed_and_marks_stale_on_initialize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored_case: str,
) -> None:
    root = _write_notes_tree(tmp_path / "notes")
    db = tmp_path / "notes.sqlite"
    seed_embedder = SyntheticEmbedder()
    NotesIndex(db, embedder=seed_embedder).index(root)
    assert NotesIndex(db, embedder=seed_embedder).status()["vectors"] == 1
    _mutate_meta_fingerprint(db, stored_case)

    monkeypatch.setenv(CATALOG_EMBEDDER_NOTES_ENV, "1")
    query_embedder = SyntheticEmbedder()
    index = NotesIndex(db, embedder=query_embedder)
    assert index.embedder_mismatch() == "embedder_mismatch"

    for mode in ("vector", "hybrid"):
        with pytest.raises(EmbedderMismatchError, match="^embedder_mismatch$"):
            index.search("alpha", mode=mode)

    retriever = NotesRetriever(index, config=RetrievalConfig(mode="hybrid"))
    with pytest.raises(EmbedderMismatchError, match="^embedder_mismatch$"):
        retriever.search("alpha")

    assert query_embedder.calls == []

    dropped: list[bool] = []
    original_drop = NotesIndex._drop_vectors

    def spy_drop(self: NotesIndex, connection: sqlite3.Connection) -> None:
        dropped.append(True)
        original_drop(self, connection)

    monkeypatch.setattr(NotesIndex, "_drop_vectors", spy_drop)
    index.initialize()
    assert dropped == [True]
    assert index.status()["vectors"] == 0


@pytest.mark.parametrize("stored_case", ["empty", "whitespace", "null", "absent"])
def test_hybrid_flag_on_fail_closed_with_zero_results_and_zero_embed_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored_case: str,
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Synthetic alpha", "synthetic alpha body", memory_id="m-alpha")

    monkeypatch.setenv(CATALOG_EMBEDDER_HYBRID_ENV, "1")
    seed_embedder = SyntheticEmbedder()
    MemoryHybridRetriever(repo, embedder=seed_embedder, entity_enabled=True).rebuild()

    hybrid_db = repo.root / ".memory-hybrid.sqlite"
    _mutate_meta_fingerprint(hybrid_db, stored_case)

    query_embedder = SyntheticEmbedder()
    hybrid = MemoryHybridRetriever(repo, embedder=query_embedder, entity_enabled=True)

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("fail-closed must not rebuild, fall back, or warm")

    monkeypatch.setattr(hybrid, "rebuild", forbidden)
    monkeypatch.setattr(hybrid, "_fts_search", forbidden)
    monkeypatch.setattr(hybrid.entity_index, "search", forbidden)

    for mode in ("hybrid", "vector"):
        res = hybrid.search("alpha", mode=mode)
        assert res["results"] == []
        assert res["errors"] == ["embedder_mismatch"]
        assert res["degraded"] is True

    assert query_embedder.calls == []


@pytest.mark.parametrize("stored_model", ["", "   ", None, "__ABSENT__"])
def test_related_flag_on_fail_closed_on_empty_whitespace_or_missing_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored_model: str | None,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_EMBEDDER_RELATED", "1")
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Alpha", "shared synthetic body", memory_id="a", related=["b"])
    repo.add("Beta", "shared synthetic body", memory_id="b")

    rel_index = RelatedIndex(tmp_path / "related.sqlite")
    rel_index.rebuild_memory(repo)
    embedder = SyntheticEmbedder()
    assert rel_index.build_semantic(embedder, limit=5) > 0

    with sqlite3.connect(rel_index.path) as connection:
        rows = connection.execute(
            "SELECT rowid, evidence FROM related_edges WHERE method='semantic'"
        ).fetchall()
        assert rows
        for rowid, raw_evidence in rows:
            evidence = json.loads(raw_evidence)
            if stored_model == "__ABSENT__":
                evidence.pop("model", None)
            else:
                evidence["model"] = stored_model
            connection.execute(
                "UPDATE related_edges SET evidence=? WHERE rowid=?",
                (json.dumps(evidence), rowid),
            )
        connection.commit()
        before = connection.execute(
            "SELECT src_id, dst_id, method, evidence FROM related_edges ORDER BY rowid"
        ).fetchall()

    with related_query_embedder(embedder):
        with pytest.raises(RelatedEmbedderMismatchError, match="^embedder_mismatch$"):
            rel_index.related("memory", "a")

    with sqlite3.connect(rel_index.path) as connection:
        after = connection.execute(
            "SELECT src_id, dst_id, method, evidence FROM related_edges ORDER BY rowid"
        ).fetchall()
    assert after == before


# --- 4. MX18-1 Investigation guard: version defaults to "" (never None) --------


def test_version_defaults_to_empty_str_never_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEMFW_EMBEDDING_VERSION", raising=False)

    monkeypatch.setenv(CATALOG_EMBEDDER_NOTES_ENV, "1")
    opts = catalog_embedding_options(os.environ, switch=CATALOG_EMBEDDER_NOTES_ENV)
    assert opts["version"] == ""
    assert isinstance(opts["version"], str)
    assert opts["version"] is not None

    direct = HttpEmbeddingProvider(EMBEDDING_URL, model="model-x", dimension=4)
    assert direct.version == ""
    assert isinstance(direct.version, str)

    for switch_val in ("0", "1"):
        env = {
            "MEMFW_EMBEDDING_URL": EMBEDDING_URL,
            "MEMFW_EMBEDDING_MODEL": "model-x",
            "MEMFW_EMBEDDING_DIMENSION": "4",
            CATALOG_EMBEDDER_NOTES_ENV: switch_val,
        }
        from_env = notes_embedder_from_env(env, switch=CATALOG_EMBEDDER_NOTES_ENV)
        assert from_env is not None
        assert from_env.version == ""
        assert isinstance(from_env.version, str)

    class _NoVersionEmbedder:
        model = "model-x"
        dimension = 4

    class _NoneVersionEmbedder:
        model = "model-x"
        dimension = 4
        version = None

    expected_empty_fp = memfw_catalog_contract.embedder_fingerprint("model-x", "", 4, "", "")
    wrong_none_fp = memfw_catalog_contract.embedder_fingerprint("model-x", "None", 4, "", "")
    assert expected_empty_fp != wrong_none_fp

    for emb in (direct, _NoVersionEmbedder(), _NoneVersionEmbedder()):
        assert canonical_embedder_fingerprint(emb) == expected_empty_fp  # type: ignore[arg-type]

    for qdrant_env in ({}, {"MEMFW_CATALOG_EMBEDDER_QDRANT": "1"}):
        for emb in (direct, _NoVersionEmbedder(), _NoneVersionEmbedder()):
            view = qembed.embedder_view_of(emb, qdrant_env)
            assert view.version == ""
            assert isinstance(view.version, str)
            assert view.execution_version == ""
            assert isinstance(view.execution_version, str)
            assert view.fingerprint == expected_empty_fp

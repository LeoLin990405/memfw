"""Contract tests for qdrant-recall-v1 (M12).

Covers:
1. ProviderUnavailable fixed code propagation in Coordinator and RecallKernel.
2. Strict embedder_mismatch detection, hostile-server filtering rejection, and
   fingerprint-keyed availability cache invalidation (behind default-off flags).
3. Unified 5-field embedder fingerprint and versioned EnvEmbedder / factory opt-in.
4. QdrantClient timeout mapping, injected embedder failure codes, embedder budget
   deduction, shared InflightRegistry busy shedding, and RecallKernel provider_configs.
5. projection_version eager initialization and propagation through RecallOutcome
   and search_with_escalation.
6. retrieval_health embedder_mismatch:<name> integration.
7. Runtime.build_recall_kernel end-to-end with bm25s + qdrant and client-side RRF.
8. compare_sparse_hybrid default byte-identical output and opt-in qdrant_provider path.

Uses synthetic/fabricated vaults, loopback FakeQdrant / stdlib ThreadingHTTPServer,
and the loopback-only socket guard matching tests/test_adapter_qdrant.py.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import socket
import sys
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.notes import HttpEmbeddingProvider
from memfw.ports import Availability, Candidate, ProviderUnavailable, RecallBudget
from memfw.recall import Coordinator, FilterPolicy, InflightRegistry, ProviderConfig
from memfw.recall.boundary import RecallBoundary
from memfw.recall.builtin import FtsProvider, default_resolvers
from memfw.recall.escalate import SourceHint, search_with_escalation
from memfw.recall.kernel import RecallKernel, RecallOutcome, SourceScope
from memfw.recall.policy import MemoryMeta
from memfw.recall.resolve import Resolution
from memfw.retrieval.health import (
    affects_mode,
    check_reason,
    from_recall,
    health_for_outcome,
)
from memfw.retrieval.sparse_hybrid import (
    FabricatedDoc,
    FabricatedQuery,
    compare_sparse_hybrid,
)
from memfw.runtime import build_runtime

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-qdrant" / "src"
if str(ADAPTER_SRC) not in sys.path:  # workspace member; CI installs only memfw[dev]
    sys.path.insert(0, str(ADAPTER_SRC))
BM25S_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-bm25s" / "src"
if str(BM25S_SRC) not in sys.path:
    sys.path.insert(0, str(BM25S_SRC))

from memfw_adapter_qdrant import QdrantProvider, factory  # noqa: E402
from memfw_adapter_qdrant.embed import (  # noqa: E402
    EnvEmbedder,
    fingerprint_of,
)
from memfw_adapter_qdrant.fake import FakeQdrant  # noqa: E402
from memfw_adapter_qdrant.sync import sync  # noqa: E402

_WORD = re.compile(r"\w+")
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
_CONNECT = socket.socket.connect
_CONNECT_EX = socket.socket.connect_ex
_CREATE = socket.create_connection
_GETADDRINFO = socket.getaddrinfo


class WordsEmbedder:
    """Deterministic bag-of-words vectors (16 buckets); records every text it saw."""

    dimension = 16
    fingerprint = "words-16-test"

    def __init__(self) -> None:
        self.seen: list[str] = []

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        del role
        out = []
        for text in texts:
            self.seen.append(text)
            vector = [0.0] * self.dimension
            for word in _WORD.findall(text.lower()):
                vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % self.dimension] += 1
            norm = math.sqrt(sum(v * v for v in vector)) or 1.0
            out.append([v / norm if any(vector) else 1.0 / 4 for v in vector])
        return out


class OtherFingerprintEmbedder(WordsEmbedder):
    """Same 16 dimensions as WordsEmbedder, distinct fingerprint."""

    fingerprint = "words-16-other"


class NarrowEmbedder(WordsEmbedder):
    """Distinct 8-dimension embedder for collection dimension mismatch checks."""

    dimension = 8
    fingerprint = "words-8-narrow"


class BigramEmbedder:
    """Deterministic char-bigram + word vectors (16 dims) supporting CJK + ASCII."""

    dimension = 16
    fingerprint = "bigram-16-test"

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        del role
        out: list[list[float]] = []
        for text in texts:
            vector = [0.0] * self.dimension
            lower = text.lower()
            tokens = _WORD.findall(lower)
            grams = [
                lower[i : i + 2] for i in range(max(0, len(lower) - 1)) if lower[i : i + 2].strip()
            ]
            for item in [*tokens, *grams]:
                idx = int(hashlib.sha256(item.encode("utf-8")).hexdigest(), 16) % self.dimension
                vector[idx] += 1.0
            norm = math.sqrt(sum(v * v for v in vector)) or 1.0
            out.append([v / norm if any(vector) else 1.0 / 4 for v in vector])
        return out


@pytest.fixture(autouse=True)
def loopback_only(disable_network: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Narrow the suite's no-network guard to loopback fakes only."""

    def host_of(address: Any) -> str:
        return str(address[0]) if isinstance(address, tuple) and address else str(address)

    def guard(real: Any, address_index: int) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            if host_of(args[address_index]) not in _LOOPBACK:
                raise AssertionError("Tests must not open network sockets")
            return real(*args, **kwargs)

        return call

    monkeypatch.setattr(socket.socket, "connect", guard(_CONNECT, 1))
    monkeypatch.setattr(socket.socket, "connect_ex", guard(_CONNECT_EX, 1))
    monkeypatch.setattr(socket, "create_connection", guard(_CREATE, 0))
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, *a, **k: guard(_GETADDRINFO, 0)(host, *a, **k)
    )


@pytest.fixture(autouse=True)
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
        "MEMFW_EMBEDDING_URL",
        "MEMFW_EMBEDDING_MODEL",
        "MEMFW_EMBEDDING_DIMENSION",
        "MEMFW_EMBEDDING_VERSION",
        "MEMFW_EMBEDDING_TIMEOUT",
        "MEMFW_EMBEDDING_BATCH_SIZE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))


@pytest.fixture
def fake() -> Iterator[FakeQdrant]:
    with FakeQdrant() as server:
        yield server


def _vault(tmp_path: Path, name: str = "vault") -> Repository:
    repository = Repository(tmp_path / name)
    repository.init()
    path = repository.root / "vault.yaml"
    path.write_text(
        path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n", encoding="utf-8"
    )
    add = repository.add
    add("Homelab backup", "nightly homelab backup to the NAS", memory_id="m-backup")
    add("HAL9000 rack", "HAL9000 rack in the homelab, backup power", memory_id="m-hal")
    add("Release", "release v0.2.0 notes for memfw", memory_id="m-release")
    add("Private backup", "zebrafish backup keys", memory_id="m-priv", tags=["sensitivity:private"])
    add("Local note", "okapi homelab note", memory_id="m-local", tags=["privacy:local-private"])
    add(
        "Shared backup",
        "shared fleet backup schedule",
        memory_id="m-shared",
        tags=["privacy:shared"],
    )
    add("Alpha backup", "tenant alpha homelab backup notes", memory_id="m-alpha", tenant="alpha")
    MemoryIndex(repository.index_path).rebuild(repository)
    return repository


def _provider(
    repository: Repository, fake: FakeQdrant, embedder: Any = None, **options: Any
) -> QdrantProvider:
    settings: dict[str, Any] = {"vault": str(repository.root), "url": fake.url, **options}
    settings["embedder"] = embedder if embedder is not None else WordsEmbedder()
    return factory(settings)


def _meta(memory_id: str, *, tenant: str = "") -> MemoryMeta:
    return MemoryMeta(memory_id=memory_id, tenant=tenant, source="manual")


class _StubProvider:
    def __init__(
        self,
        name: str,
        refs: Sequence[str] = (),
        *,
        error: Exception | None = None,
        availability: Availability | None = None,
        delay: float = 0.0,
        block: threading.Event | None = None,
        projection_version: str = "",
        lexical: bool = False,
    ) -> None:
        self.name = name
        self.refs = list(refs)
        self.error = error
        self.availability = availability or Availability.ok()
        self.delay = delay
        self.block = block
        self.projection_version = projection_version
        self.lexical = lexical

    def available(self) -> Availability:
        return self.availability

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: datetime | None,
    ) -> Sequence[Candidate]:
        del query, budget, tenant, as_of
        if self.block is not None:
            self.block.wait(5.0)
        if self.delay > 0:
            time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return [
            Candidate(
                ref=ref,
                ref_kind="memory_id",
                score=1.0 / (idx + 1),
                provider=self.name,
                rank=idx + 1,
            )
            for idx, ref in enumerate(self.refs[:limit])
        ]


class _MetaResolver:
    def __init__(self, metas: Mapping[str, MemoryMeta]) -> None:
        self.metas = dict(metas)

    def resolve(self, refs: Sequence[str]) -> Mapping[str, Resolution]:
        return {ref: Resolution(ref, self.metas[ref]) for ref in refs if ref in self.metas}


class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        del request, client_address


# ---------------------------------------------------------------------------
# 1. ProviderUnavailable code propagation
# ---------------------------------------------------------------------------


def test_provider_unavailable_code_propagates_in_coordinator_and_kernel() -> None:
    exc = ProviderUnavailable("x", code="embedder_mismatch")
    assert exc.code == "embedder_mismatch"

    fts = _StubProvider("fts", ["m1"], lexical=True)
    qdrant = _StubProvider("qdrant", error=ProviderUnavailable("x", code="embedder_mismatch"))
    bad_code = _StubProvider("bad", error=ProviderUnavailable("x", code="bad code!"))
    resolvers = {"memory_id": _MetaResolver({"m1": _meta("m1")})}

    coord = Coordinator([fts, qdrant], resolvers=resolvers)
    result = coord.search("homelab backup notes", limit=5, policy=FilterPolicy())
    assert result.labels.degraded == {"qdrant": "unavailable:embedder_mismatch"}
    assert result.ids == ["m1"]

    kernel = RecallKernel([fts, qdrant, bad_code], resolvers=resolvers)
    outcome = kernel.search(
        "homelab backup notes",
        RecallBoundary(tier="fast", filters=FilterPolicy(), sources=("fts", "qdrant", "bad")),
    )
    by_name = {row.source: row for row in outcome.scope}
    assert by_name["qdrant"].status == "unavailable"
    assert by_name["qdrant"].reason == "embedder_mismatch"
    assert by_name["bad"].status == "unavailable"
    assert by_name["bad"].reason == "unavailable"
    assert outcome.partial is True
    assert outcome.ids == ["m1"]


def test_legacy_provider_unavailable_without_code_stays_unavailable() -> None:
    fts = _StubProvider("fts", ["m1"], lexical=True)
    hybrid = _StubProvider("hybrid", error=ProviderUnavailable("fell_back_to_fts"))
    resolvers = {"memory_id": _MetaResolver({"m1": _meta("m1")})}

    coord = Coordinator([fts, hybrid], resolvers=resolvers)
    result = coord.search("homelab backup notes", limit=5, policy=FilterPolicy())
    assert result.labels.degraded == {"hybrid": "unavailable"}

    kernel = RecallKernel([fts, hybrid], resolvers=resolvers)
    outcome = kernel.search(
        "homelab backup notes",
        RecallBoundary(tier="fast", filters=FilterPolicy(), sources=("fts", "hybrid")),
    )
    by_name = {row.source: row for row in outcome.scope}
    assert by_name["hybrid"].status == "unavailable"
    assert by_name["hybrid"].reason == "unavailable"


# ---------------------------------------------------------------------------
# 2. Strict embedder_mismatch & cache invalidation
# ---------------------------------------------------------------------------


def test_expected_embedder_fingerprint_mismatch_fails_without_server_call(
    tmp_path: Path, fake: FakeQdrant
) -> None:
    repository = _vault(tmp_path)
    sync(_provider(repository, fake))
    fake.requests.clear()

    strict = _provider(
        repository,
        fake,
        verify_embedder_fingerprint=True,
        expected_embedder_fingerprint="0000000000000000",
    )
    assert strict.available() == Availability.missing("embedder_mismatch")
    assert fake.requests == []
    with pytest.raises(ProviderUnavailable) as caught:
        strict.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert caught.value.code == "embedder_mismatch"
    assert fake.requests == []

    # Default-off flag preserves legacy behavior even when expected_embedder_fingerprint is set.
    legacy = _provider(
        repository,
        fake,
        verify_embedder_fingerprint=False,
        expected_embedder_fingerprint="0000000000000000",
    )
    assert legacy.available() == Availability.ok()
    assert legacy.search("homelab backup", limit=5, budget=RecallBudget(), tenant="", as_of=None)


def test_collection_vector_dimension_mismatch_triggers_embedder_mismatch(
    tmp_path: Path, fake: FakeQdrant
) -> None:
    repository = _vault(tmp_path)
    sync(_provider(repository, fake, WordsEmbedder()))  # collection dim = 16

    narrow_strict = _provider(repository, fake, NarrowEmbedder(), verify_embedder_fingerprint=True)
    assert narrow_strict.available() == Availability.missing("embedder_mismatch")

    narrow_legacy = _provider(repository, fake, NarrowEmbedder())
    assert narrow_legacy.available() == Availability.ok()
    assert (
        narrow_legacy.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None) == []
    )


def test_must_not_scroll_detects_mismatched_vault_points_and_blocks_stale_results(
    tmp_path: Path, fake: FakeQdrant
) -> None:
    repository = _vault(tmp_path)
    sync(_provider(repository, fake, WordsEmbedder()))

    # Legacy default keeps [] return and ok availability.
    legacy_other = _provider(repository, fake, OtherFingerprintEmbedder())
    assert legacy_other.available() == Availability.ok()
    assert (
        legacy_other.search("homelab backup", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        == []
    )

    # Strict mode detects vault points written with another embedder via must_not scroll.
    strict_other = _provider(
        repository, fake, OtherFingerprintEmbedder(), verify_embedder_fingerprint=True
    )
    assert strict_other.available() == Availability.missing("embedder_mismatch")

    kernel = RecallKernel([strict_other], resolvers=default_resolvers(repository.root))
    outcome = kernel.search(
        "homelab backup",
        RecallBoundary(tier="fast", filters=FilterPolicy(), sources=("qdrant",)),
    )
    assert outcome.found is False
    assert outcome.partial is True
    assert outcome.ids == []
    assert outcome.scope[0].status == "unavailable"
    assert outcome.scope[0].reason == "embedder_mismatch"


def test_empty_collection_for_vault_with_matching_dim_is_available(
    tmp_path: Path, fake: FakeQdrant
) -> None:
    repo_a = _vault(tmp_path, name="vault-a")
    repo_b = _vault(tmp_path, name="vault-b")
    sync(
        _provider(repo_b, fake, WordsEmbedder())
    )  # collection exists (dim 16), 0 points for repo_a

    provider_a = _provider(repo_a, fake, WordsEmbedder(), verify_embedder_fingerprint=True)
    assert provider_a.available() == Availability.ok()


def test_hostile_server_ignoring_filter_raises_embedder_mismatch_and_invalidates_cache(
    tmp_path: Path,
) -> None:
    repository = _vault(tmp_path)
    embedder = WordsEmbedder()
    fp = fingerprint_of(embedder)
    from memfw_adapter_qdrant.vault import points_key

    vkey = points_key(repository.root)
    requests: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            del format, args

        def _send(self, status: int, payload: Any) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            requests.append(("GET", self.path))
            if self.path == "/":
                self._send(200, {"title": "qdrant", "version": "1.20.2"})
                return
            if self.path == "/collections/memfw/exists":
                self._send(200, {"status": "ok", "result": {"exists": True}})
                return
            if self.path == "/collections/memfw":
                self._send(
                    200,
                    {
                        "status": "ok",
                        "result": {
                            "config": {"params": {"vectors": {"size": 16, "distance": "Cosine"}}}
                        },
                    },
                )
                return
            self._send(404, {"status": {"error": "not found"}})

        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            requests.append(("POST", self.path))
            if self.path == "/collections/memfw/points/scroll":
                self._send(
                    200, {"status": "ok", "result": {"points": [], "next_page_offset": None}}
                )
                return
            if self.path == "/collections/memfw/points/query":
                # Hostile server ignores filter & returns this vault with wrong embedder.
                self._send(
                    200,
                    {
                        "status": "ok",
                        "result": {
                            "points": [
                                {
                                    "id": "1",
                                    "version": 1,
                                    "score": 0.95,
                                    "payload": {
                                        "memory_id": "m-backup",
                                        "tenant": "",
                                        "vault": vkey,
                                        "embedder": f"not-{fp}",
                                    },
                                }
                            ]
                        },
                    },
                )
                return
            self._send(404, {"status": {"error": "not found"}})

    server = _QuietServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        strict = factory(
            {
                "vault": str(repository.root),
                "url": url,
                "embedder": embedder,
                "verify_embedder_fingerprint": True,
            }
        )
        assert strict.available() == Availability.ok()
        count_before_cache = len(requests)
        assert strict.available() == Availability.ok()
        assert len(requests) == count_before_cache  # cached

        with pytest.raises(ProviderUnavailable) as caught:
            strict.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert caught.value.code == "embedder_mismatch"

        # Cache must have been invalidated by the hostile-point mismatch.
        count_after_search = len(requests)
        assert strict.available() == Availability.ok()
        assert len(requests) > count_after_search

        # Legacy mode drops the wrong-embedder point and returns [].
        legacy = factory({"vault": str(repository.root), "url": url, "embedder": embedder})
        assert legacy.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None) == []
    finally:
        server.shutdown()
        server.server_close()


def test_availability_cache_invalidates_on_embedder_change_and_search_error(
    tmp_path: Path, fake: FakeQdrant
) -> None:
    repository = _vault(tmp_path)
    provider = _provider(repository, fake, WordsEmbedder(), verify_embedder_fingerprint=True)
    sync(provider)
    assert provider.available() == Availability.ok()
    fake.requests.clear()
    assert provider.available() == Availability.ok()
    assert fake.requests == []  # 30s TTL cache hit for same fingerprint

    # Swapping embedder invalidates cache immediately because fingerprint changed.
    provider.embedder = OtherFingerprintEmbedder()
    assert provider.available() == Availability.missing("embedder_mismatch")
    assert fake.requests  # actually queried Qdrant

    # Mutating dimension even with the same static fingerprint also invalidates cache & clears
    # projection_version if dimension becomes invalid.
    provider.embedder = WordsEmbedder()
    assert provider.available() == Availability.ok()
    fake.requests.clear()

    class StaticFpBadDim:
        fingerprint = WordsEmbedder.fingerprint
        dimension = 0

        def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
            del texts, role
            return []

    provider.embedder = StaticFpBadDim()
    assert provider.available() == Availability.missing("bad_dimension")
    assert provider.projection_version == ""

    class StaticFpDim8(WordsEmbedder):
        fingerprint = WordsEmbedder.fingerprint
        dimension = 8

    provider.embedder = WordsEmbedder()
    assert provider.available() == Availability.ok()
    fake.requests.clear()
    provider.embedder = StaticFpDim8()
    assert provider.available() == Availability.missing("embedder_mismatch")
    assert fake.requests  # dimension change invalidated cache despite identical fingerprint

    # Re-establish ok cache on WordsEmbedder, then trigger search error -> invalidates cache.
    provider.embedder = WordsEmbedder()
    assert provider.available() == Availability.ok()
    fake.requests.clear()
    with fake._lock:
        saved_collections = dict(fake.collections)
        fake.collections.clear()
    try:
        with pytest.raises(ProviderUnavailable):
            provider.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert provider.available() == Availability.missing("no_collection")
        assert fake.requests
    finally:
        with fake._lock:
            fake.collections.update(saved_collections)


# ---------------------------------------------------------------------------
# 3. Unified 5-field fingerprint & versioned opt-in
# ---------------------------------------------------------------------------


def test_unified_embedder_fingerprint_and_check() -> None:
    from memfw_adapter_qdrant import check_embedder_fingerprint, unified_embedder_fingerprint
    from memfw_adapter_qdrant import embed as qembed

    assert qembed.unified_embedder_fingerprint is unified_embedder_fingerprint
    assert qembed.check_embedder_fingerprint is check_embedder_fingerprint

    expected = hashlib.sha256(b"bge-m3|v1|1024|q:|d:").hexdigest()
    actual = unified_embedder_fingerprint("bge-m3", "v1", 1024, "q:", "d:")
    assert actual == expected
    assert len(actual) == 64 and actual == actual.lower()

    assert check_embedder_fingerprint(actual, expected) is None
    assert check_embedder_fingerprint(actual, "0" * 64) == "embedder_mismatch"
    assert check_embedder_fingerprint("", expected) == "embedder_mismatch"
    assert check_embedder_fingerprint(actual, "") == "embedder_mismatch"
    assert check_embedder_fingerprint("", "") == "embedder_mismatch"


def test_env_embedder_and_factory_version_opt_in(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "http://127.0.0.1:1/v1/embeddings"
    base_env = EnvEmbedder(url, model="bge-m3", dimension=1024)
    http_prov = HttpEmbeddingProvider(url, model="bge-m3", dimension=1024)
    assert base_env.fingerprint == http_prov.fingerprint

    versioned = EnvEmbedder(url, model="bge-m3", dimension=1024, model_version="v1")
    assert versioned.fingerprint != base_env.fingerprint

    repository = _vault(tmp_path)
    monkeypatch.setenv("MEMFW_EMBEDDING_URL", url)
    monkeypatch.setenv("MEMFW_EMBEDDING_MODEL", "bge-m3")
    monkeypatch.setenv("MEMFW_EMBEDDING_DIMENSION", "1024")

    p_default = factory({"vault": str(repository.root), "url": fake.url})
    assert isinstance(p_default.embedder, EnvEmbedder)
    assert p_default.embedder.fingerprint == base_env.fingerprint

    p_opt = factory({"vault": str(repository.root), "url": fake.url, "embedder_version": "v1"})
    assert isinstance(p_opt.embedder, EnvEmbedder)
    assert p_opt.embedder.fingerprint == versioned.fingerprint

    monkeypatch.setenv("MEMFW_EMBEDDING_VERSION", "v2")
    p_env = factory({"vault": str(repository.root), "url": fake.url})
    assert isinstance(p_env.embedder, EnvEmbedder)
    assert p_env.embedder.fingerprint != base_env.fingerprint
    assert p_env.embedder.fingerprint != versioned.fingerprint

    # Injecting an embedder that already carries model_version="v1" with conflicting
    # settings.embedder_version="v2" must NOT silently alias onto "v1".
    p_conflict_v2 = factory(
        {
            "vault": str(repository.root),
            "url": fake.url,
            "embedder": versioned,
            "embedder_version": "v2",
        }
    )
    assert (
        p_conflict_v2.embedder_fingerprint()
        != _provider(repository, fake, versioned).embedder_fingerprint()
    )
    assert p_conflict_v2.projection_version == f"qdrant-{p_conflict_v2.embedder_fingerprint()}"


# ---------------------------------------------------------------------------
# 4. Timeouts, injected embedder failures, InflightRegistry, & provider_configs
# ---------------------------------------------------------------------------


def test_qdrant_delay_maps_to_timeout_across_layers(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    with FakeQdrant() as fast_fake:
        sync(_provider(repository, fast_fake))

    with FakeQdrant(delay_seconds=0.4) as slow_fake:
        provider = _provider(repository, slow_fake, timeout_seconds=0.1)
        assert provider.available() == Availability.missing("timeout")
        with pytest.raises(ProviderUnavailable) as caught:
            provider.search(
                "homelab",
                limit=5,
                budget=RecallBudget(timeout_seconds=0.1),
                tenant="",
                as_of=None,
            )
        assert caught.value.code == "timeout"

        fts = FtsProvider(repository.root)
        resolvers = default_resolvers(repository.root)
        coord = Coordinator(
            [fts, provider],
            resolvers=resolvers,
            configs={"qdrant": ProviderConfig(budget=RecallBudget(timeout_seconds=1.0))},
        )
        coord_res = coord.search("homelab backup", limit=5, policy=FilterPolicy())
        assert coord_res.labels.degraded == {"qdrant": "unavailable:timeout"}
        assert coord_res.ids

        kernel = RecallKernel(
            [fts, provider],
            resolvers=resolvers,
            provider_configs={"qdrant": ProviderConfig(budget=RecallBudget(timeout_seconds=1.0))},
        )
        outcome = kernel.search(
            "homelab backup",
            RecallBoundary(tier="fast", filters=FilterPolicy(), sources=("fts", "qdrant")),
        )
        by_name = {row.source: row for row in outcome.scope}
        assert by_name["qdrant"].status == "unavailable"
        assert by_name["qdrant"].reason == "timeout"
        assert outcome.partial is True
        assert outcome.ids


def test_recall_kernel_wall_timeout_reports_timeout() -> None:
    release = threading.Event()
    fts = _StubProvider("fts", ["m-backup"], lexical=True)
    hung = _StubProvider("qdrant", ["m-hal"], block=release)
    kernel = RecallKernel(
        [fts, hung],
        resolvers={
            "memory_id": _MetaResolver({"m-backup": _meta("m-backup"), "m-hal": _meta("m-hal")})
        },
    )
    try:
        outcome = kernel.search(
            "homelab",
            RecallBoundary(
                tier="fast",
                filters=FilterPolicy(),
                sources=("fts", "qdrant"),
                timeout_seconds=0.05,
                total_timeout_seconds=0.5,
            ),
        )
    finally:
        release.set()
    by_name = {row.source: row for row in outcome.scope}
    assert by_name["qdrant"].status == "timeout"
    assert by_name["qdrant"].reason == "timeout"
    assert outcome.ids == ["m-backup"]
    assert outcome.partial is True


@pytest.mark.parametrize(
    ("raised", "expected_code"),
    [
        (TimeoutError("embed timed out"), "embedding_timeout"),
        (RuntimeError("embed crashed"), "embedding_unreachable"),
    ],
)
def test_injected_embedder_errors_map_to_fixed_codes(
    tmp_path: Path, fake: FakeQdrant, raised: Exception, expected_code: str
) -> None:
    repository = _vault(tmp_path)
    sync(_provider(repository, fake))

    class BrokenInjected(WordsEmbedder):
        def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
            del texts, role
            raise raised

    provider = _provider(repository, fake, BrokenInjected())
    with pytest.raises(ProviderUnavailable) as caught:
        provider.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert caught.value.code == expected_code

    kernel = RecallKernel([provider], resolvers=default_resolvers(repository.root))
    outcome = kernel.search(
        "homelab",
        RecallBoundary(tier="fast", filters=FilterPolicy(), sources=("qdrant",)),
    )
    assert outcome.scope[0].status == "unavailable"
    assert outcome.scope[0].reason == expected_code


def test_embedder_exceeding_budget_aborts_before_qdrant_call_when_verified(
    tmp_path: Path, fake: FakeQdrant
) -> None:
    repository = _vault(tmp_path)
    sync(_provider(repository, fake))
    fake.requests.clear()

    class SlowInjected(WordsEmbedder):
        def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
            time.sleep(0.12)
            return super().embed(texts, role=role)

    provider = _provider(repository, fake, SlowInjected(), verify_embedder_fingerprint=True)
    with pytest.raises(ProviderUnavailable) as caught:
        provider.search(
            "homelab",
            limit=5,
            budget=RecallBudget(timeout_seconds=0.05),
            tenant="",
            as_of=None,
        )
    assert caught.value.code == "timeout"
    assert not any(req["path"].endswith("/points/query") for req in fake.requests)


def test_recall_kernel_shared_inflight_registry_sheds_overlapping_search(tmp_path: Path) -> None:
    del tmp_path
    entered = threading.Event()
    release = threading.Event()

    class GateProvider(_StubProvider):
        def search(
            self,
            query: str,
            *,
            limit: int,
            budget: RecallBudget,
            tenant: str,
            as_of: datetime | None,
        ) -> Sequence[Candidate]:
            entered.set()
            release.wait(5.0)
            return super().search(query, limit=limit, budget=budget, tenant=tenant, as_of=as_of)

    registry = InflightRegistry()
    resolvers = {"memory_id": _MetaResolver({"m1": _meta("m1"), "m2": _meta("m2")})}
    k1 = RecallKernel(
        [_StubProvider("fts", ["m1"], lexical=True), GateProvider("qdrant", ["m2"])],
        resolvers=resolvers,
        inflight=registry,
    )
    k2 = RecallKernel(
        [_StubProvider("fts", ["m1"], lexical=True), _StubProvider("qdrant", ["m2"])],
        resolvers=resolvers,
        inflight=registry,
    )

    first_outcome: list[RecallOutcome] = []

    def run_first() -> None:
        first_outcome.append(
            k1.search(
                "homelab",
                RecallBoundary(
                    tier="fast",
                    filters=FilterPolicy(),
                    sources=("fts", "qdrant"),
                    timeout_seconds=2.0,
                    total_timeout_seconds=2.0,
                ),
            )
        )

    thread = threading.Thread(target=run_first, daemon=True)
    thread.start()
    try:
        assert entered.wait(2.0)
        second = k2.search(
            "homelab",
            RecallBoundary(tier="fast", filters=FilterPolicy(), sources=("fts", "qdrant")),
        )
    finally:
        release.set()
        thread.join(timeout=2.0)

    by_name = {row.source: row for row in second.scope}
    assert by_name["qdrant"].status == "busy"
    assert by_name["qdrant"].reason == "busy"
    assert second.ids == ["m1"]
    assert second.partial is True
    assert first_outcome and first_outcome[0].partial is False


def test_recall_kernel_provider_configs_weights_and_timeout_cap() -> None:
    resolvers = {"memory_id": _MetaResolver({"m1": _meta("m1"), "m2": _meta("m2")})}
    equal_kernel = RecallKernel(
        [_StubProvider("fts", ["m1"], lexical=True), _StubProvider("qdrant", ["m2"])],
        resolvers=resolvers,
    )
    equal_outcome = equal_kernel.search(
        "homelab",
        RecallBoundary(tier="fast", filters=FilterPolicy(), sources=("fts", "qdrant")),
    )
    assert equal_outcome.ids == ["m1", "m2"]  # equal weight -> route order tie-break

    weighted_kernel = RecallKernel(
        [_StubProvider("fts", ["m1"], lexical=True), _StubProvider("qdrant", ["m2"])],
        resolvers=resolvers,
        provider_configs={
            "fts": ProviderConfig(weight=0.5),
            "qdrant": ProviderConfig(weight=2.0),
        },
    )
    weighted_outcome = weighted_kernel.search(
        "homelab",
        RecallBoundary(tier="fast", filters=FilterPolicy(), sources=("fts", "qdrant")),
    )
    assert weighted_outcome.ids == ["m2", "m1"]
    assert weighted_outcome.hits[0].score > weighted_outcome.hits[1].score

    # Timeout cap: min(config_timeout=0.05, boundary.timeout_seconds=2.0) -> ~0.05s timeout.
    slow_qdrant = _StubProvider("qdrant", ["m2"], delay=0.35)
    capped_kernel = RecallKernel(
        [_StubProvider("fts", ["m1"], lexical=True), slow_qdrant],
        resolvers=resolvers,
        provider_configs={
            "qdrant": ProviderConfig(budget=RecallBudget(timeout_seconds=0.05)),
        },
    )
    started = time.monotonic()
    capped = capped_kernel.search(
        "homelab",
        RecallBoundary(
            tier="fast",
            filters=FilterPolicy(),
            sources=("fts", "qdrant"),
            timeout_seconds=2.0,
            total_timeout_seconds=2.0,
        ),
    )
    elapsed = time.monotonic() - started
    by_name = {row.source: row for row in capped.scope}
    assert by_name["qdrant"].status == "timeout"
    assert by_name["qdrant"].reason == "timeout"
    assert elapsed < 0.30


# ---------------------------------------------------------------------------
# 5. projection_version lifecycle
# ---------------------------------------------------------------------------


def test_qdrant_projection_version_eager_and_preserved_across_kernel_and_escalation(
    tmp_path: Path, fake: FakeQdrant
) -> None:
    from memfw_adapter_bm25s import factory as bm25s_factory

    repository = _vault(tmp_path)
    no_embedder = factory({"vault": str(repository.root), "url": fake.url})
    assert no_embedder.projection_version == ""

    qdrant = _provider(repository, fake)
    expected_q_ver = f"qdrant-{fingerprint_of(qdrant.embedder)}"
    assert qdrant.projection_version == expected_q_ver  # eager at construction
    assert qdrant.search("   ", limit=5, budget=RecallBudget(), tenant="", as_of=None) == []
    assert qdrant.projection_version == expected_q_ver
    assert qdrant.search("homelab", limit=0, budget=RecallBudget(), tenant="", as_of=None) == []
    assert qdrant.projection_version == expected_q_ver

    sync(qdrant)
    bm25s = bm25s_factory({"vault": str(repository.root), "data_dir": str(tmp_path / "bm25s_data")})

    # Positional 5-arg and 6-arg SourceScope backwards compatibility.
    s5 = SourceScope("fts", "ok", "", 0, 0)
    s6 = SourceScope("fts", "ok", "", 0, 0, 1)
    assert s5.projection_version == "" and s6.projection_version == ""

    kernel = RecallKernel([bm25s, qdrant], resolvers=default_resolvers(repository.root))
    outcome = kernel.search(
        "homelab backup",
        RecallBoundary(tier="fast", filters=FilterPolicy(), sources=("bm25s", "qdrant")),
    )
    assert outcome.projection_versions["qdrant"] == expected_q_ver
    assert outcome.projection_versions["bm25s"].startswith("bm25s-")
    by_name = {row.source: row for row in outcome.scope}
    assert by_name["qdrant"].projection_version == expected_q_ver
    assert by_name["bm25s"].projection_version == outcome.projection_versions["bm25s"]

    # Escalation preserves projection_versions across initial + added steps.
    # Use a query that misses lexical bm25s (found=False, status=ok) so escalation runs qdrant.
    escalated = search_with_escalation(
        kernel,
        "unmatchedlexicaltermzzz",
        RecallBoundary(tier="fast", filters=FilterPolicy(), sources=("bm25s",)),
        [SourceHint("qdrant", "category", benefit=10.0, cost=1.0)],
        max_steps=1,
    )
    assert escalated.projection_versions == outcome.projection_versions
    esc_scope = {row.source: row for row in escalated.scope}
    assert set(esc_scope) == {"bm25s", "qdrant"}
    assert esc_scope["qdrant"].projection_version == expected_q_ver
    assert esc_scope["bm25s"].projection_version.startswith("bm25s-")


# ---------------------------------------------------------------------------
# 6. retrieval_health integration
# ---------------------------------------------------------------------------


def test_retrieval_health_embedder_mismatch_code_and_emitters() -> None:
    assert check_reason("embedder_mismatch:qdrant") == "embedder_mismatch:qdrant"
    assert affects_mode("embedder_mismatch:qdrant") == "yes"

    # from_recall with hits -> degraded
    h_with_hits = from_recall(
        {"degraded": {"qdrant": "unavailable:embedder_mismatch"}, "providers": ["bm25s"]},
        None,
        result_count=2,
    )
    assert "embedder_mismatch:qdrant" in h_with_hits["reasons"]
    assert "source_unavailable:qdrant" in h_with_hits["reasons"]
    assert h_with_hits["mode"] == "degraded"
    assert h_with_hits["confidence"] == "medium"

    # from_recall with 0 hits -> empty + empty_degraded
    h_empty = from_recall(
        {"degraded": {"qdrant": "unavailable:embedder_mismatch"}, "providers": []},
        None,
        result_count=0,
    )
    assert "embedder_mismatch:qdrant" in h_empty["reasons"]
    assert "source_unavailable:qdrant" in h_empty["reasons"]
    assert "empty_degraded" in h_empty["reasons"]
    assert h_empty["mode"] == "empty"

    # health_for_outcome with hits
    outcome_ok = RecallOutcome(
        found=True,
        hits=(),
        partial=True,
        scope=(
            SourceScope("bm25s", "ok", "", 1, 1, 1, "bm25s-1"),
            SourceScope("qdrant", "unavailable", "embedder_mismatch", 0, 1, 0, ""),
        ),
    )
    # Use a dummy hit list length via RecallHit-like count by constructing a real RecallHit:
    from memfw.recall.coordinator import RecallHit

    hit = RecallHit("m-backup", 0.016, ("bm25s",), {"bm25s": 1}, {"bm25s": 1.0})
    outcome_with_hit = RecallOutcome(
        found=True,
        hits=(hit,),
        partial=True,
        scope=outcome_ok.scope,
    )
    h_out = health_for_outcome(outcome_with_hit)
    assert "embedder_mismatch:qdrant" in h_out["reasons"]
    assert "source_unavailable:qdrant" in h_out["reasons"]
    assert h_out["mode"] == "degraded"

    # health_for_outcome with 0 hits -> empty
    outcome_empty = RecallOutcome(
        found=False,
        hits=(),
        partial=True,
        scope=(SourceScope("qdrant", "unavailable", "embedder_mismatch", 0, 1, 0, ""),),
    )
    h_out_empty = health_for_outcome(outcome_empty)
    assert "embedder_mismatch:qdrant" in h_out_empty["reasons"]
    assert "source_unavailable:qdrant" in h_out_empty["reasons"]
    assert "empty_degraded" in h_out_empty["reasons"]
    assert h_out_empty["mode"] == "empty"


# ---------------------------------------------------------------------------
# 7. Runtime.build_recall_kernel end-to-end (two adapters + client RRF)
# ---------------------------------------------------------------------------


def _configure_adapters(repository: Repository, adapters: list[dict[str, Any]]) -> None:
    path = repository.root / "vault.yaml"
    path.write_text(
        path.read_text(encoding="utf-8")
        + "runtime:\n  recall:\n    adapters: "
        + json.dumps(adapters)
        + "\n",
        encoding="utf-8",
    )


def test_runtime_build_recall_kernel_end_to_end_healthy_and_degraded(
    tmp_path: Path, fake: FakeQdrant
) -> None:
    repository = _vault(tmp_path)
    embedder = WordsEmbedder()
    sync(_provider(repository, fake, embedder))

    _configure_adapters(
        repository,
        [
            {
                "factory": "memfw_adapter_bm25s:factory",
                "options": {"data_dir": str(tmp_path / "bm25s_data")},
            },
            {
                "factory": "memfw_adapter_qdrant:factory",
                "options": {
                    "url": fake.url,
                    "verify_embedder_fingerprint": True,
                    "timeout_seconds": 1.0,
                },
            },
        ],
    )

    # Healthy: both adapters answer, RRF fuses, privacy/tenant enforced, projection_versions set.
    runtime = build_runtime(repository.root, embedder=embedder, record_access=False)
    kernel = runtime.build_recall_kernel()
    boundary = RecallBoundary(
        tier="fast", filters=FilterPolicy(tenant=""), sources=("bm25s", "qdrant")
    )
    outcome = kernel.search("homelab backup", boundary)
    assert outcome.found is True
    assert outcome.partial is False
    assert set(outcome.projection_versions) == {"bm25s", "qdrant"}
    assert outcome.projection_versions["qdrant"] == f"qdrant-{fingerprint_of(embedder)}"
    assert outcome.projection_versions["bm25s"].startswith("bm25s-")
    assert any(set(hit.providers) == {"bm25s", "qdrant"} for hit in outcome.hits)
    assert {"m-priv", "m-local", "m-alpha"}.isdisjoint(outcome.ids)

    alpha = kernel.search(
        "homelab backup",
        RecallBoundary(
            tier="fast", filters=FilterPolicy(tenant="alpha"), sources=("bm25s", "qdrant")
        ),
    )
    assert alpha.ids == ["m-alpha"]

    # Degraded (embedder_mismatch): bm25s answers, partial=True, qdrant unavailable.
    mismatch_runtime = build_runtime(
        repository.root, embedder=OtherFingerprintEmbedder(), record_access=False
    )
    mismatch_outcome = mismatch_runtime.build_recall_kernel().search("homelab backup", boundary)
    assert mismatch_outcome.found is True and "m-backup" in mismatch_outcome.ids
    assert mismatch_outcome.partial is True
    by_name = {row.source: row for row in mismatch_outcome.scope}
    assert by_name["qdrant"].status == "unavailable"
    assert by_name["qdrant"].reason == "embedder_mismatch"
    health = health_for_outcome(mismatch_outcome)
    assert {"embedder_mismatch:qdrant", "source_unavailable:qdrant"} <= set(health["reasons"])

    # Degraded (unreachable): closed port.
    dead_fake = FakeQdrant()
    dead_port = dead_fake.port
    dead_fake._server.server_close()
    down_repo = _vault(tmp_path, name="vault-down")
    _configure_adapters(
        down_repo,
        [
            {
                "factory": "memfw_adapter_bm25s:factory",
                "options": {"data_dir": str(tmp_path / "bm25s_down")},
            },
            {
                "factory": "memfw_adapter_qdrant:factory",
                "options": {"url": f"http://127.0.0.1:{dead_port}", "timeout_seconds": 0.5},
            },
        ],
    )
    down_runtime = build_runtime(down_repo.root, embedder=embedder, record_access=False)
    down_outcome = down_runtime.build_recall_kernel().search("homelab backup", boundary)
    assert down_outcome.found is True and down_outcome.partial is True
    down_scope = {row.source: row for row in down_outcome.scope}
    assert down_scope["qdrant"].status == "unavailable"
    assert down_scope["qdrant"].reason == "unreachable"

    # Degraded (timeout): slow FakeQdrant.
    with FakeQdrant(delay_seconds=0.4) as slow_fake:
        slow_repo = _vault(tmp_path, name="vault-slow")
        _configure_adapters(
            slow_repo,
            [
                {
                    "factory": "memfw_adapter_bm25s:factory",
                    "options": {"data_dir": str(tmp_path / "bm25s_slow")},
                },
                {
                    "factory": "memfw_adapter_qdrant:factory",
                    "options": {"url": slow_fake.url, "timeout_seconds": 0.1},
                },
            ],
        )
        slow_runtime = build_runtime(slow_repo.root, embedder=embedder, record_access=False)
        slow_outcome = slow_runtime.build_recall_kernel().search("homelab backup", boundary)
        assert slow_outcome.found is True and slow_outcome.partial is True
        slow_scope = {row.source: row for row in slow_outcome.scope}
        assert slow_scope["qdrant"].status == "unavailable"
        assert slow_scope["qdrant"].reason == "timeout"


def test_default_vault_without_adapters_keeps_runtime_search_unchanged(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    runtime = build_runtime(repository.root, record_access=False)
    two_stage = runtime.search("homelab backup", limit=10, mode="two_stage")
    fts = runtime.search("homelab backup", limit=10, mode="fts")
    assert two_stage["recall"]["providers"] == ["fts"]
    assert [row["id"] for row in two_stage["results"]] == [row["id"] for row in fts["results"]]


# ---------------------------------------------------------------------------
# 8. compare_sparse_hybrid
# ---------------------------------------------------------------------------


def test_compare_sparse_hybrid_default_is_exact_and_unchanged() -> None:
    report = compare_sparse_hybrid(
        (
            FabricatedDoc("dock", "城北渡口把潮汐表钉在木牌上"),
            FabricatedDoc("belt", "南站行李传送带周四停机检修"),
        ),
        (FabricatedQuery("潮汐表", "dock"),),
        limit=1,
    )
    assert set(report) == {
        "n",
        "limit",
        "sparse_backend",
        "bm25s_version",
        "tokenizer",
        "qdrant_used",
        "qdrant_reason",
        "bm25s_hits",
        "hybrid_hits",
        "n11",
        "n10",
        "n01",
        "n00",
        "effect",
        "ci_low",
        "ci_high",
        "bm25s_p50_ms",
        "hybrid_p50_ms",
        "decision",
    }
    assert report["qdrant_used"] is False
    assert report["qdrant_reason"] == "client_missing"
    assert report["bm25s_hits"] == 1


def test_compare_sparse_hybrid_opt_in_qdrant_and_clean_fallbacks(
    tmp_path: Path, fake: FakeQdrant
) -> None:
    pytest.importorskip("bm25s")
    docs = (
        FabricatedDoc("dock", "城北渡口把潮汐表钉在木牌上"),
        FabricatedDoc("belt", "南站行李传送带周四停机检修"),
        FabricatedDoc("kiln", "西巷砖窑用松枝试烧一批陶坯"),
        FabricatedDoc("lamp", "桥洞灯塔的玻璃罩被海风蒙住"),
    )
    queries = (
        FabricatedQuery("潮汐表", "dock"),
        FabricatedQuery("传送带检修", "belt"),
        FabricatedQuery("松枝陶坯", "kiln"),
        FabricatedQuery("玻璃罩灯塔", "lamp"),
    )
    repo = Repository(tmp_path / "pair-vault")
    repo.init()
    path = repo.root / "vault.yaml"
    path.write_text(
        path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n", encoding="utf-8"
    )
    for doc in docs:
        repo.add(doc.doc_id, doc.text, memory_id=doc.doc_id)

    embedder = BigramEmbedder()
    provider = factory(
        {
            "vault": str(repo.root),
            "url": fake.url,
            "embedder": embedder,
            "verify_embedder_fingerprint": True,
        }
    )
    sync(provider)

    report = compare_sparse_hybrid(docs, queries, limit=3, qdrant_provider=provider)
    assert report["qdrant_used"] is True
    assert report["qdrant_reason"] == ""
    assert int(report["qdrant_hits"]) >= 1
    assert float(report["qdrant_p50_ms"]) >= 0.0
    assert report["qdrant_projection_version"] == provider.projection_version
    assert int(report["hybrid_hits"]) >= 1

    # Verify client-side RRF k=60 fusion combines [bm25s, qdrant]:
    # Query misses lexical bm25s ("synonym"), while Qdrant's vector matches "dock" at rank 1.
    class SynonymDockEmbedder(BigramEmbedder):
        fingerprint = "synonym-dock-16"

        def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
            mapped = [
                "城北渡口把潮汐表钉在木牌上"
                if (role == "query" and text == "江边水位公告")
                else text
                for text in texts
            ]
            return super().embed(mapped, role=role)

    syn_provider = factory(
        {
            "vault": str(repo.root),
            "url": fake.url,
            "embedder": SynonymDockEmbedder(),
            "verify_embedder_fingerprint": True,
        }
    )
    sync(syn_provider)
    rrf_report = compare_sparse_hybrid(
        docs,
        (FabricatedQuery("江边水位公告", "dock"),),
        limit=1,
        qdrant_provider=syn_provider,
    )
    assert rrf_report["qdrant_used"] is True
    assert rrf_report["bm25s_hits"] == 0
    assert rrf_report["qdrant_hits"] == 1
    assert rrf_report["hybrid_hits"] == 1  # fused from [bm25s=[], qdrant=["dock"]] via RRF k=60

    # Opt-in fallback: embedder_mismatch -> clean fallback without crash.
    mismatched = factory(
        {
            "vault": str(repo.root),
            "url": fake.url,
            "embedder": OtherFingerprintEmbedder(),
            "verify_embedder_fingerprint": True,
        }
    )
    mm_report = compare_sparse_hybrid(docs, queries, limit=3, qdrant_provider=mismatched)
    assert mm_report["qdrant_used"] is False
    assert mm_report["qdrant_reason"] == "embedder_mismatch"
    assert int(mm_report["bm25s_hits"]) >= 1

    # Opt-in fallback: down Qdrant -> clean fallback with unreachable.
    dead = FakeQdrant()
    dead_port = dead.port
    dead._server.server_close()
    down = factory(
        {
            "vault": str(repo.root),
            "url": f"http://127.0.0.1:{dead_port}",
            "embedder": embedder,
        }
    )
    down_report = compare_sparse_hybrid(docs, queries, limit=3, qdrant_provider=down)
    assert down_report["qdrant_used"] is False
    assert down_report["qdrant_reason"] == "unreachable"
    assert int(down_report["bm25s_hits"]) >= 1

    # Fallback parity with qdrant_provider=None even on zero-overlap queries where bm25s pads
    # zero-score rows (important #1 regression test).
    zero_queries = (FabricatedQuery("完全不存在的词条测试", "dock"),)
    baseline_zero = compare_sparse_hybrid(docs, zero_queries, limit=1)
    fallback_zero = compare_sparse_hybrid(docs, zero_queries, limit=1, qdrant_provider=down)
    mismatch_fallback_zero = compare_sparse_hybrid(
        docs, zero_queries, limit=1, qdrant_provider=mismatched
    )
    for key in (
        "bm25s_hits",
        "hybrid_hits",
        "n11",
        "n10",
        "n01",
        "n00",
        "effect",
        "ci_low",
        "ci_high",
        "decision",
    ):
        assert fallback_zero[key] == baseline_zero[key]
        assert mismatch_fallback_zero[key] == baseline_zero[key]

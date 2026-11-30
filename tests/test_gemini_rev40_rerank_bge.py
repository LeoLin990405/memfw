"""rev=40 Task A1 TDD tests for RR-1 (`bge-reranker-v2-m3-Q8_0`) and MX18-10 (loopback gate).

Pure synthetic notes/hits and fake/monkeypatched HTTP or local loopback server only.
"""

from __future__ import annotations

import inspect
import io
import json
import logging
import socket
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app, notes_search
from memfw.notes import http as notes_http
from memfw.notes import mcp as notes_mcp
from memfw.notes.index import ALLOW_REMOTE_ENV, NoteHit, NotesIndex
from memfw.notes.retrieval import (
    DEFAULT_RERANK_MODEL,
    RERANK_WITHHELD,
    HttpRerankerProvider,
    NotesRetriever,
    RetrievalConfig,
)
from memfw.retrieval.rerank import HttpReranker, rerank_for_tier

EXPECTED_MODEL = "bge-reranker-v2-m3-Q8_0"

_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex
_REAL_CREATE_CONNECTION = socket.create_connection
_REAL_GETADDRINFO = socket.getaddrinfo
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
_LOOPBACK_ADDRS = {"127.0.0.1", "::1"}

runner = CliRunner()


@pytest.fixture(autouse=True)
def _clean_remote_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep MEMFW_EMBEDDING_ALLOW_REMOTE and proxy variables clean for every test."""

    monkeypatch.delenv(ALLOW_REMOTE_ENV, raising=False)
    for var in (
        "http_proxy",
        "https_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "all_proxy",
        "no_proxy",
        "NO_PROXY",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture()
def allow_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Permit connections strictly to local loopback addresses while blocking off-host sockets."""

    def connect(self: socket.socket, address: Any) -> Any:
        assert address[0] in _LOOPBACK_ADDRS, f"non-loopback connect to {address[0]}"
        return _REAL_CONNECT(self, address)

    def connect_ex(self: socket.socket, address: Any) -> Any:
        assert address[0] in _LOOPBACK_ADDRS, f"non-loopback connect_ex to {address[0]}"
        return _REAL_CONNECT_EX(self, address)

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        assert host in _LOOPBACK_HOSTS, f"non-loopback lookup of {host}"
        return _REAL_GETADDRINFO(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", _REAL_CREATE_CONNECTION)


class _FakeServer(ThreadingHTTPServer):
    calls: list[tuple[str, dict[str, Any]]]


def _reordering_response_bytes(payload: dict[str, Any]) -> bytes:
    """Build Jina or TEI JSON scoring later candidates higher so order changes."""

    if "documents" in payload:
        count = len(payload["documents"])
        body: object = {
            "results": [
                {"index": index, "relevance_score": float(index + 1)} for index in range(count)
            ]
        }
    else:
        count = len(payload.get("texts", []))
        body = [{"index": index, "score": float(index + 1)} for index in range(count)]
    return json.dumps(body).encode("utf-8")


class _FakeRerankHandler(BaseHTTPRequestHandler):
    server: _FakeServer

    def do_POST(self) -> None:  # noqa: N802 - stdlib HTTP handler method name
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length) or b"{}")
        self.server.calls.append((self.path, payload))
        raw = _reordering_response_bytes(payload)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@contextmanager
def _local_rerank_server() -> Iterator[_FakeServer]:
    server = _FakeServer(("127.0.0.1", 0), _FakeRerankHandler)
    server.calls = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class _FakeHttpResponse(io.BytesIO):
    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *args: object) -> bool:
        del args
        return False


def _spy_blocking_open_http(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    def forbid_open_http(request: Any, timeout: float = 0) -> Any:
        del timeout
        calls.append(request)
        raise AssertionError(f"memfw.notes.http.open_http must not be called: {request.full_url}")

    monkeypatch.setattr(notes_http, "open_http", forbid_open_http)
    return calls


def _spy_reordering_open_http(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_open_http(request: Any, timeout: float = 0) -> _FakeHttpResponse:
        del timeout
        payload = json.loads(request.data.decode("utf-8"))
        calls.append((request.full_url, payload))
        return _FakeHttpResponse(_reordering_response_bytes(payload))

    monkeypatch.setattr(notes_http, "open_http", fake_open_http)
    return calls


def _hits() -> list[NoteHit]:
    return [
        NoteHit(
            path="a.md",
            title="Alpha",
            heading="H1",
            content="alpha synthetic body",
            score=0.9,
            rank=1,
            source="fts",
            tags=["tag-a"],
            section_id=10,
            content_hash="hash-a",
        ),
        NoteHit(
            path="b.md",
            title="Beta",
            heading="H2",
            content="beta synthetic body",
            score=0.5,
            rank=2,
            source="vector",
            tags=["tag-b"],
            section_id=20,
            content_hash="hash-b",
        ),
        NoteHit(
            path="c.md",
            title="Gamma",
            heading="H3",
            content="gamma synthetic body",
            score=0.2,
            rank=3,
            source="hybrid",
            tags=["tag-c"],
            section_id=30,
            content_hash="hash-c",
        ),
    ]


def _build_synthetic_vault(tmp_path: Path) -> tuple[Path, Path, NotesIndex]:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "a.md").write_text("# Alpha\n\ncorpus alpha corpus.\n", encoding="utf-8")
    (vault / "b.md").write_text("# Beta\n\ncorpus beta.\n", encoding="utf-8")
    db = tmp_path / "notes.sqlite"
    index = NotesIndex(db)
    index.index(vault)
    return vault, db, index


# --- RR-1: Default & Example Model (`bge-reranker-v2-m3-Q8_0`) + Default-Off ---


def test_default_rerank_model_constant_is_bge_q8() -> None:
    assert DEFAULT_RERANK_MODEL == EXPECTED_MODEL


def test_cli_notes_search_defaults_use_bge_and_remain_disabled() -> None:
    parameters = inspect.signature(notes_search).parameters
    assert parameters["rerank_model"].default == EXPECTED_MODEL
    assert parameters["rerank_endpoint"].default is None
    assert parameters["rerank_candidates"].default == 0
    assert parameters["allow_remote"].default is False


def test_cli_enabled_without_rerank_model_sends_bge_model(
    tmp_path: Path, allow_loopback: None
) -> None:
    del allow_loopback
    _vault, db, _index = _build_synthetic_vault(tmp_path)
    with _local_rerank_server() as server:
        endpoint = f"http://127.0.0.1:{server.server_address[1]}/v1/rerank"
        plain = runner.invoke(app, ["notes", "search", "corpus", "--db", str(db), "--mode", "fts"])
        assert plain.exit_code == 0, plain.output
        reranked = runner.invoke(
            app,
            [
                "notes",
                "search",
                "corpus",
                "--db",
                str(db),
                "--mode",
                "fts",
                "--rerank-endpoint",
                endpoint,
                "--rerank-candidates",
                "2",
            ],
        )
        assert reranked.exit_code == 0, reranked.output

    assert len(server.calls) == 1
    path, payload = server.calls[0]
    assert path == "/v1/rerank"
    assert payload["model"] == EXPECTED_MODEL
    plain_paths = [row["path"] for row in json.loads(plain.stdout)["results"]]
    reranked_data = json.loads(reranked.stdout)
    assert reranked_data["errors"] == []
    assert [row["path"] for row in reranked_data["results"]] == list(reversed(plain_paths))


def test_mcp_main_default_rerank_model_and_omitted_endpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: list[Any] = []
    monkeypatch.setattr(notes_mcp, "serve", captured.append)

    notes_mcp.main(
        [
            "--root",
            str(tmp_path),
            "--db",
            str(tmp_path / "with-endpoint.sqlite"),
            "--rerank-endpoint",
            "http://127.0.0.1:8099/v1/rerank",
        ]
    )
    notes_mcp.main(
        [
            "--root",
            str(tmp_path),
            "--db",
            str(tmp_path / "without-endpoint.sqlite"),
        ]
    )

    assert len(captured) == 2
    provider = captured[0].reranker
    assert isinstance(provider, HttpRerankerProvider)
    assert provider.model == EXPECTED_MODEL
    assert provider.backend == "llama.cpp"
    assert provider.api_format == "jina"
    assert provider.batch_size == 20
    assert captured[1].reranker is None


def test_default_off_zero_http_requests_across_cli_mcp_retriever_and_tier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _spy_blocking_open_http(monkeypatch)
    vault, db, index = _build_synthetic_vault(tmp_path)

    # 1. CLI: omitted endpoint and endpoint with default rerank_candidates == 0
    cli_plain = runner.invoke(app, ["notes", "search", "corpus", "--db", str(db), "--mode", "fts"])
    cli_endpoint_zero = runner.invoke(
        app,
        [
            "notes",
            "search",
            "corpus",
            "--db",
            str(db),
            "--mode",
            "fts",
            "--rerank-endpoint",
            "http://example.invalid/v1/rerank",
        ],
    )
    assert cli_plain.exit_code == 0, cli_plain.output
    assert cli_endpoint_zero.exit_code == 0, cli_endpoint_zero.output
    plain_json = json.loads(cli_plain.stdout)
    endpoint_zero_json = json.loads(cli_endpoint_zero.stdout)
    plain_json.pop("trace_id", None)
    endpoint_zero_json.pop("trace_id", None)
    assert plain_json == endpoint_zero_json
    assert plain_json["errors"] == []

    # 2. MCP: omitted reranker and configured reranker with default/0 rerank_candidates
    gw_none = notes_mcp.NotesGateway(vault, db, reranker=None)
    mcp_none = gw_none.call("notes_search", {"query": "corpus", "mode": "fts"})
    gw_zero = notes_mcp.NotesGateway(
        vault,
        db,
        reranker=HttpRerankerProvider("http://example.invalid/v1/rerank", model=EXPECTED_MODEL),
    )
    mcp_default = gw_zero.call("notes_search", {"query": "corpus", "mode": "fts"})
    mcp_explicit_zero = gw_zero.call(
        "notes_search", {"query": "corpus", "mode": "fts", "rerank_candidates": 0}
    )
    assert mcp_none["errors"] == []
    assert mcp_default["errors"] == []
    assert mcp_explicit_zero["errors"] == []
    assert mcp_none["results"] == mcp_default["results"] == mcp_explicit_zero["results"]

    # 3. NotesRetriever: default config / reranker=None / rerank_candidates=0
    default_cfg = RetrievalConfig(mode="fts")
    assert default_cfg.rerank_candidates == 0
    ret_none = NotesRetriever(index, config=RetrievalConfig(mode="fts", rerank_candidates=5))
    res_none = ret_none.search("corpus", limit=5)
    ret_zero = NotesRetriever(
        index,
        config=RetrievalConfig(mode="fts", rerank_candidates=0),
        reranker=HttpRerankerProvider("http://example.invalid/v1/rerank", model=EXPECTED_MODEL),
    )
    res_zero = ret_zero.search("corpus", limit=5)
    assert res_none.reranked is False and res_none.errors == []
    assert res_zero.reranked is False and res_zero.degraded is False and res_zero.errors == []

    # 4. Mapping tier pipeline: reranker=None or fast tier
    rows = [{"id": "n1", "text": "alpha"}, {"id": "n2", "text": "beta"}]
    assert [r["id"] for r in rerank_for_tier("balanced", "corpus", rows, None)] == ["n1", "n2"]
    tier_provider = HttpReranker("http://127.0.0.1:1/v1/rerank", model=EXPECTED_MODEL)
    assert [r["id"] for r in rerank_for_tier("fast", "corpus", rows, tier_provider)] == [
        "n1",
        "n2",
    ]
    assert calls == []


# --- MX18-10: Loopback Gate on HttpRerankerProvider & Caller Wiring ---


def test_http_reranker_provider_init_accepts_keyword_only_allow_remote() -> None:
    parameters = inspect.signature(HttpRerankerProvider.__init__).parameters
    assert "allow_remote" in parameters
    param = parameters["allow_remote"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is None

    default_provider = HttpRerankerProvider("http://127.0.0.1:1/v1/rerank", model=EXPECTED_MODEL)
    assert default_provider.allow_remote is None
    assert (
        HttpRerankerProvider(
            "http://example.invalid/v1/rerank", model=EXPECTED_MODEL, allow_remote=True
        ).allow_remote
        is True
    )
    assert (
        HttpRerankerProvider(
            "http://example.invalid/v1/rerank", model=EXPECTED_MODEL, allow_remote=False
        ).allow_remote
        is False
    )
    with pytest.raises(TypeError):
        HttpRerankerProvider(  # type: ignore[misc]
            "http://127.0.0.1:1/v1/rerank", True, model=EXPECTED_MODEL
        )


@pytest.mark.parametrize(
    "endpoint",
    ["http://example.invalid/v1/rerank", "http://192.0.2.1:9/v1/rerank"],
)
def test_provider_blocks_non_loopback_by_default_zero_calls_and_preserves_hits(
    monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    calls = _spy_blocking_open_http(monkeypatch)
    candidates = _hits()
    provider = HttpRerankerProvider(endpoint, model=EXPECTED_MODEL, retries=1)

    top2 = provider.rerank("synthetic query", candidates, top_k=2)
    assert calls == []
    assert top2 == list(candidates[:2])
    assert [(h.path, h.score, h.source, h.rank) for h in top2] == [
        ("a.md", 0.9, "fts", 1),
        ("b.md", 0.5, "vector", 2),
    ]

    top1 = provider.rerank("synthetic query", candidates, top_k=1)
    assert calls == []
    assert top1 == list(candidates[:1])
    assert [(h.path, h.score, h.source) for h in top1] == [("a.md", 0.9, "fts")]

    assert provider.rerank("synthetic query", candidates, top_k=5) == candidates
    assert provider.rerank("synthetic query", candidates, top_k=0) == []
    assert provider.rerank("synthetic query", [], top_k=2) == []
    with pytest.raises(ValueError):
        provider.rerank("synthetic query", candidates, top_k=-1)

    batched_provider = HttpRerankerProvider(endpoint, model=EXPECTED_MODEL, batch_size=2, retries=0)
    assert batched_provider.rerank("synthetic query", candidates, top_k=3) == candidates
    assert calls == []


@pytest.mark.parametrize(
    "endpoint",
    ["http://example.invalid/v1/rerank", "http://192.0.2.1:9/v1/rerank"],
)
def test_provider_explicit_allow_remote_true_permits_non_loopback(
    monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    calls = _spy_reordering_open_http(monkeypatch)
    candidates = _hits()[:2]
    provider = HttpRerankerProvider(endpoint, model=EXPECTED_MODEL, allow_remote=True, retries=0)

    ranked = provider.rerank("synthetic query", candidates, top_k=2)
    assert len(calls) == 1
    assert calls[0][0] == endpoint
    assert calls[0][1]["model"] == EXPECTED_MODEL
    assert [hit.path for hit in ranked] == ["b.md", "a.md"]
    assert ranked[0].score == 2.0
    assert ranked[0].source == "rerank:vector"


def test_provider_dynamic_env_var_allows_non_loopback_after_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _spy_reordering_open_http(monkeypatch)
    candidates = _hits()[:2]
    provider = HttpRerankerProvider(
        "http://example.invalid/v1/rerank", model=EXPECTED_MODEL, retries=0
    )

    # Unset at first call -> blocked
    blocked = provider.rerank("synthetic query", candidates, top_k=2)
    assert calls == []
    assert [(h.path, h.score, h.source) for h in blocked] == [
        ("a.md", 0.9, "fts"),
        ("b.md", 0.5, "vector"),
    ]

    # Set AFTER construction -> dynamically allowed
    monkeypatch.setenv(ALLOW_REMOTE_ENV, "1")
    allowed = provider.rerank("synthetic query", candidates, top_k=2)
    assert len(calls) == 1
    assert [hit.path for hit in allowed] == ["b.md", "a.md"]
    assert allowed[0].source == "rerank:vector"

    # Unset again -> blocked again
    monkeypatch.delenv(ALLOW_REMOTE_ENV, raising=False)
    reblocked = provider.rerank("synthetic query", candidates, top_k=2)
    assert len(calls) == 1
    assert [(h.path, h.score, h.source) for h in reblocked] == [
        ("a.md", 0.9, "fts"),
        ("b.md", 0.5, "vector"),
    ]


def test_provider_explicit_allow_remote_false_overrides_env_and_notes_retriever(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(ALLOW_REMOTE_ENV, "1")
    calls = _spy_blocking_open_http(monkeypatch)
    candidates = _hits()[:2]

    provider = HttpRerankerProvider(
        "http://example.invalid/v1/rerank",
        model=EXPECTED_MODEL,
        allow_remote=False,
        retries=0,
    )
    direct = provider.rerank("corpus", candidates, top_k=2)
    assert calls == []
    assert direct == candidates
    assert [(h.path, h.score, h.source) for h in direct] == [
        ("a.md", 0.9, "fts"),
        ("b.md", 0.5, "vector"),
    ]

    _vault, _db, index = _build_synthetic_vault(tmp_path)
    baseline = NotesRetriever(
        index, config=RetrievalConfig(mode="fts", rerank_candidates=0)
    ).search("corpus", limit=5)
    retriever = NotesRetriever(
        index,
        config=RetrievalConfig(mode="fts", rerank_candidates=5),
        reranker=provider,
        allow_remote=True,
    )
    result = retriever.search("corpus", limit=5)
    assert calls == []
    assert RERANK_WITHHELD in result.errors
    assert result.reranked is False
    assert result.degraded is True
    assert [hit.path for hit in result.hits] == [hit.path for hit in baseline.hits]

    result_env = NotesRetriever(
        index,
        config=RetrievalConfig(mode="fts", rerank_candidates=5),
        reranker=provider,
    ).search("corpus", limit=5)
    assert calls == []
    assert RERANK_WITHHELD in result_env.errors
    assert result_env.reranked is False
    assert result_env.degraded is True
    assert [hit.path for hit in result_env.hits] == [hit.path for hit in baseline.hits]


def test_provider_request_batch_defense_in_depth_raises_reranker_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _spy_blocking_open_http(monkeypatch)
    candidates = _hits()[:2]

    for endpoint in ("http://example.invalid/v1/rerank", "http://192.0.2.1:9/v1/rerank"):
        provider = HttpRerankerProvider(endpoint, model=EXPECTED_MODEL, retries=1)
        with pytest.raises(RuntimeError, match=r"^reranker_error$"):
            provider._request_batch("synthetic query", candidates)

    monkeypatch.setenv(ALLOW_REMOTE_ENV, "1")
    explicit_false = HttpRerankerProvider(
        "http://example.invalid/v1/rerank",
        model=EXPECTED_MODEL,
        allow_remote=False,
        retries=0,
    )
    with pytest.raises(RuntimeError, match=r"^reranker_error$"):
        explicit_false._request_batch("synthetic query", candidates)

    assert calls == []


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_provider_loopback_endpoints_work_by_default_without_allow_remote(
    allow_loopback: None, host: str
) -> None:
    del allow_loopback
    candidates = _hits()[:2]
    with _local_rerank_server() as server:
        port = server.server_address[1]
        provider = HttpRerankerProvider(
            f"http://{host}:{port}/v1/rerank", model=EXPECTED_MODEL, retries=0
        )
        ranked = provider.rerank("synthetic query", candidates, top_k=2)

    assert len(server.calls) == 1
    assert server.calls[0][0] == "/v1/rerank"
    assert server.calls[0][1]["model"] == EXPECTED_MODEL
    assert [hit.path for hit in ranked] == ["b.md", "a.md"]
    assert ranked[0].source == "rerank:vector"


def test_http_reranker_propagates_allow_remote_and_rerank_for_tier_logs_safely(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls = _spy_blocking_open_http(monkeypatch)

    assert (
        HttpReranker("http://example.invalid/v1/rerank", model=EXPECTED_MODEL).provider.allow_remote
        is None
    )
    assert (
        HttpReranker(
            "http://example.invalid/v1/rerank", model=EXPECTED_MODEL, allow_remote=True
        ).provider.allow_remote
        is True
    )
    assert (
        HttpReranker(
            "http://example.invalid/v1/rerank", model=EXPECTED_MODEL, allow_remote=False
        ).provider.allow_remote
        is False
    )

    adapter = HttpReranker(
        "http://secret-offhost.invalid/v1/rerank", model=EXPECTED_MODEL, retries=0
    )
    rows = [
        {"id": "n1", "text": "SECRET_DOC_ALPHA"},
        {"id": "n2", "text": "SECRET_DOC_BETA"},
    ]
    caplog.set_level(logging.WARNING)
    ordered = rerank_for_tier("balanced", "SECRET_QUERY_TOKEN", rows, adapter)

    assert calls == []
    assert [row["id"] for row in ordered] == ["n1", "n2"]
    assert ordered[0] is rows[0] and ordered[1] is rows[1]
    assert "reranker_error" in caplog.text
    assert "reranker_invalid" not in caplog.text
    assert "secret-offhost.invalid" not in caplog.text
    assert "SECRET_QUERY_TOKEN" not in caplog.text
    assert "SECRET_DOC_ALPHA" not in caplog.text
    assert "SECRET_DOC_BETA" not in caplog.text

    monkeypatch.setenv(ALLOW_REMOTE_ENV, "1")
    explicit_false = HttpReranker(
        "http://secret-offhost.invalid/v1/rerank",
        model=EXPECTED_MODEL,
        allow_remote=False,
        retries=0,
    )
    caplog.clear()
    blocked_by_false = rerank_for_tier("balanced", "SECRET_QUERY_TOKEN", rows, explicit_false)
    assert calls == []
    assert [row["id"] for row in blocked_by_false] == ["n1", "n2"]
    assert "reranker_error" in caplog.text

    monkeypatch.delenv(ALLOW_REMOTE_ENV, raising=False)
    http_calls = _spy_reordering_open_http(monkeypatch)
    explicit_true = HttpReranker(
        "http://example.invalid/v1/rerank",
        model=EXPECTED_MODEL,
        allow_remote=True,
        retries=0,
    )
    reordered = rerank_for_tier("balanced", "synthetic query", rows, explicit_true)
    assert len(http_calls) == 1
    assert [row["id"] for row in reordered] == ["n2", "n1"]


def _install_provider_init_spy(
    monkeypatch: pytest.MonkeyPatch, module: Any
) -> tuple[list[dict[str, Any]], list[HttpRerankerProvider]]:
    recorded_kwargs: list[dict[str, Any]] = []
    created_providers: list[HttpRerankerProvider] = []
    real_cls: Callable[..., HttpRerankerProvider] = HttpRerankerProvider

    def spy_cls(*args: Any, **kwargs: Any) -> HttpRerankerProvider:
        recorded_kwargs.append(dict(kwargs))
        instance = real_cls(*args, **kwargs)
        created_providers.append(instance)
        return instance

    monkeypatch.setattr(module, "HttpRerankerProvider", spy_cls)
    return recorded_kwargs, created_providers


def test_cli_notes_search_allow_remote_wiring_to_http_reranker_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from memfw import cli as memfw_cli

    _vault, db, _index = _build_synthetic_vault(tmp_path)
    recorded_kwargs, created_providers = _install_provider_init_spy(monkeypatch, memfw_cli)
    http_calls = _spy_reordering_open_http(monkeypatch)

    blocked = runner.invoke(
        app,
        [
            "notes",
            "search",
            "corpus",
            "--db",
            str(db),
            "--mode",
            "fts",
            "--rerank-endpoint",
            "http://example.invalid/v1/rerank",
            "--rerank-candidates",
            "2",
        ],
    )
    assert blocked.exit_code == 0, blocked.output
    blocked_json = json.loads(blocked.stdout)
    assert len(recorded_kwargs) == 1
    assert recorded_kwargs[0].get("allow_remote") is None
    assert created_providers[0].allow_remote is None
    assert http_calls == []
    assert RERANK_WITHHELD in blocked_json["errors"]
    assert blocked_json["degraded"] is True

    allowed = runner.invoke(
        app,
        [
            "notes",
            "search",
            "corpus",
            "--db",
            str(db),
            "--mode",
            "fts",
            "--rerank-endpoint",
            "http://example.invalid/v1/rerank",
            "--rerank-candidates",
            "2",
            "--allow-remote",
        ],
    )
    assert allowed.exit_code == 0, allowed.output
    allowed_json = json.loads(allowed.stdout)
    assert len(recorded_kwargs) == 2
    assert recorded_kwargs[1].get("allow_remote") is True
    assert created_providers[1].allow_remote is True
    assert len(http_calls) == 1
    assert allowed_json["errors"] == []
    assert allowed_json["degraded"] is False
    assert [row["path"] for row in allowed_json["results"]] == list(
        reversed([row["path"] for row in blocked_json["results"]])
    )


def test_mcp_main_allow_remote_wiring_to_http_reranker_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    vault, db, _index = _build_synthetic_vault(tmp_path)
    recorded_kwargs, _created_providers = _install_provider_init_spy(monkeypatch, notes_mcp)
    http_calls = _spy_reordering_open_http(monkeypatch)
    gateways: list[notes_mcp.NotesGateway] = []
    monkeypatch.setattr(notes_mcp, "serve", gateways.append)

    notes_mcp.main(
        [
            "--root",
            str(vault),
            "--db",
            str(db),
            "--rerank-endpoint",
            "http://example.invalid/v1/rerank",
        ]
    )
    notes_mcp.main(
        [
            "--root",
            str(vault),
            "--db",
            str(db),
            "--rerank-endpoint",
            "http://example.invalid/v1/rerank",
            "--allow-remote",
        ]
    )

    assert len(gateways) == 2
    gw_default, gw_allowed = gateways
    assert recorded_kwargs[0].get("allow_remote") is None
    assert gw_default.allow_remote is None
    assert gw_default.reranker is not None
    assert gw_default.reranker.allow_remote is None

    assert recorded_kwargs[1].get("allow_remote") is True
    assert gw_allowed.allow_remote is True
    assert gw_allowed.reranker is not None
    assert gw_allowed.reranker.allow_remote is True

    out_default = gw_default.call(
        "notes_search", {"query": "corpus", "mode": "fts", "rerank_candidates": 2}
    )
    assert http_calls == []
    assert RERANK_WITHHELD in out_default["errors"]
    assert out_default["degraded"] is True
    assert gw_default.reranker.rerank("corpus", _hits()[:2], top_k=2) == _hits()[:2]
    assert http_calls == []

    out_allowed = gw_allowed.call(
        "notes_search", {"query": "corpus", "mode": "fts", "rerank_candidates": 2}
    )
    assert len(http_calls) == 1
    assert out_allowed["errors"] == []
    assert out_allowed["degraded"] is False
    assert [row["path"] for row in out_allowed["results"]] == list(
        reversed([row["path"] for row in out_default["results"]])
    )
    direct_reordered = gw_allowed.reranker.rerank("corpus", _hits()[:2], top_k=2)
    assert len(http_calls) == 2
    assert [hit.path for hit in direct_reordered] == ["b.md", "a.md"]


def _assert_safe_tier_rerank_error(
    adapter: HttpReranker,
    calls: list[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    rows: list[dict[str, object]] = [
        {"id": "n1", "text": "SECRET_DOC_ALPHA"},
        {"id": "n2", "text": "SECRET_DOC_BETA"},
    ]
    with pytest.raises(RuntimeError, match=r"^reranker_error$"):
        adapter.rerank("SECRET_QUERY_TOKEN", rows)
    assert calls == []

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        ordered = rerank_for_tier("balanced", "SECRET_QUERY_TOKEN", rows, adapter)
    assert calls == []
    assert [row["id"] for row in ordered] == ["n1", "n2"]
    assert ordered[0] is rows[0] and ordered[1] is rows[1]
    assert "reranker_error" in caplog.text
    assert "reranker_invalid" not in caplog.text
    assert "secret-offhost.invalid" not in caplog.text
    assert "SECRET_QUERY_TOKEN" not in caplog.text
    assert "SECRET_DOC_ALPHA" not in caplog.text
    assert "SECRET_DOC_BETA" not in caplog.text


@pytest.mark.parametrize("env_value", ["0", "false", "maybe"])
def test_provider_and_tier_remain_blocked_for_non_truthy_env_values(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, env_value: str
) -> None:
    monkeypatch.setenv(ALLOW_REMOTE_ENV, env_value)
    calls = _spy_blocking_open_http(monkeypatch)
    candidates = _hits()[:2]

    provider = HttpRerankerProvider(
        "http://example.invalid/v1/rerank", model=EXPECTED_MODEL, retries=0
    )
    assert provider.rerank("synthetic query", candidates, top_k=2) == candidates
    with pytest.raises(RuntimeError, match=r"^reranker_error$"):
        provider._request_batch("synthetic query", candidates)
    assert calls == []

    adapter = HttpReranker(
        "http://secret-offhost.invalid/v1/rerank", model=EXPECTED_MODEL, retries=0
    )
    _assert_safe_tier_rerank_error(adapter, calls, caplog)


def test_notes_retriever_and_gateway_allow_remote_true_still_withhold_unopted_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _spy_blocking_open_http(monkeypatch)
    vault, db, index = _build_synthetic_vault(tmp_path)
    baseline = NotesRetriever(
        index, config=RetrievalConfig(mode="fts", rerank_candidates=0)
    ).search("corpus", limit=5)

    provider = HttpRerankerProvider("http://example.invalid/v1/rerank", model=EXPECTED_MODEL)
    assert provider.allow_remote is None

    retriever = NotesRetriever(
        index,
        config=RetrievalConfig(mode="fts", rerank_candidates=5),
        reranker=provider,
        allow_remote=True,
    )
    assert retriever.rerank_withheld is True
    assert retriever._rerank_is_withheld() is True

    result = retriever.search("corpus", limit=5)
    assert calls == []
    assert RERANK_WITHHELD in result.errors
    assert result.reranked is False
    assert result.degraded is True
    assert [hit.path for hit in result.hits] == [hit.path for hit in baseline.hits]
    assert [hit.source for hit in result.hits] == [hit.source for hit in baseline.hits]

    gateway = notes_mcp.NotesGateway(vault, db, reranker=provider, allow_remote=True)
    out = gateway.call("notes_search", {"query": "corpus", "mode": "fts", "rerank_candidates": 5})
    assert calls == []
    assert RERANK_WITHHELD in out["errors"]
    assert out["degraded"] is True
    assert [row["path"] for row in out["results"]] == [hit.path for hit in baseline.hits]
    assert [row["source"] for row in out["results"]] == [hit.source for hit in baseline.hits]


def test_notes_retriever_post_init_endpoint_or_env_gate_drift_still_withholds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _spy_blocking_open_http(monkeypatch)
    _vault, _db, index = _build_synthetic_vault(tmp_path)
    baseline = NotesRetriever(
        index, config=RetrievalConfig(mode="fts", rerank_candidates=0)
    ).search("corpus", limit=5)

    # 1. Post-init mutation of provider.endpoint from loopback to non-loopback
    endpoint_provider = HttpRerankerProvider(
        "http://127.0.0.1:8099/v1/rerank", model=EXPECTED_MODEL
    )
    endpoint_retriever = NotesRetriever(
        index,
        config=RetrievalConfig(mode="fts", rerank_candidates=5),
        reranker=endpoint_provider,
    )
    assert endpoint_retriever.rerank_withheld is False
    endpoint_provider.endpoint = "http://example.invalid/v1/rerank"
    assert endpoint_retriever._rerank_is_withheld() is True

    endpoint_result = endpoint_retriever.search("corpus", limit=5)
    assert calls == []
    assert RERANK_WITHHELD in endpoint_result.errors
    assert endpoint_result.reranked is False
    assert endpoint_result.degraded is True
    assert [hit.path for hit in endpoint_result.hits] == [hit.path for hit in baseline.hits]
    assert [hit.source for hit in endpoint_result.hits] == [hit.source for hit in baseline.hits]

    # 2. Clearing MEMFW_EMBEDDING_ALLOW_REMOTE after NotesRetriever.__init__
    monkeypatch.setenv(ALLOW_REMOTE_ENV, "1")
    env_provider = HttpRerankerProvider("http://example.invalid/v1/rerank", model=EXPECTED_MODEL)
    env_retriever = NotesRetriever(
        index,
        config=RetrievalConfig(mode="fts", rerank_candidates=5),
        reranker=env_provider,
    )
    assert env_retriever.rerank_withheld is False
    monkeypatch.delenv(ALLOW_REMOTE_ENV, raising=False)
    assert env_retriever._rerank_is_withheld() is True

    env_result = env_retriever.search("corpus", limit=5)
    assert calls == []
    assert RERANK_WITHHELD in env_result.errors
    assert env_result.reranked is False
    assert env_result.degraded is True
    assert [hit.path for hit in env_result.hits] == [hit.path for hit in baseline.hits]
    assert [hit.source for hit in env_result.hits] == [hit.source for hit in baseline.hits]


def test_http_reranker_post_init_provider_allow_remote_false_raises_and_logs_safely(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls = _spy_blocking_open_http(monkeypatch)

    adapter = HttpReranker(
        "http://secret-offhost.invalid/v1/rerank",
        model=EXPECTED_MODEL,
        allow_remote=True,
        retries=0,
    )
    adapter.provider.allow_remote = False
    _assert_safe_tier_rerank_error(adapter, calls, caplog)

    drifted_adapter = HttpReranker(
        "http://secret-offhost.invalid/v1/rerank", model=EXPECTED_MODEL, retries=0
    )
    drifted_adapter.allow_remote = True
    _assert_safe_tier_rerank_error(drifted_adapter, calls, caplog)

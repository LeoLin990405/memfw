"""rev33 HTTP rerank contract tests; local fake service and synthetic hits only."""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from memfw.notes.index import NoteHit
from memfw.notes.retrieval import HttpRerankerProvider, NotesRetriever, RetrievalConfig

_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex
_REAL_CREATE_CONNECTION = socket.create_connection
_REAL_GETADDRINFO = socket.getaddrinfo


@pytest.fixture(autouse=True)
def _allow_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket.socket, "connect", _REAL_CONNECT)
    monkeypatch.setattr(socket.socket, "connect_ex", _REAL_CONNECT_EX)
    monkeypatch.setattr(socket, "create_connection", _REAL_CREATE_CONNECTION)
    monkeypatch.setattr(socket, "getaddrinfo", _REAL_GETADDRINFO)


def _hits() -> list[NoteHit]:
    return [
        NoteHit("synthetic-a.md", "Synthetic A", "Part", "alpha document", 0.2, 1, "fts"),
        NoteHit("synthetic-b.md", "Synthetic B", "Part", "beta document", 0.1, 2, "fts"),
    ]


class _Index:
    remote_gated = False
    embedder = None

    def __init__(self, hits: list[NoteHit]) -> None:
        self._hits = hits

    def search(self, query: str, **kwargs: Any) -> list[NoteHit]:
        del query, kwargs
        return list(self._hits)


class _Service(ThreadingHTTPServer):
    mode = "tei"
    requests: list[dict[str, Any]]
    response_rows: object = None


@contextmanager
def _service(mode: str = "tei", rows: object = None) -> Iterator[_Service]:
    server = _Service(("127.0.0.1", 0), _Handler)
    server.mode = mode
    server.requests = []
    server.response_rows = rows
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class _Handler(BaseHTTPRequestHandler):
    server: _Service

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length) or b"{}")
        self.server.requests.append(payload)
        if self.server.mode == "timeout":
            time.sleep(0.2)
        if self.server.mode == "http_error" or (
            self.server.mode == "batch_error" and len(self.server.requests) == 2
        ):
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"private server detail"}')
            return
        if self.server.mode == "malformed":
            body: object = {"error": "not a rerank list"}
        elif self.server.response_rows is not None:
            body = self.server.response_rows
        elif self.server.mode in {"batch", "batch_error", "batch_ties", "jina_batch"}:
            documents = self.server.requests[-1].get("texts") or self.server.requests[-1].get(
                "documents", []
            )
            score = 1.0 if self.server.mode == "batch_ties" else None
            key = "relevance_score" if self.server.mode == "jina_batch" else "score"
            rows = [
                {"index": index, key: score if score is not None else float(index)}
                for index in range(len(documents))
            ]
            body = {"results": rows} if self.server.mode == "jina_batch" else rows
        elif self.server.mode == "jina":
            body = {
                "results": [
                    {"index": 1, "relevance_score": 2.0},
                    {"index": 0, "relevance_score": 1.0},
                ]
            }
        else:
            body = [{"index": 1, "score": 2.0}, {"index": 0, "score": 1.0}]
        raw = json.dumps(body, allow_nan=True).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


def _provider(server: _Service, *, api_format: str = "tei") -> HttpRerankerProvider:
    host, port = server.server_address
    return HttpRerankerProvider(
        f"http://{host}:{port}/rerank",
        model="synthetic-reranker",
        api_format=api_format,  # type: ignore[arg-type]
        timeout=0.05,
        retries=0,
    )


def _search(provider: HttpRerankerProvider) -> tuple[list[str], list[str]]:
    hits = _hits()
    retriever = NotesRetriever(
        _Index(hits),  # type: ignore[arg-type]
        config=RetrievalConfig(mode="fts", candidates=2, final_k=2, rerank_candidates=2),
        reranker=provider,
    )
    result = retriever.search("synthetic query")
    return [hit.path for hit in result.hits], result.errors


def test_tei_request_and_successful_real_reordering() -> None:
    with _service("tei") as server:
        provider = _provider(server)
        ranked = provider.rerank("synthetic query", _hits(), top_k=2)
        assert [hit.path for hit in ranked] == ["synthetic-b.md", "synthetic-a.md"]
        assert server.requests == [
            {"query": "synthetic query", "texts": ["alpha document", "beta document"]}
        ]
        assert "documents" not in server.requests[0]
        assert "top_n" not in server.requests[0]


def test_jina_qmd_request_remains_supported() -> None:
    with _service("jina") as server:
        provider = _provider(server, api_format="jina")
        ranked = provider.rerank("synthetic query", _hits(), top_k=2)
        assert [hit.path for hit in ranked] == ["synthetic-b.md", "synthetic-a.md"]
        assert server.requests == [
            {
                "model": "synthetic-reranker",
                "query": "synthetic query",
                "documents": ["alpha document", "beta document"],
                "top_n": 2,
            }
        ]


def test_timeout_returns_whole_original_order_and_fixed_error() -> None:
    with _service("timeout") as server:
        order, errors = _search(_provider(server))
    assert order == ["synthetic-a.md", "synthetic-b.md"]
    assert errors == ["reranker_error"]


def test_http_error_returns_original_and_does_not_leak_detail() -> None:
    with _service("http_error") as server:
        order, errors = _search(_provider(server))
    assert order == ["synthetic-a.md", "synthetic-b.md"]
    assert errors == ["reranker_error"]
    assert "private server detail" not in repr(errors)


@pytest.mark.parametrize(
    "rows",
    [
        [{"index": 0, "score": 1.0}],
        [{"index": 0, "score": 1.0}, {"index": 0, "score": 2.0}],
        [{"index": 0, "score": 1.0}, {"index": 2, "score": 2.0}],
        [{"index": 0, "score": 1.0}, {"index": 1, "score": float("nan")}],
        [{"index": 0, "score": 1.0}, {"index": 1, "score": float("inf")}],
        [{"index": 0, "score": 1.0}, {"index": True, "score": 2.0}],
        [{"index": 0, "score": 1.0}, "not-a-row"],
    ],
)
def test_invalid_ids_or_scores_return_original_and_fixed_invalid(rows: object) -> None:
    with _service("tei", rows) as server:
        order, errors = _search(_provider(server))
    assert order == ["synthetic-a.md", "synthetic-b.md"]
    assert errors == ["reranker_invalid"]


def test_malformed_response_is_invalid_not_partial_success() -> None:
    with _service("malformed") as server:
        order, errors = _search(_provider(server))
    assert order == ["synthetic-a.md", "synthetic-b.md"]
    assert errors == ["reranker_invalid"]


def test_stable_ties_keep_original_order() -> None:
    rows = [{"index": 0, "score": 1.0}, {"index": 1, "score": 1.0}]
    with _service("tei", rows) as server:
        ranked = _provider(server).rerank("synthetic query", _hits(), top_k=2)
    assert [hit.path for hit in ranked] == ["synthetic-a.md", "synthetic-b.md"]


def test_empty_candidates_do_not_call_service() -> None:
    with _service("tei") as server:
        assert _provider(server).rerank("synthetic query", [], top_k=0) == []
    assert server.requests == []


def test_default_disabled_pipeline_is_unchanged() -> None:
    hits = _hits()
    retriever = NotesRetriever(
        _Index(hits),  # type: ignore[arg-type]
        config=RetrievalConfig(mode="fts", candidates=2, final_k=2, rerank_candidates=2),
        reranker=None,
    )
    result = retriever.search("synthetic query")
    assert [hit.path for hit in result.hits] == ["synthetic-a.md", "synthetic-b.md"]
    assert result.errors == []


def test_unknown_api_format_is_rejected() -> None:
    with pytest.raises(ValueError):
        HttpRerankerProvider(
            "http://127.0.0.1:1/rerank",
            model="synthetic-reranker",
            api_format="unknown",  # type: ignore[arg-type]
        )


def _many_hits(count: int) -> list[NoteHit]:
    return [
        NoteHit(
            f"synthetic-{index}.md",
            f"Synthetic {index}",
            "Part",
            f"document {index}",
            0.0,
            index,
            "fts",
        )
        for index in range(count)
    ]


def test_batches_map_local_indices_and_sort_globally() -> None:
    with _service("batch") as server:
        provider = HttpRerankerProvider(
            f"http://127.0.0.1:{server.server_address[1]}/rerank",
            model="synthetic-reranker",
            api_format="tei",
            batch_size=2,
            retries=0,
        )
        ranked = provider.rerank("synthetic query", _many_hits(5), top_k=5)
    assert [hit.path for hit in ranked] == [
        "synthetic-1.md",
        "synthetic-3.md",
        "synthetic-0.md",
        "synthetic-2.md",
        "synthetic-4.md",
    ]
    assert [len(request["texts"]) for request in server.requests] == [2, 2, 1]
    assert all("top_n" not in request for request in server.requests)


def test_jina_batch_top_n_is_actual_batch_size() -> None:
    with _service("jina_batch") as server:
        provider = HttpRerankerProvider(
            f"http://127.0.0.1:{server.server_address[1]}/rerank",
            model="synthetic-reranker",
            api_format="jina",
            batch_size=2,
            retries=0,
        )
        ranked = provider.rerank("synthetic query", _many_hits(5), top_k=5)
    assert len(ranked) == 5
    assert [request["top_n"] for request in server.requests] == [2, 2, 1]


def test_any_failed_batch_discards_all_successful_batches() -> None:
    with _service("batch_error") as server:
        provider = HttpRerankerProvider(
            f"http://127.0.0.1:{server.server_address[1]}/rerank",
            model="synthetic-reranker",
            api_format="tei",
            batch_size=2,
            retries=0,
            timeout=0.05,
        )
        hits = _many_hits(4)
        retriever = NotesRetriever(
            _Index(hits),  # type: ignore[arg-type]
            config=RetrievalConfig(mode="fts", candidates=4, final_k=4, rerank_candidates=4),
            reranker=provider,
        )
        result = retriever.search("synthetic query")
    assert [hit.path for hit in result.hits] == [hit.path for hit in hits]
    assert result.errors == ["reranker_error"]
    assert len(server.requests) == 2


def test_cross_batch_ties_keep_whole_input_order() -> None:
    with _service("batch_ties") as server:
        provider = HttpRerankerProvider(
            f"http://127.0.0.1:{server.server_address[1]}/rerank",
            model="synthetic-reranker",
            api_format="tei",
            batch_size=2,
            retries=0,
        )
        ranked = provider.rerank("synthetic query", _many_hits(5), top_k=5)
    assert [hit.path for hit in ranked] == [hit.path for hit in _many_hits(5)]


def test_batch_size_defaults_to_twenty_and_rejects_invalid_values() -> None:
    provider = HttpRerankerProvider("http://127.0.0.1:1/rerank", model="synthetic-reranker")
    assert provider.batch_size == 20
    for value in (0, 33, True, 1.5):
        with pytest.raises(ValueError):
            HttpRerankerProvider(
                "http://127.0.0.1:1/rerank",
                model="synthetic-reranker",
                batch_size=value,  # type: ignore[arg-type]
            )


def test_cli_defaults_are_gte_tei_batch_twenty_and_disabled() -> None:
    import inspect

    from memfw.cli import notes_search

    parameters = inspect.signature(notes_search).parameters
    assert parameters["rerank_model"].default == "Alibaba-NLP/gte-multilingual-reranker-base"
    # A2.10 (rerank-default-llamacpp): no format/backend given now means llama.cpp/Jina.
    assert parameters["rerank_format"].default is None
    assert parameters["rerank_batch_size"].default == 20
    assert parameters["rerank_candidates"].default == 0
    assert parameters["rerank_endpoint"].default is None


def test_mcp_defaults_construct_gte_tei_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from memfw.notes import mcp as notes_mcp

    captured: list[object] = []
    monkeypatch.setattr(notes_mcp, "serve", captured.append)
    notes_mcp.main(
        [
            "--root",
            str(tmp_path),
            "--db",
            str(tmp_path / "synthetic.sqlite"),
            "--rerank-endpoint",
            "http://127.0.0.1:8099/rerank",
        ]
    )
    assert len(captured) == 1
    provider = captured[0].reranker  # type: ignore[attr-defined]
    assert provider.model == "Alibaba-NLP/gte-multilingual-reranker-base"
    # A2.10 (rerank-default-llamacpp): enabled without a backend means llama.cpp/Jina.
    assert provider.api_format == "jina"
    assert provider.batch_size == 20


def test_legacy_constructor_defaults_to_jina() -> None:
    provider = HttpRerankerProvider("http://127.0.0.1:1/rerank", model="synthetic-reranker")
    assert provider.api_format == "jina"


def _mapping_rows() -> list[dict[str, object]]:
    return [
        {"id": "a", "text": "alpha document"},
        {"id": "b", "text": "beta document"},
    ]


def test_public_rerank_for_tier_uses_same_http_adapter() -> None:
    from memfw.retrieval.rerank import HttpReranker, rerank_for_tier

    with _service("tei") as server:
        provider = HttpReranker(
            f"http://127.0.0.1:{server.server_address[1]}/rerank",
            model="synthetic-reranker",
            api_format="tei",
            retries=0,
        )
        ordered = rerank_for_tier("balanced", "synthetic query", _mapping_rows(), provider)
    assert [item["id"] for item in ordered] == ["b", "a"]


def test_public_rerank_for_tier_rejects_invalid_http_ids() -> None:
    from memfw.retrieval.rerank import HttpReranker, rerank_for_tier

    rows = [{"index": 0, "score": 1.0}, {"index": 0, "score": 2.0}]
    with _service("tei", rows) as server:
        provider = HttpReranker(
            f"http://127.0.0.1:{server.server_address[1]}/rerank",
            model="synthetic-reranker",
            api_format="tei",
            retries=0,
        )
        ordered = rerank_for_tier("balanced", "synthetic query", _mapping_rows(), provider)
    assert [item["id"] for item in ordered] == ["a", "b"]


def test_fast_tier_never_calls_http_adapter() -> None:
    from memfw.retrieval.rerank import HttpReranker, rerank_for_tier

    with _service("tei") as server:
        provider = HttpReranker(
            f"http://127.0.0.1:{server.server_address[1]}/rerank",
            model="synthetic-reranker",
            api_format="tei",
            retries=0,
        )
        ordered = rerank_for_tier("fast", "synthetic query", _mapping_rows(), provider)
    assert [item["id"] for item in ordered] == ["a", "b"]
    assert server.requests == []


def test_generic_offhost_requires_explicit_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    from memfw.retrieval.rerank import HttpReranker, rerank_for_tier

    calls: list[object] = []

    def fake_batch(query: str, candidates: object) -> list[tuple[float, int]]:
        del query
        calls.append(candidates)
        return [(1.0, 0)]

    blocked = HttpReranker("http://example.test/rerank", model="synthetic-reranker")
    monkeypatch.setattr(blocked.provider, "_request_batch", fake_batch)
    original = rerank_for_tier("balanced", "synthetic query", _mapping_rows(), blocked)
    assert [item["id"] for item in original] == ["a", "b"]
    assert calls == []

    allowed = HttpReranker(
        "http://example.test/rerank",
        model="synthetic-reranker",
        allow_remote=True,
    )
    monkeypatch.setattr(allowed.provider, "_request_batch", fake_batch)
    rerank_for_tier("balanced", "synthetic query", _mapping_rows(), allowed)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "rows",
    [
        [{"id": "dup", "marker": 1, "text": "a"}, {"id": "dup", "marker": 2, "text": "b"}],
        [{"marker": 1, "text": "a"}, {"marker": 2, "text": "b"}],
        [{"id": 1, "marker": 1, "text": "a"}, {"id": "1", "marker": 2, "text": "b"}],
    ],
)
def test_generic_never_substitutes_candidate_objects(rows: list[dict[str, object]]) -> None:
    from memfw.retrieval.rerank import HttpReranker, rerank_for_tier

    with _service("tei") as server:
        provider = HttpReranker(
            f"http://127.0.0.1:{server.server_address[1]}/rerank",
            model="synthetic-reranker",
            api_format="tei",
            retries=0,
        )
        ordered = rerank_for_tier("balanced", "synthetic query", rows, provider)
    assert [item["marker"] for item in ordered] == [2, 1]
    assert ordered[0] is rows[1]
    assert ordered[1] is rows[0]


def test_generic_invalid_response_logs_fixed_invalid_code(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    from memfw.retrieval.rerank import HttpReranker, rerank_for_tier

    caplog.set_level(logging.WARNING)
    rows = [{"index": 0, "score": 1.0}, {"index": 0, "score": 2.0}]
    with _service("tei", rows) as server:
        provider = HttpReranker(
            f"http://127.0.0.1:{server.server_address[1]}/rerank",
            model="synthetic-reranker",
            api_format="tei",
            retries=0,
        )
        ordered = rerank_for_tier("balanced", "synthetic query", _mapping_rows(), provider)
    assert [item["id"] for item in ordered] == ["a", "b"]
    assert "reranker_invalid" in caplog.text
    assert "reranker_error" not in caplog.text


def test_arbitrary_precision_integer_score_is_invalid_not_transport_error() -> None:
    rows = [{"index": 0, "score": 1}, {"index": 1, "score": 10**400}]
    with _service("tei", rows) as server:
        order, errors = _search(_provider(server))
    assert order == ["synthetic-a.md", "synthetic-b.md"]
    assert errors == ["reranker_invalid"]


def test_legacy_custom_reranker_partial_result_behavior_is_unchanged() -> None:
    class PartialReranker:
        name = "legacy-partial"

        def rerank(self, query: str, candidates: list[NoteHit], *, top_k: int) -> list[NoteHit]:
            del query
            return list(candidates[:1])

    hits = _hits()
    retriever = NotesRetriever(
        _Index(hits),  # type: ignore[arg-type]
        config=RetrievalConfig(mode="fts", candidates=2, final_k=2, rerank_candidates=2),
        reranker=PartialReranker(),  # type: ignore[arg-type]
    )
    result = retriever.search("synthetic query")
    assert result.reranked is True
    assert [hit.path for hit in result.hits] == ["synthetic-a.md"]
    assert result.errors == []

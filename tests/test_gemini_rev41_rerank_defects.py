"""rev=41 Task A TDD tests for rerank-http-v1 §3.1 #1 and §5.1 defects.

Black-box tests against ``contracts/rerank-http-v1.md`` §3.1 #1 (strict HTTP 200)
and §5.1 (strict integer ``1..32`` for CLI ``--rerank-batch-size`` & MCP parity).
Pure synthetic data and local ``127.0.0.1`` fake HTTP server / monkeypatched
``notes_http.open_http`` only; zero real vault, network, models, or secrets.
"""

from __future__ import annotations

import inspect
import io
import json
import logging
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal

import pytest
import typer
from typer.testing import CliRunner

from memfw.cli import app, notes_search
from memfw.notes import http as notes_http
from memfw.notes import mcp as notes_mcp
from memfw.notes.index import ALLOW_REMOTE_ENV, NoteHit, NotesIndex
from memfw.notes.retrieval import (
    HttpRerankerProvider,
    NotesRetriever,
    RerankerInvalidResponse,
    RetrievalConfig,
)
from memfw.retrieval.rerank import HttpReranker, rerank_for_tier

_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex
_REAL_CREATE_CONNECTION = socket.create_connection
_REAL_GETADDRINFO = socket.getaddrinfo
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
_LOOPBACK_ADDRS = {"127.0.0.1", "::1"}

_SECRET_QUERY = "secretquerytoken"
_SECRET_DOC_ALPHA = "secretdocalpha"
_SECRET_DOC_BETA = "secretdocbeta"
_SECRET_BODY_MARKER = "secretbodymarker"

_BACKENDS: tuple[tuple[Literal["llama.cpp", "tei"], str], ...] = (
    ("llama.cpp", "/v1/rerank"),
    ("tei", "/rerank"),
)
_NON_200_2XX_STATUSES = (201, 202, 203, 204, 206, 299)
_INVALID_CLI_BATCH_SIZES = (
    "20.0",
    "20.5",
    "1.0",
    "1e1",
    "true",
    "True",
    "false",
    "0",
    "-1",
    "+20",
    "33",
    "1_0",
    " 20",
    "20 ",
    "",
    "abc",
    "²",
    "٢",
    "२०",
    "20\n",
)

runner = CliRunner()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep remote opt-in and proxy environment variables unset for every test."""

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
    """Permit connections strictly to loopback addresses while blocking off-host sockets."""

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


class _StatusServer(ThreadingHTTPServer):
    calls: list[tuple[str, dict[str, Any]]]
    statuses: tuple[int, ...]


def _reordering_json_bytes(
    payload: dict[str, Any], *, call_seq: int = 1, marker: str = _SECRET_BODY_MARKER
) -> bytes:
    """Build valid Jina or TEI JSON scoring later batches and later indices higher."""

    base = call_seq * 1000
    if "documents" in payload:
        count = len(payload["documents"])
        body: object = {
            "results": [
                {"index": index, "relevance_score": float(base + index + 1)}
                for index in range(count)
            ],
            "meta": marker,
        }
    else:
        count = len(payload.get("texts", []))
        body = [
            {"index": index, "score": float(base + index + 1), "text": marker}
            for index in range(count)
        ]
    return json.dumps(body).encode("utf-8")


class _StatusHandler(BaseHTTPRequestHandler):
    server: _StatusServer

    def do_POST(self) -> None:  # noqa: N802 - stdlib HTTP handler API
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length) or b"{}")
        self.server.calls.append((self.path, payload))
        call_seq = len(self.server.calls)
        statuses = self.server.statuses
        status_code = statuses[min(call_seq - 1, len(statuses) - 1)]
        if status_code == 204:
            self.send_response(204)
            self.end_headers()
            return
        raw = _reordering_json_bytes(payload, call_seq=call_seq)
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@contextmanager
def _local_status_server(statuses: Sequence[int] = (200,)) -> Iterator[_StatusServer]:
    server = _StatusServer(("127.0.0.1", 0), _StatusHandler)
    server.calls = []
    server.statuses = tuple(statuses)
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.05), daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _server_url(server: _StatusServer, path: str) -> str:
    host, port = server.server_address[:2]
    return f"http://{host}:{port}{path}"


class _MinimalBytesResponse(io.BytesIO):
    """Minimal ``BytesIO`` context manager without ``.status`` or ``.getcode()``."""

    def __enter__(self) -> _MinimalBytesResponse:
        return self

    def __exit__(self, *args: object) -> bool:
        del args
        return False


class _StatusAttrResponse(_MinimalBytesResponse):
    def __init__(self, initial_bytes: bytes, status: object) -> None:
        super().__init__(initial_bytes)
        self.status = status


class _GetcodeResponse(_MinimalBytesResponse):
    def __init__(self, initial_bytes: bytes, code: object) -> None:
        super().__init__(initial_bytes)
        self._code = code

    def getcode(self) -> object:
        return self._code


class _NoReadStatusResponse:
    """Response stub asserting ``read()`` is never called and ``__exit__`` closes."""

    def __init__(self, *, status: object = None, code: object = None) -> None:
        self.status = status
        self._code = code
        self.read_called = False
        self.closed = False

    def getcode(self) -> object:
        return self._code

    def read(self, size: int = -1) -> bytes:
        del size
        self.read_called = True
        raise AssertionError("response.read() must not be called on non-200 status")

    def __enter__(self) -> _NoReadStatusResponse:
        return self

    def __exit__(self, *args: object) -> Literal[False]:
        del args
        self.closed = True
        return False


def _hits() -> list[NoteHit]:
    return [
        NoteHit(
            path="a.md",
            title="Alpha",
            heading="H1",
            content=f"{_SECRET_DOC_ALPHA} synthetic alpha",
            score=0.9,
            rank=1,
            source="fts",
            tags=["tag-a"],
            section_id=1,
            content_hash="hash-a",
        ),
        NoteHit(
            path="b.md",
            title="Beta",
            heading="H2",
            content=f"{_SECRET_DOC_BETA} synthetic beta",
            score=0.5,
            rank=2,
            source="fts",
            tags=["tag-b"],
            section_id=2,
            content_hash="hash-b",
        ),
    ]


def _mapping_rows(count: int = 2) -> list[dict[str, object]]:
    secret_docs = [_SECRET_DOC_ALPHA, _SECRET_DOC_BETA]
    rows: list[dict[str, object]] = []
    for index in range(count):
        marker = secret_docs[index] if index < len(secret_docs) else f"syntheticdoc{index}"
        rows.append({"id": f"n{index + 1}", "text": f"{marker} row{index}"})
    return rows


def _build_synthetic_vault(tmp_path: Path, count: int = 2) -> tuple[Path, Path, NotesIndex]:
    vault = tmp_path / "vault"
    vault.mkdir()
    secret_docs = [_SECRET_DOC_ALPHA, _SECRET_DOC_BETA]
    for index in range(count):
        marker = secret_docs[index] if index < len(secret_docs) else f"syntheticdoc{index}"
        (vault / f"note-{index:02d}.md").write_text(
            f"# Note {index}\n\ncorpus {_SECRET_QUERY} {marker} item{index}.\n",
            encoding="utf-8",
        )
    db = tmp_path / "notes.sqlite"
    index = NotesIndex(db)
    index.index(vault)
    return vault, db, index


def _spy_forbid_open_http(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    def forbid(request: Any, timeout: float = 0) -> Any:
        del timeout
        calls.append(request)
        raise AssertionError(f"open_http must not be called: {request.full_url}")

    monkeypatch.setattr(notes_http, "open_http", forbid)
    return calls


def _assert_no_secrets(text: str) -> None:
    for secret in (_SECRET_QUERY, _SECRET_DOC_ALPHA, _SECRET_DOC_BETA, _SECRET_BODY_MARKER):
        assert secret not in text, f"leaked {secret!r} in {text!r}"


# --- Defect 1: rerank-http-v1 §3.1 #1 (HTTP status strictly 200) ---------------


@pytest.mark.parametrize(("backend", "path"), _BACKENDS)
def test_provider_http_200_succeeds_and_reorders(
    allow_loopback: None, backend: Literal["llama.cpp", "tei"], path: str
) -> None:
    del allow_loopback
    hits = _hits()
    with _local_status_server((200,)) as server:
        provider = HttpRerankerProvider(
            _server_url(server, path), model="bge-reranker-v2-m3-Q8_0", backend=backend, retries=0
        )
        batch_scores = provider._request_batch(_SECRET_QUERY, hits)
        ranked = provider.rerank(_SECRET_QUERY, hits, top_k=2)

    assert len(server.calls) == 2
    assert all(req_path == path for req_path, _ in server.calls)
    if backend == "llama.cpp":
        assert set(server.calls[0][1]) == {"model", "query", "documents", "top_n"}
    else:
        assert set(server.calls[0][1]) == {"query", "texts"}
    assert batch_scores == [(1001.0, 0), (1002.0, 1)]
    assert [hit.path for hit in ranked] == ["b.md", "a.md"]
    assert [hit.source for hit in ranked] == ["rerank:fts", "rerank:fts"]


@pytest.mark.parametrize(("backend", "path"), _BACKENDS)
@pytest.mark.parametrize("status_code", _NON_200_2XX_STATUSES)
@pytest.mark.parametrize("retries", (0, 1))
def test_provider_non_200_2xx_raises_reranker_error(
    allow_loopback: None,
    backend: Literal["llama.cpp", "tei"],
    path: str,
    status_code: int,
    retries: int,
) -> None:
    del allow_loopback
    hits = _hits()
    with _local_status_server((status_code,)) as server:
        provider = HttpRerankerProvider(
            _server_url(server, path),
            model="bge-reranker-v2-m3-Q8_0",
            backend=backend,
            retries=retries,
        )
        with pytest.raises(RuntimeError) as batch_exc:
            provider._request_batch(_SECRET_QUERY, hits)
        with pytest.raises(RuntimeError) as rerank_exc:
            provider.rerank(_SECRET_QUERY, hits, top_k=2)

    for exc_info in (batch_exc, rerank_exc):
        assert type(exc_info.value) is RuntimeError
        assert not isinstance(exc_info.value, RerankerInvalidResponse)
        assert str(exc_info.value) == "reranker_error"
        _assert_no_secrets(repr(exc_info.value))
    assert len(server.calls) >= 2


@pytest.mark.parametrize(("backend", "path"), _BACKENDS)
def test_notes_retriever_http_200_succeeds_and_reorders(
    allow_loopback: None,
    tmp_path: Path,
    backend: Literal["llama.cpp", "tei"],
    path: str,
) -> None:
    del allow_loopback
    _vault, _db, index = _build_synthetic_vault(tmp_path, count=2)
    baseline = NotesRetriever(
        index, config=RetrievalConfig(mode="fts", candidates=2, final_k=2, rerank_candidates=0)
    ).search(f"corpus {_SECRET_QUERY}")
    with _local_status_server((200,)) as server:
        provider = HttpRerankerProvider(
            _server_url(server, path), model="bge-reranker-v2-m3-Q8_0", backend=backend, retries=0
        )
        result = NotesRetriever(
            index,
            config=RetrievalConfig(mode="fts", candidates=2, final_k=2, rerank_candidates=2),
            reranker=provider,
        ).search(f"corpus {_SECRET_QUERY}")

    assert result.reranked is True
    assert result.errors == []
    assert [hit.path for hit in result.hits] == list(reversed([hit.path for hit in baseline.hits]))


@pytest.mark.parametrize(("backend", "path"), _BACKENDS)
@pytest.mark.parametrize("status_code", _NON_200_2XX_STATUSES)
def test_notes_retriever_non_200_2xx_preserves_order_and_leaks_nothing(
    allow_loopback: None,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    backend: Literal["llama.cpp", "tei"],
    path: str,
    status_code: int,
) -> None:
    del allow_loopback
    _vault, _db, index = _build_synthetic_vault(tmp_path, count=2)
    baseline = NotesRetriever(
        index, config=RetrievalConfig(mode="fts", candidates=2, final_k=2, rerank_candidates=0)
    ).search(f"corpus {_SECRET_QUERY}")

    with caplog.at_level(logging.DEBUG):
        with _local_status_server((status_code,)) as server:
            provider = HttpRerankerProvider(
                _server_url(server, path),
                model="bge-reranker-v2-m3-Q8_0",
                backend=backend,
                retries=0,
            )
            result = NotesRetriever(
                index,
                config=RetrievalConfig(mode="fts", candidates=2, final_k=2, rerank_candidates=2),
                reranker=provider,
            ).search(f"corpus {_SECRET_QUERY}")

    assert result.reranked is False
    assert result.errors == ["reranker_error"]
    assert "reranker_invalid" not in result.errors
    assert result.hits == baseline.hits
    assert "reranker_invalid" not in caplog.text
    _assert_no_secrets(repr(result.errors))
    _assert_no_secrets(result.abstain_reason)
    _assert_no_secrets(caplog.text)


@pytest.mark.parametrize(("backend", "path"), _BACKENDS)
@pytest.mark.parametrize("fail_status", (201, 202, 204))
def test_notes_retriever_multibatch_non_200_discards_earlier_200_batch(
    allow_loopback: None,
    tmp_path: Path,
    backend: Literal["llama.cpp", "tei"],
    path: str,
    fail_status: int,
) -> None:
    del allow_loopback
    _vault, _db, index = _build_synthetic_vault(tmp_path, count=4)
    baseline = NotesRetriever(
        index, config=RetrievalConfig(mode="fts", candidates=4, final_k=4, rerank_candidates=0)
    ).search(f"corpus {_SECRET_QUERY}")

    with _local_status_server((200, fail_status)) as server:
        provider = HttpRerankerProvider(
            _server_url(server, path),
            model="bge-reranker-v2-m3-Q8_0",
            backend=backend,
            batch_size=2,
            retries=0,
        )
        result = NotesRetriever(
            index,
            config=RetrievalConfig(mode="fts", candidates=4, final_k=4, rerank_candidates=4),
            reranker=provider,
        ).search(f"corpus {_SECRET_QUERY}")

    assert len(server.calls) == 2
    assert result.reranked is False
    assert result.errors == ["reranker_error"]
    assert result.hits == baseline.hits


@pytest.mark.parametrize(("backend", "path"), _BACKENDS)
def test_http_reranker_tier_http_200_reorders_and_preserves_identity(
    allow_loopback: None,
    caplog: pytest.LogCaptureFixture,
    backend: Literal["llama.cpp", "tei"],
    path: str,
) -> None:
    del allow_loopback
    rows = _mapping_rows()
    with caplog.at_level(logging.DEBUG):
        with _local_status_server((200,)) as server:
            adapter = HttpReranker(
                _server_url(server, path),
                model="bge-reranker-v2-m3-Q8_0",
                backend=backend,
                retries=0,
            )
            ordered = rerank_for_tier("balanced", _SECRET_QUERY, rows, adapter)

    assert len(ordered) == 2
    assert ordered[0] is rows[1]
    assert ordered[1] is rows[0]
    assert "reranker_error" not in caplog.text
    assert "reranker_invalid" not in caplog.text


@pytest.mark.parametrize(("backend", "path"), _BACKENDS)
@pytest.mark.parametrize("status_code", _NON_200_2XX_STATUSES)
def test_http_reranker_tier_non_200_2xx_logs_only_reranker_error_and_keeps_identity(
    allow_loopback: None,
    caplog: pytest.LogCaptureFixture,
    backend: Literal["llama.cpp", "tei"],
    path: str,
    status_code: int,
) -> None:
    del allow_loopback
    rows = _mapping_rows()
    with caplog.at_level(logging.DEBUG):
        with _local_status_server((status_code,)) as server:
            adapter = HttpReranker(
                _server_url(server, path),
                model="bge-reranker-v2-m3-Q8_0",
                backend=backend,
                retries=0,
            )
            ordered = rerank_for_tier("balanced", _SECRET_QUERY, rows, adapter)

    assert len(ordered) == len(rows)
    assert all(actual is expected for actual, expected in zip(ordered, rows, strict=True))
    assert "reranker_error" in caplog.text
    assert "reranker_invalid" not in caplog.text
    _assert_no_secrets(caplog.text)


@pytest.mark.parametrize(("backend", "path"), _BACKENDS)
@pytest.mark.parametrize("mode", ("no_status", "status_200", "getcode_200"))
def test_open_http_compat_guard_succeeds_without_status_or_on_200(
    monkeypatch: pytest.MonkeyPatch,
    backend: Literal["llama.cpp", "tei"],
    path: str,
    mode: str,
) -> None:
    def fake_open_http(request: Any, timeout: float = 0) -> _MinimalBytesResponse:
        del timeout
        payload = json.loads(request.data.decode("utf-8"))
        raw = _reordering_json_bytes(payload)
        if mode == "status_200":
            return _StatusAttrResponse(raw, status=200)
        if mode == "getcode_200":
            return _GetcodeResponse(raw, code=200)
        return _MinimalBytesResponse(raw)

    monkeypatch.setattr(notes_http, "open_http", fake_open_http)
    provider = HttpRerankerProvider(
        f"http://127.0.0.1:8099{path}",
        model="bge-reranker-v2-m3-Q8_0",
        backend=backend,
        retries=0,
    )
    ranked = provider.rerank("synthetic query", _hits(), top_k=2)
    assert [hit.path for hit in ranked] == ["b.md", "a.md"]


@pytest.mark.parametrize(("backend", "path"), _BACKENDS)
@pytest.mark.parametrize(
    ("attr_kind", "status_code"),
    (("status", 201), ("getcode", 202), ("status", 204), ("getcode", 299)),
)
def test_open_http_compat_guard_rejects_non_200_status_or_getcode(
    monkeypatch: pytest.MonkeyPatch,
    backend: Literal["llama.cpp", "tei"],
    path: str,
    attr_kind: str,
    status_code: int,
) -> None:
    def fake_open_http(request: Any, timeout: float = 0) -> _MinimalBytesResponse:
        del timeout
        payload = json.loads(request.data.decode("utf-8"))
        raw = _reordering_json_bytes(payload)
        if attr_kind == "status":
            return _StatusAttrResponse(raw, status=status_code)
        return _GetcodeResponse(raw, code=status_code)

    monkeypatch.setattr(notes_http, "open_http", fake_open_http)
    provider = HttpRerankerProvider(
        f"http://127.0.0.1:8099{path}",
        model="bge-reranker-v2-m3-Q8_0",
        backend=backend,
        retries=0,
    )
    with pytest.raises(RuntimeError) as exc_info:
        provider.rerank("synthetic query", _hits(), top_k=2)
    assert type(exc_info.value) is RuntimeError
    assert not isinstance(exc_info.value, RerankerInvalidResponse)
    assert str(exc_info.value) == "reranker_error"


@pytest.mark.parametrize(("backend", "path"), _BACKENDS)
@pytest.mark.parametrize("fail_status", (201, 202, 203, 204, 206))
def test_http_reranker_tier_multibatch_non_200_discards_earlier_200_batch(
    allow_loopback: None,
    caplog: pytest.LogCaptureFixture,
    backend: Literal["llama.cpp", "tei"],
    path: str,
    fail_status: int,
) -> None:
    del allow_loopback
    rows = _mapping_rows(4)
    with caplog.at_level(logging.DEBUG):
        with _local_status_server((200, fail_status)) as server:
            adapter = HttpReranker(
                _server_url(server, path),
                model="bge-reranker-v2-m3-Q8_0",
                backend=backend,
                batch_size=2,
                retries=0,
            )
            ordered = rerank_for_tier("balanced", _SECRET_QUERY, rows, adapter)

    assert len(server.calls) == 2
    assert len(ordered) == len(rows)
    assert all(actual is expected for actual, expected in zip(ordered, rows, strict=True))
    assert "reranker_error" in caplog.text
    assert "reranker_invalid" not in caplog.text
    _assert_no_secrets(caplog.text)


@pytest.mark.parametrize(("backend", "path"), _BACKENDS)
def test_http_reranker_multibatch_non_200_raises_reranker_error(
    allow_loopback: None, backend: Literal["llama.cpp", "tei"], path: str
) -> None:
    del allow_loopback
    rows = _mapping_rows(4)
    with _local_status_server((200, 201)) as server:
        adapter = HttpReranker(
            _server_url(server, path),
            model="bge-reranker-v2-m3-Q8_0",
            backend=backend,
            batch_size=2,
            retries=0,
        )
        with pytest.raises(RuntimeError) as exc_info:
            adapter.rerank(_SECRET_QUERY, rows)

    assert len(server.calls) == 2
    assert type(exc_info.value) is RuntimeError
    assert not isinstance(exc_info.value, RerankerInvalidResponse)
    assert str(exc_info.value) == "reranker_error"
    _assert_no_secrets(repr(exc_info.value))


@pytest.mark.parametrize(("backend", "path"), _BACKENDS)
@pytest.mark.parametrize(
    ("attr_kind", "status_value"),
    (
        ("status", 201),
        ("status", 202),
        ("status", 203),
        ("status", 204),
        ("status", 206),
        ("status", 299),
        ("status", 200.0),
        ("status", True),
        ("status", False),
        ("getcode", 203),
        ("getcode", 206),
        ("getcode", 200.0),
        ("getcode", True),
    ),
)
def test_open_http_compat_guard_rejects_non_200_without_calling_read(
    monkeypatch: pytest.MonkeyPatch,
    backend: Literal["llama.cpp", "tei"],
    path: str,
    attr_kind: str,
    status_value: object,
) -> None:
    responses: list[_NoReadStatusResponse] = []

    def fake_open_http(request: Any, timeout: float = 0) -> _NoReadStatusResponse:
        del request, timeout
        resp = (
            _NoReadStatusResponse(status=status_value)
            if attr_kind == "status"
            else _NoReadStatusResponse(status=None, code=status_value)
        )
        responses.append(resp)
        return resp

    monkeypatch.setattr(notes_http, "open_http", fake_open_http)
    provider = HttpRerankerProvider(
        f"http://127.0.0.1:8099{path}",
        model="bge-reranker-v2-m3-Q8_0",
        backend=backend,
        retries=0,
    )
    with pytest.raises(RuntimeError) as exc_info:
        provider.rerank("synthetic query", _hits(), top_k=2)
    assert type(exc_info.value) is RuntimeError
    assert not isinstance(exc_info.value, RerankerInvalidResponse)
    assert str(exc_info.value) == "reranker_error"
    assert len(responses) == 1
    assert responses[0].read_called is False
    assert responses[0].closed is True


# --- Defect 2: rerank-http-v1 §5.1 (CLI --rerank-batch-size strict 1..32) ------


def test_cli_notes_search_rerank_batch_size_default_is_strict_int_20() -> None:
    default = inspect.signature(notes_search).parameters["rerank_batch_size"].default
    assert default == 20
    assert isinstance(default, int)
    assert not isinstance(default, bool)


@pytest.mark.parametrize(
    ("batch_arg", "expected_batches"),
    [
        ("1", [1, 1]),
        ("20", [2]),
        ("32", [2]),
        (None, [2]),
    ],
)
def test_cli_notes_search_accepts_valid_rerank_batch_sizes(
    allow_loopback: None,
    tmp_path: Path,
    batch_arg: str | None,
    expected_batches: list[int],
) -> None:
    del allow_loopback
    _vault, db, _index = _build_synthetic_vault(tmp_path, count=2)
    plain = runner.invoke(app, ["notes", "search", "corpus", "--db", str(db), "--mode", "fts"])
    assert plain.exit_code == 0, plain.output
    plain_paths = [row["path"] for row in json.loads(plain.stdout)["results"]]

    with _local_status_server((200,)) as server:
        args = [
            "notes",
            "search",
            "corpus",
            "--db",
            str(db),
            "--mode",
            "fts",
            "--rerank-endpoint",
            _server_url(server, "/v1/rerank"),
            "--rerank-candidates",
            "2",
        ]
        if batch_arg is not None:
            args.extend(["--rerank-batch-size", batch_arg])
        result = runner.invoke(app, args)

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["errors"] == []
    assert [len(payload["documents"]) for _path, payload in server.calls] == expected_batches
    assert [row["path"] for row in data["results"]] == list(reversed(plain_paths))


def test_cli_notes_search_omitted_batch_size_batches_at_20(
    allow_loopback: None, tmp_path: Path
) -> None:
    del allow_loopback
    _vault, db, _index = _build_synthetic_vault(tmp_path, count=21)
    plain = runner.invoke(
        app, ["notes", "search", "corpus", "--db", str(db), "--mode", "fts", "--limit", "21"]
    )
    assert plain.exit_code == 0, plain.output
    plain_paths = [row["path"] for row in json.loads(plain.stdout)["results"]]
    assert len(plain_paths) == 21

    with _local_status_server((200,)) as server:
        result = runner.invoke(
            app,
            [
                "notes",
                "search",
                "corpus",
                "--db",
                str(db),
                "--mode",
                "fts",
                "--limit",
                "21",
                "--rerank-endpoint",
                _server_url(server, "/v1/rerank"),
                "--rerank-candidates",
                "21",
            ],
        )

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["errors"] == []
    assert [len(payload["documents"]) for _path, payload in server.calls] == [20, 1]
    assert [row["path"] for row in data["results"]] == list(reversed(plain_paths))


@pytest.mark.parametrize("raw_value", _INVALID_CLI_BATCH_SIZES)
def test_cli_notes_search_rejects_invalid_rerank_batch_size_with_endpoint(
    allow_loopback: None, tmp_path: Path, raw_value: str
) -> None:
    del allow_loopback
    _vault, db, _index = _build_synthetic_vault(tmp_path, count=2)
    with _local_status_server((200,)) as server:
        result = runner.invoke(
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
                _server_url(server, "/v1/rerank"),
                "--rerank-candidates",
                "5",
                "--rerank-batch-size",
                raw_value,
            ],
        )

    assert result.exit_code == 2, f"{raw_value!r}: {result.output}"
    assert "No such option" not in result.output, result.output
    assert not isinstance(result.exception, ValueError), repr(result.exception)
    assert server.calls == []


@pytest.mark.parametrize("raw_value", _INVALID_CLI_BATCH_SIZES)
def test_cli_notes_search_rejects_invalid_rerank_batch_size_without_endpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_value: str
) -> None:
    calls = _spy_forbid_open_http(monkeypatch)
    _vault, db, _index = _build_synthetic_vault(tmp_path, count=2)
    result = runner.invoke(
        app,
        [
            "notes",
            "search",
            "corpus",
            "--db",
            str(db),
            "--mode",
            "fts",
            "--rerank-batch-size",
            raw_value,
        ],
    )

    assert result.exit_code == 2, f"{raw_value!r}: {result.output}"
    assert "No such option" not in result.output, result.output
    assert not isinstance(result.exception, ValueError), repr(result.exception)
    assert calls == []


@pytest.mark.parametrize(
    "bad_batch_size",
    (0, -1, 33, True, False, 20.0, "20.0", "+20", "1_0", " 20", "٢", "२०"),
)
@pytest.mark.parametrize("with_endpoint", (False, True))
def test_direct_notes_search_call_rejects_invalid_rerank_batch_size(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    bad_batch_size: object,
    with_endpoint: bool,
) -> None:
    calls = _spy_forbid_open_http(monkeypatch)
    _vault, db, _index = _build_synthetic_vault(tmp_path, count=2)
    endpoint = "http://127.0.0.1:8099/v1/rerank" if with_endpoint else None
    with pytest.raises(typer.BadParameter) as exc_info:
        notes_search(
            "corpus",
            db=db,
            mode="fts",
            rerank_endpoint=endpoint,
            rerank_batch_size=bad_batch_size,  # type: ignore[arg-type]
        )
    assert "batch_size must be an integer within [1, 32]" in str(exc_info.value)
    assert calls == []


def test_cli_subprocess_rejects_float_rerank_batch_size(tmp_path: Path) -> None:
    memfw_bin = Path(sys.executable).with_name("memfw")
    assert memfw_bin.is_file(), f"missing console script {memfw_bin}"
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "http_proxy",
            "https_proxy",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "all_proxy",
            "no_proxy",
            "NO_PROXY",
            ALLOW_REMOTE_ENV,
        }
    }
    env["HOME"] = str(tmp_path)
    env["XDG_CONFIG_HOME"] = str(tmp_path)
    env["XDG_DATA_HOME"] = str(tmp_path)
    env["XDG_CACHE_HOME"] = str(tmp_path)
    env["COLUMNS"] = "200"
    env["NO_COLOR"] = "1"
    env["_TYPER_FORCE_DISABLE_TERMINAL"] = "1"
    proc = subprocess.run(
        [str(memfw_bin), "notes", "search", "q", "--rerank-batch-size", "20.0"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    combined = " ".join((proc.stdout + proc.stderr).split())
    assert "No such option" not in combined
    assert "--rerank-batch-size" in combined
    assert "batch_size must be an integer within [1, 32]" in combined


@pytest.mark.parametrize("raw_value", ("1", "20", "32"))
@pytest.mark.parametrize("with_endpoint", (False, True))
def test_mcp_main_accepts_valid_rerank_batch_sizes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_value: str, with_endpoint: bool
) -> None:
    captured: list[notes_mcp.NotesGateway] = []
    monkeypatch.setattr(notes_mcp, "serve", captured.append)

    argv = [
        "--root",
        str(tmp_path),
        "--db",
        str(tmp_path / "s.sqlite"),
        "--rerank-batch-size",
        raw_value,
    ]
    if with_endpoint:
        argv.extend(["--rerank-endpoint", "http://127.0.0.1:8099/v1/rerank"])
    notes_mcp.main(argv)

    assert len(captured) == 1
    if with_endpoint:
        assert captured[0].reranker is not None
        assert captured[0].reranker.batch_size == int(raw_value)
    else:
        assert captured[0].reranker is None


@pytest.mark.parametrize("raw_value", _INVALID_CLI_BATCH_SIZES)
@pytest.mark.parametrize("with_endpoint", (False, True))
def test_mcp_main_rejects_invalid_rerank_batch_sizes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    raw_value: str,
    with_endpoint: bool,
) -> None:
    calls = _spy_forbid_open_http(monkeypatch)
    serve_calls: list[object] = []
    monkeypatch.setattr(notes_mcp, "serve", serve_calls.append)

    argv = [
        "--root",
        str(tmp_path),
        "--db",
        str(tmp_path / "s.sqlite"),
        "--rerank-batch-size",
        raw_value,
    ]
    if with_endpoint:
        argv.extend(["--rerank-endpoint", "http://127.0.0.1:8099/v1/rerank"])

    with pytest.raises(SystemExit) as exc_info:
        notes_mcp.main(argv)

    err = capsys.readouterr().err
    assert exc_info.value.code == 2
    assert "unrecognized arguments" not in err
    assert "batch_size must be an integer within [1, 32]" in err
    assert serve_calls == []
    assert calls == []

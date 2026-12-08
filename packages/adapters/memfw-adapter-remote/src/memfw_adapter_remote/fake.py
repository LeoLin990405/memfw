"""Loopback-only HTTP/1.1 test fake servers for ``memfw-http/3`` and ``qmd-http``.

Standard library only; zero non-stdlib imports. Both servers bind ``127.0.0.1:0``
exclusively with ``HTTP/1.1`` persistent keep-alive connections and daemon
worker threads so test teardown never stalls on idle sockets or aborted streams.
"""

from __future__ import annotations

import hmac
import json
import math
import re
import ssl
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

__all__ = [
    "CONTRACT",
    "MCP_PROTOCOL_VERSION",
    "FakeMemfwHttp",
    "FakeQmdMcp",
]

CONTRACT = "memfw-http/3"
CONTRACTS = ("memfw-http/2", "memfw-http/3")
MCP_PROTOCOL_VERSION = "2025-06-18"

_WORD_RE = re.compile(r"\w+")
_WRITE_CHUNK_BYTES = 64 * 1024

ResultsFn = Callable[[dict[str, Any]], list[dict[str, Any]]]
QmdResultsFn = Callable[[Mapping[str, Any]], list[dict[str, Any]]]


class _BadRequestError(ValueError):
    """Malformed HTTP request body or search vector payload."""


class _QuietHTTPServer(ThreadingHTTPServer):
    """Loopback ``ThreadingHTTPServer`` with daemon threads and silent teardown."""

    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Watchdog socket cuts, TLS handshake rejections, and oversize aborts
        # close connections mid-flight; keep test stderr clean.
        del request, client_address


def _same_secret(left: str, right: str) -> bool:
    return bool(left) and bool(right) and hmac.compare_digest(
        left.encode("utf-8", "surrogateescape"),
        right.encode("utf-8", "surrogateescape"),
    )


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right):
        raise _BadRequestError("vector dimension mismatch")
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    norm_left = math.sqrt(sum(a * a for a in left))
    norm_right = math.sqrt(sum(b * b for b in right))
    denom = norm_left * norm_right
    return dot / denom if denom else 0.0


def _read_chunked_body(handler: BaseHTTPRequestHandler) -> bytes:
    chunks: list[bytes] = []
    while True:
        line = handler.rfile.readline()
        if not line:
            raise _BadRequestError("incomplete chunked request body")
        size_token = line.split(b";", 1)[0].strip()
        try:
            size = int(size_token, 16)
        except ValueError as exc:
            raise _BadRequestError("invalid chunked request size") from exc
        if size < 0:
            raise _BadRequestError("negative chunked request size")
        if size == 0:
            while True:
                trailer = handler.rfile.readline()
                if not trailer or trailer in (b"\r\n", b"\n"):
                    break
            break
        data = handler.rfile.read(size)
        if len(data) != size:
            raise _BadRequestError("incomplete chunked request data")
        chunks.append(data)
        crlf = handler.rfile.read(2)
        if crlf not in (b"\r\n", b"\n"):
            # Accept LF-only if readline consumed 1 byte; otherwise malformed.
            if not crlf.startswith(b"\n"):
                raise _BadRequestError("malformed chunk terminator")
    return b"".join(chunks)


def _read_request_body(handler: BaseHTTPRequestHandler) -> bytes:
    transfer = handler.headers.get("Transfer-Encoding", "")
    if "chunked" in transfer.lower():
        return _read_chunked_body(handler)
    raw_length = handler.headers.get("Content-Length")
    if raw_length is None:
        return b""
    try:
        length = int(raw_length)
    except ValueError as exc:
        raise _BadRequestError("invalid Content-Length") from exc
    if length < 0:
        raise _BadRequestError("negative Content-Length")
    return handler.rfile.read(length) if length else b""


def _parse_json_body(raw: bytes) -> Any:
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _BadRequestError("invalid JSON body") from exc


def _send_bytes(
    handler: BaseHTTPRequestHandler,
    status: int,
    data: bytes,
    *,
    content_type: str,
    headers: Mapping[str, str] | None = None,
    close_connection: bool = False,
) -> None:
    try:
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            handler.send_header(name, value)
        if close_connection:
            handler.send_header("Connection", "close")
            handler.close_connection = True
        handler.end_headers()
        if data:
            handler.wfile.write(data)
        handler.wfile.flush()
    except OSError:
        handler.close_connection = True


def _send_json(
    handler: BaseHTTPRequestHandler,
    status: int,
    payload: Any,
    *,
    headers: Mapping[str, str] | None = None,
    close_connection: bool = False,
) -> None:
    data = json.dumps(payload).encode("utf-8")
    _send_bytes(
        handler,
        status,
        data,
        content_type="application/json; charset=utf-8",
        headers=headers,
        close_connection=close_connection,
    )


def _send_redirect(
    handler: BaseHTTPRequestHandler,
    status: int,
    location: str,
    *,
    headers: Mapping[str, str] | None = None,
) -> None:
    merged = {"Location": location, **(dict(headers) if headers else {})}
    _send_bytes(
        handler,
        status,
        b"",
        content_type="text/plain; charset=utf-8",
        headers=merged,
        close_connection=True,
    )


def _send_oversize(
    handler: BaseHTTPRequestHandler,
    data: bytes,
    *,
    content_type: str,
    chunked: bool = False,
    headers: Mapping[str, str] | None = None,
) -> None:
    handler.close_connection = True
    try:
        handler.send_response(200)
        handler.send_header("Content-Type", content_type)
        for name, value in (headers or {}).items():
            handler.send_header(name, value)
        if chunked:
            handler.send_header("Transfer-Encoding", "chunked")
        else:
            handler.send_header("Content-Length", str(len(data)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        for offset in range(0, len(data), _WRITE_CHUNK_BYTES):
            chunk = data[offset : offset + _WRITE_CHUNK_BYTES]
            if chunked:
                handler.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
            else:
                handler.wfile.write(chunk)
            handler.wfile.flush()
        if chunked:
            handler.wfile.write(b"0\r\n\r\n")
            handler.wfile.flush()
    except OSError:
        pass


def _build_oversize_memfw_json(target_bytes: int, *, mode: str) -> bytes:
    template: dict[str, Any] = {
        "contract": CONTRACT,
        "mode": mode,
        "degraded": False,
        "errors": [],
        "results": [],
        "padding": "",
    }
    base = json.dumps(template).encode("utf-8")
    if target_bytes > len(base):
        template["padding"] = "a" * (target_bytes - len(base))
        return json.dumps(template).encode("utf-8")
    return base


def _build_oversize_mcp_payload(target_bytes: int, req_id: Any, *, event_stream: bool) -> bytes:
    template: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "content": [{"type": "text", "text": ""}],
            "structuredContent": {"results": []},
        },
    }

    def encode_frame(obj: Mapping[str, Any]) -> bytes:
        raw = json.dumps(obj)
        if event_stream:
            return f"event: message\ndata: {raw}\n\n".encode()
        return raw.encode()

    base = encode_frame(template)
    if target_bytes > len(base):
        template["result"]["content"][0]["text"] = "a" * (target_bytes - len(base))
        return encode_frame(template)
    return base


class _LoopbackServerBase:
    """Shared lifecycle management for loopback-only ``ThreadingHTTPServer`` fakes."""

    def __init__(self, *, ssl_context: ssl.SSLContext | None = None) -> None:
        self.ssl_context = ssl_context
        self.connections_opened = 0
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._server: _QuietHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("fake server is not running; enter context manager or call start()")
        return int(self._server.server_address[1])

    def _start_handler(self, handler_cls: type[BaseHTTPRequestHandler]) -> None:
        if self._server is not None:
            return
        server = _QuietHTTPServer(("127.0.0.1", 0), handler_cls)
        if self.ssl_context is not None:
            server.socket = self.ssl_context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self._server = server
        self._thread = thread
        thread.start()

    def close(self) -> None:
        server, thread = self._server, self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)


class FakeMemfwHttp(_LoopbackServerBase):
    """Loopback-only HTTP/1.1 keep-alive fake for ``memfw-http/3`` with Tier B extensions."""

    def __init__(
        self,
        *,
        embedder: Mapping[str, Any] | None = None,
        authority_head: str | None = None,
        projection_version: str | None = None,
        collection: str | None = None,
        top_level_collection: str | None = None,
        index_present: bool = True,
        related_index_present: bool = False,
        contracts: Sequence[str] = CONTRACTS,
        modes: Sequence[str] = ("fts", "semantic"),
        endpoints: Sequence[str] = ("/health", "/search"),
        records: Sequence[Mapping[str, Any]] | None = None,
        results_fn: ResultsFn | None = None,
        require_token: str | None = None,
        ssl_context: ssl.SSLContext | None = None,
        delay_seconds: float = 0.0,
        status_override: int | None = None,
        redirect_to: str | None = None,
        redirect_status: int = 302,
        oversize_bytes: int | None = None,
        oversize_chunked: bool = False,
        omit_embedder_in_health: bool = False,
        omit_embedder_in_search: bool = False,
        search_embedder_override: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(ssl_context=ssl_context)
        self.embedder: dict[str, Any] | None = dict(embedder) if embedder is not None else None
        self.authority_head = authority_head
        self.projection_version = projection_version
        self.collection = collection if collection is not None else top_level_collection
        self.index_present = index_present
        self.related_index_present = related_index_present
        self.contracts = list(contracts)
        self.modes = list(modes)
        self.endpoints = list(endpoints)
        self.records: list[dict[str, Any]] = [dict(record) for record in (records or ())]
        self.results_fn = results_fn
        self.require_token = require_token
        self.delay_seconds = float(delay_seconds)
        self.status_override = status_override
        self.redirect_to = redirect_to
        self.redirect_status = redirect_status
        self.oversize_bytes = oversize_bytes
        self.oversize_chunked = oversize_chunked
        self.omit_embedder_in_health = omit_embedder_in_health
        self.omit_embedder_in_search = omit_embedder_in_search
        self.search_embedder_override: dict[str, Any] | None = (
            dict(search_embedder_override) if search_embedder_override is not None else None
        )

    @property
    def url(self) -> str:
        scheme = "https" if self.ssl_context is not None else "http"
        return f"{scheme}://127.0.0.1:{self.port}"

    def add_record(
        self,
        memory_id: str,
        vector: Sequence[float] | None = None,
        *,
        tenant: str = "",
        privacy: str | None = None,
        collection: str | None = None,
        **extra: Any,
    ) -> None:
        """Append a synthetic record for ``POST /search`` cosine or lexical lookup."""

        record: dict[str, Any] = {"id": memory_id, "tenant": tenant, **extra}
        if vector is not None:
            record["vector"] = [float(value) for value in vector]
        if privacy is not None:
            record["privacy"] = privacy
        if collection is not None:
            record["collection"] = collection
        with self._lock:
            self.records.append(record)

    def start(self) -> FakeMemfwHttp:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                del format, args

            def setup(self) -> None:
                super().setup()
                with fake._lock:
                    fake.connections_opened += 1

            def _record(
                self,
                method: str,
                path: str,
                query: str,
                body: Any,
            ) -> None:
                headers = {key.lower(): value for key, value in self.headers.items()}
                with fake._lock:
                    fake.requests.append(
                        {
                            "method": method,
                            "path": path,
                            "query": query,
                            "headers": headers,
                            "body": body,
                        }
                    )

            def _send_error_json(self, status: int, code: str, message: str) -> None:
                _send_json(
                    self,
                    status,
                    {"contract": CONTRACT, "error": {"code": code, "message": message}},
                    headers={"MemFW-Contract": CONTRACT},
                )

            def do_GET(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                self._record("GET", parts.path, parts.query, None)
                if fake.delay_seconds > 0:
                    time.sleep(fake.delay_seconds)
                if fake.redirect_to is not None:
                    status = (
                        fake.status_override
                        if fake.status_override is not None and 300 <= fake.status_override < 400
                        else fake.redirect_status
                    )
                    _send_redirect(self, status, fake.redirect_to)
                    return
                if fake.status_override is not None:
                    self._send_error_json(fake.status_override, "err", "status override")
                    return
                if parts.path != "/health":
                    self._send_error_json(404, "not_found", "not found")
                    return
                _send_json(
                    self,
                    200,
                    fake._health_payload(),
                    headers={
                        "MemFW-Contract": CONTRACT,
                        "MemFW-Contracts": ", ".join(fake.contracts),
                    },
                )

            def do_POST(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                try:
                    raw = _read_request_body(self)
                    body = _parse_json_body(raw)
                except _BadRequestError as exc:
                    self._record("POST", parts.path, parts.query, None)
                    self._send_error_json(400, "bad_request", str(exc))
                    return
                if not isinstance(body, dict):
                    self._record("POST", parts.path, parts.query, body)
                    self._send_error_json(400, "bad_request", "request body must be a JSON object")
                    return
                self._record("POST", parts.path, parts.query, body)

                if fake.delay_seconds > 0:
                    time.sleep(fake.delay_seconds)
                if fake.redirect_to is not None:
                    status = (
                        fake.status_override
                        if fake.status_override is not None and 300 <= fake.status_override < 400
                        else fake.redirect_status
                    )
                    _send_redirect(self, status, fake.redirect_to)
                    return
                if fake.status_override is not None:
                    self._send_error_json(fake.status_override, "err", "status override")
                    return
                if fake.require_token is not None:
                    token = self.headers.get("X-Memfw-Token", "")
                    if not _same_secret(token, fake.require_token):
                        self._send_error_json(401, "unauthorized", "missing or invalid credential")
                        return
                if parts.path != "/search":
                    self._send_error_json(404, "not_found", "not found")
                    return
                if fake.oversize_bytes is not None and fake.oversize_bytes > 0:
                    mode = str(body.get("mode") or "semantic")
                    data = _build_oversize_memfw_json(fake.oversize_bytes, mode=mode)
                    _send_oversize(
                        self,
                        data,
                        content_type="application/json; charset=utf-8",
                        chunked=fake.oversize_chunked,
                        headers={"MemFW-Contract": CONTRACT},
                    )
                    return
                try:
                    payload = fake._search_payload(body)
                except _BadRequestError as exc:
                    self._send_error_json(400, "bad_request", str(exc))
                    return
                _send_json(
                    self,
                    200,
                    payload,
                    headers={"MemFW-Contract": CONTRACT},
                )

            def _unsupported_method(self) -> None:
                parts = urlsplit(self.path)
                self._record(self.command, parts.path, parts.query, None)
                self._send_error_json(404, "not_found", "not found")

            def do_HEAD(self) -> None:  # noqa: N802
                self._unsupported_method()

            def do_PUT(self) -> None:  # noqa: N802
                self._unsupported_method()

            def do_DELETE(self) -> None:  # noqa: N802
                self._unsupported_method()

        self._start_handler(Handler)
        return self

    def __enter__(self) -> FakeMemfwHttp:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _health_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": True,
            "service": "memfw",
            "contract": CONTRACT,
            "index_present": self.index_present,
            "related_index_present": self.related_index_present,
            "contracts": list(self.contracts),
            "modes": list(self.modes),
            "endpoints": list(self.endpoints),
        }
        if not self.omit_embedder_in_health and self.embedder is not None:
            payload["embedder"] = dict(self.embedder)
        if self.authority_head is not None:
            payload["authority_head"] = self.authority_head
        if self.projection_version is not None:
            payload["projection_version"] = self.projection_version
        if self.collection is not None:
            payload["collection"] = self.collection
        return payload

    def _search_payload(self, body: dict[str, Any]) -> dict[str, Any]:
        if self.results_fn is not None:
            results = [dict(row) for row in self.results_fn(body)]
        else:
            results = self._search_records(body)
        default_mode = (
            "semantic" if ("query_vector" in body or self.embedder is not None) else "fts"
        )
        payload: dict[str, Any] = {
            "contract": CONTRACT,
            "mode": str(body.get("mode") or default_mode),
            "degraded": False,
            "errors": [],
            "results": results,
        }
        if not self.omit_embedder_in_search:
            emb = (
                self.search_embedder_override
                if self.search_embedder_override is not None
                else self.embedder
            )
            if emb is not None:
                payload["embedder"] = dict(emb)
        if self.authority_head is not None:
            payload["authority_head"] = self.authority_head
        if self.projection_version is not None:
            payload["projection_version"] = self.projection_version
        if self.collection is not None:
            payload["collection"] = self.collection
        return payload

    def _search_records(self, body: Mapping[str, Any]) -> list[dict[str, Any]]:
        raw_limit = body.get("limit", 10)
        try:
            limit = max(0, int(10 if raw_limit is None else raw_limit))
        except (TypeError, ValueError) as exc:
            raise _BadRequestError("limit must be an integer") from exc
        if limit == 0:
            return []

        req_tenant = str(body.get("tenant") or "")
        req_collection = str(body.get("collection") or "")
        query_vector = body.get("query_vector")
        with self._lock:
            snapshot = [dict(record) for record in self.records]

        filtered: list[dict[str, Any]] = []
        for rec in snapshot:
            if str(rec.get("tenant") or "") != req_tenant:
                continue
            if req_collection and "collection" in rec and rec["collection"] != req_collection:
                continue
            filtered.append(rec)

        scored: list[tuple[float, str, dict[str, Any]]] = []
        if query_vector is not None:
            if not isinstance(query_vector, Sequence) or isinstance(query_vector, (str, bytes)):
                raise _BadRequestError("query_vector must be a sequence of floats")
            try:
                qvec = [float(value) for value in query_vector]
            except (TypeError, ValueError) as exc:
                raise _BadRequestError("query_vector must contain numbers") from exc
            for rec in filtered:
                rec_vec = rec.get("vector")
                if rec_vec is None:
                    continue
                score = _cosine(qvec, [float(value) for value in rec_vec])
                item_id = str(rec.get("id") if "id" in rec else rec.get("memory_id") or "")
                scored.append((score, item_id, rec))
        else:
            query_text = str(body.get("query") or "").lower()
            tokens = _WORD_RE.findall(query_text)
            for rec in filtered:
                item_id = str(rec.get("id") if "id" in rec else rec.get("memory_id") or "")
                haystack = " ".join(
                    str(rec.get(field) or "")
                    for field in ("id", "memory_id", "title", "summary", "text", "body", "content")
                ).lower()
                if tokens:
                    hits = sum(1 for token in tokens if token in haystack)
                    if hits == 0 and "score" not in rec:
                        continue
                    score = (
                        float(rec["score"])
                        if "score" in rec
                        else hits / float(len(tokens))
                    )
                else:
                    score = float(rec.get("score", 1.0))
                scored.append((score, item_id, rec))

        scored.sort(key=lambda entry: (-entry[0], entry[1]))
        out: list[dict[str, Any]] = []
        for score, item_id, rec in scored[:limit]:
            item = {key: value for key, value in rec.items() if key != "vector"}
            item.setdefault("id", item_id)
            item.setdefault("tenant", str(rec.get("tenant") or ""))
            item["score"] = score
            item["raw_score"] = score
            out.append(item)
        return out


class FakeQmdMcp(_LoopbackServerBase):
    """Loopback-only HTTP/1.1 keep-alive fake of QMD Streamable HTTP MCP (``/mcp``)."""

    def __init__(
        self,
        *,
        results_fn: QmdResultsFn | None = None,
        results: QmdResultsFn | Sequence[Mapping[str, Any]] | None = None,
        embedder: Mapping[str, Any] | None = None,
        event_stream: bool = False,
        delay_seconds: float = 0.0,
        status_override: int | None = None,
        redirect_to: str | None = None,
        redirect_status: int = 302,
        oversize_bytes: int | None = None,
        oversize_chunked: bool = False,
        tool_error: bool = False,
        protocol_version: str = MCP_PROTOCOL_VERSION,
        server_name: str = "qmd",
        server_version: str = "2.5.3",
        initialize: Mapping[str, Any] | None = None,
        omit_embedder_in_init: bool = False,
        omit_embedder_in_tools: bool = False,
        tool_embedder_override: Mapping[str, Any] | None = None,
        documents: Mapping[str, str] | Callable[[Mapping[str, Any]], str] | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        super().__init__(ssl_context=ssl_context)
        if results_fn is not None:
            self.results_fn: QmdResultsFn = results_fn
        elif callable(results):
            self.results_fn = results
        elif results is not None:
            static_rows = [dict(row) for row in results]
            self.results_fn = lambda _args: [dict(row) for row in static_rows]
        else:
            self.results_fn = lambda _args: []
        self.embedder: dict[str, Any] | None = dict(embedder) if embedder is not None else None
        self.event_stream = event_stream
        self.delay_seconds = float(delay_seconds)
        self.status_override = status_override
        self.redirect_to = redirect_to
        self.redirect_status = redirect_status
        self.oversize_bytes = oversize_bytes
        self.oversize_chunked = oversize_chunked
        self.tool_error = tool_error
        self.protocol_version = protocol_version
        self.server_name = server_name
        self.server_version = server_version
        self.initialize_override = dict(initialize) if initialize is not None else None
        self.omit_embedder_in_init = omit_embedder_in_init
        self.omit_embedder_in_tools = omit_embedder_in_tools
        self.tool_embedder_override: dict[str, Any] | None = (
            dict(tool_embedder_override) if tool_embedder_override is not None else None
        )
        if callable(documents):
            self.documents_fn: Callable[[Mapping[str, Any]], str] | None = documents
        elif documents is not None:
            static_docs = {str(k): str(v) for k, v in documents.items()}

            def _lookup_doc(args: Mapping[str, Any]) -> str:
                key = str(args.get("file") or args.get("path") or "")
                if key in static_docs:
                    return static_docs[key]
                raise KeyError(key)

            self.documents_fn = _lookup_doc
        else:
            self.documents_fn = None
        self.sessions: set[str] = set()
        self._session_counter = 0

    @classmethod
    def from_recording(
        cls,
        recording: Mapping[str, Any],
        *,
        embedder: Mapping[str, Any] | None = None,
        event_stream: bool = False,
    ) -> FakeQmdMcp:
        """Build a ``FakeQmdMcp`` that replays exchanges from a recorded QMD fixture."""

        answers: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        for exchange in recording.get("exchanges", []):
            arguments = exchange["request"]["params"]["arguments"]
            rows = exchange["response"]["body"]["result"]["structuredContent"]["results"]
            answers.append((dict(arguments), [dict(row) for row in rows]))

        def replay(arguments: Mapping[str, Any]) -> list[dict[str, Any]]:
            for recorded, rows in answers:
                if recorded == dict(arguments):
                    return [dict(row) for row in rows]
            return []

        init = recording.get("initialize", {}).get("response", {}).get("body", {}).get("result")
        return cls(
            results_fn=replay,
            embedder=embedder,
            event_stream=event_stream,
            initialize=init,
        )

    @property
    def url(self) -> str:
        scheme = "https" if self.ssl_context is not None else "http"
        return f"{scheme}://127.0.0.1:{self.port}/mcp"

    def restart(self) -> None:
        """Forget all active sessions to simulate QMD restarting for a new index generation."""

        with self._lock:
            self.sessions.clear()

    def tool_calls(self) -> list[dict[str, Any]]:
        """Return all ``tools/call`` JSON-RPC request bodies recorded so far."""

        with self._lock:
            return [
                dict(entry["body"])
                for entry in self.requests
                if isinstance(entry.get("body"), dict)
                and entry["body"].get("method") == "tools/call"
            ]

    def start(self) -> FakeQmdMcp:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                del format, args

            def setup(self) -> None:
                super().setup()
                with fake._lock:
                    fake.connections_opened += 1

            def _send_mcp(
                self,
                status: int,
                payload: Any,
                *,
                session: str | None = None,
                raw: bytes | None = None,
            ) -> None:
                headers = {"Mcp-Session-Id": session} if session else None
                if raw is not None:
                    _send_bytes(
                        self,
                        status,
                        raw,
                        content_type="text/plain; charset=utf-8",
                        headers=headers,
                    )
                    return
                if fake.event_stream and status == 200:
                    data = f"event: message\ndata: {json.dumps(payload)}\n\n".encode()
                    _send_bytes(
                        self,
                        status,
                        data,
                        content_type="text/event-stream",
                        headers=headers,
                    )
                    return
                _send_json(self, status, payload, headers=headers)

            def do_GET(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                with fake._lock:
                    fake.requests.append(
                        {
                            "method": "GET",
                            "path": parts.path,
                            "query": parts.query,
                            "session": self.headers.get("Mcp-Session-Id"),
                            "accept": self.headers.get("Accept"),
                            "protocol": self.headers.get("MCP-Protocol-Version"),
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "body": None,
                        }
                    )
                if parts.path == "/health":
                    _send_json(self, 200, {"status": "ok", "uptime": 1})
                    return
                self._send_mcp(404, None, raw=b"Not Found")

            def do_POST(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                session = self.headers.get("Mcp-Session-Id")
                try:
                    raw = _read_request_body(self)
                    body = json.loads(raw.decode("utf-8")) if raw else None
                except (_BadRequestError, UnicodeDecodeError, json.JSONDecodeError):
                    body = None
                with fake._lock:
                    fake.requests.append(
                        {
                            "method": "POST",
                            "path": parts.path,
                            "query": parts.query,
                            "session": session,
                            "accept": self.headers.get("Accept"),
                            "protocol": self.headers.get("MCP-Protocol-Version"),
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "body": body,
                        }
                    )

                if fake.delay_seconds > 0:
                    time.sleep(fake.delay_seconds)
                if fake.redirect_to is not None:
                    status = (
                        fake.status_override
                        if fake.status_override is not None and 300 <= fake.status_override < 400
                        else fake.redirect_status
                    )
                    _send_redirect(self, status, fake.redirect_to)
                    return
                if parts.path != "/mcp":
                    self._send_mcp(404, None, raw=b"Not Found")
                    return
                if not isinstance(body, dict):
                    self._send_mcp(
                        400,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": "Parse error"},
                        },
                    )
                    return

                method = body.get("method")
                req_id = body.get("id")
                if session:
                    with fake._lock:
                        known = session in fake.sessions
                    if not known:
                        self._send_mcp(
                            404,
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {"code": -32001, "message": "Session not found"},
                            },
                        )
                        return
                elif method != "initialize":
                    self._send_mcp(
                        400,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32000, "message": "Bad Request: Missing session ID"},
                        },
                    )
                    return

                if method == "initialize":
                    self._handle_initialize(req_id)
                elif method == "notifications/initialized":
                    self._send_mcp(202, None, raw=b"")
                elif method == "tools/call":
                    self._handle_tools_call(body, req_id)
                else:
                    self._send_mcp(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32601, "message": "Method not found"},
                        },
                    )

            def _handle_initialize(self, req_id: Any) -> None:
                if fake.status_override is not None and fake.status_override != 200:
                    self._send_mcp(fake.status_override, None, raw=b"error")
                    return
                with fake._lock:
                    fake._session_counter += 1
                    new_session = f"sess-{fake._session_counter}"
                    fake.sessions.add(new_session)
                if fake.initialize_override is not None:
                    init_res = dict(fake.initialize_override)
                    server_info = dict(init_res.get("serverInfo") or {})
                else:
                    server_info = {
                        "name": fake.server_name,
                        "version": fake.server_version,
                    }
                    init_res = {
                        "protocolVersion": fake.protocol_version,
                        "capabilities": {"tools": {"listChanged": True}},
                        "serverInfo": server_info,
                    }
                if fake.embedder is not None and not fake.omit_embedder_in_init:
                    server_info["embedder"] = dict(fake.embedder)
                    init_res["serverInfo"] = server_info
                    init_res["embedder"] = dict(fake.embedder)
                self._send_mcp(
                    200,
                    {"jsonrpc": "2.0", "id": req_id, "result": init_res},
                    session=new_session,
                )

            def _handle_tools_call(self, body: Mapping[str, Any], req_id: Any) -> None:
                if fake.status_override is not None and fake.status_override != 200:
                    self._send_mcp(fake.status_override, None, raw=b"error")
                    return
                params = body.get("params") or {}
                tool_name = params.get("name") if isinstance(params, Mapping) else None
                if tool_name == "get" and fake.documents_fn is not None:
                    args = params.get("arguments") or {}
                    try:
                        doc_text = fake.documents_fn(args)
                    except Exception:
                        get_result: dict[str, Any] = {
                            "content": [{"type": "text", "text": "not found"}],
                            "isError": True,
                        }
                    else:
                        get_result = {
                            "content": [{"type": "text", "text": doc_text}],
                            "structuredContent": {
                                "file": str(args.get("file") or args.get("path") or ""),
                                "content": doc_text,
                            },
                        }
                    self._send_mcp(200, {"jsonrpc": "2.0", "id": req_id, "result": get_result})
                    return
                if not isinstance(params, Mapping) or tool_name != "query":
                    self._send_mcp(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32602, "message": "Unknown tool"},
                        },
                    )
                    return
                if fake.oversize_bytes is not None and fake.oversize_bytes > 0:
                    data = _build_oversize_mcp_payload(
                        fake.oversize_bytes,
                        req_id,
                        event_stream=fake.event_stream,
                    )
                    content_type = (
                        "text/event-stream"
                        if fake.event_stream
                        else "application/json; charset=utf-8"
                    )
                    _send_oversize(
                        self,
                        data,
                        content_type=content_type,
                        chunked=fake.oversize_chunked,
                    )
                    return
                args = params.get("arguments") or {}
                rows = [dict(row) for row in fake.results_fn(args)]
                if fake.tool_error:
                    result: dict[str, Any] = {
                        "content": [{"type": "text", "text": "boom"}],
                        "isError": True,
                    }
                else:
                    structured: dict[str, Any] = {"results": rows}
                    if not fake.omit_embedder_in_tools:
                        emb = (
                            fake.tool_embedder_override
                            if fake.tool_embedder_override is not None
                            else fake.embedder
                        )
                        if emb is not None:
                            structured["embedder"] = dict(emb)
                    result = {
                        "content": [{"type": "text", "text": f"Found {len(rows)} results"}],
                        "structuredContent": structured,
                    }
                self._send_mcp(200, {"jsonrpc": "2.0", "id": req_id, "result": result})

        self._start_handler(Handler)
        return self

    def __enter__(self) -> FakeQmdMcp:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.close()

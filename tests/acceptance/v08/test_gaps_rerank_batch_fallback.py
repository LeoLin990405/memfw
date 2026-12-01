"""Gap suite for the HTTP rerank adapter: batch_size, fallback codes, batches.

Contract: ``contracts/rerank-http-v1.md`` (179 lines, cited as ``L<n>``) and
``contracts/rerank-v1.md`` v1.1 (15 lines, cited as ``v1 L<n>``), walked
item by item against ``openspec-draft/CONVENTIONS.md`` §6.1.

What the existing ``test_rerank_http.py`` already covers is not repeated.
This file adds:

* ``batch_size`` -- null / empty / blank / non integer / out of range / key
  missing, on the library constructor, the notes-layer provider and the CLI
  (L123: integer 1..32, default 20, refused at construction or start);
* each §3.1 trigger (L90-L99) asserted as **exactly** ``reranker_invalid``
  and each §3.2 trigger (L101-L105) as **exactly** ``reranker_error``, for
  both wire formats, with the code set compared for equality (the old suite
  only checks membership, so a doubled or wrong second code would pass);
* multi batch fallback for every batch position and both failure classes
  (L107-L111, L126), and local index mapping across batches (L124-L125);
* entry parameters the contract does not fix (empty / blank / non string
  query, non string candidate text): only the properties the contracts
  support are asserted (v1 L13-L14: no raise, same objects, no leak);
* the log and return fields carry only the fixed short codes (L131-L133),
  checked at DEBUG level, with no ``exc_info`` / stack attached.

Every test builds the adapter with an **explicit** ``backend`` (L11-L12), so
no assertion depends on the default backend.

Black box: only ``memfw.retrieval.rerank`` (``HttpReranker``,
``rerank_for_tier``), ``memfw.notes.retrieval`` (``HttpRerankerProvider``,
``NoteHit``) and the CLI ``memfw notes search`` are called.  Every payload is
synthetic; the fake service binds ``127.0.0.1`` on an ephemeral port; a
socket guard refuses every non loopback address.  Failure messages print the
request bodies that really reached the fake service and the replies it sent
(CONVENTIONS §6.1 last item).
"""

from __future__ import annotations

import inspect
import ipaddress
import json
import logging
import socket
import socketserver
import threading
import urllib.request
from collections.abc import Callable
from typing import Any

import pytest
from v08_support import cli_text, require_attr, require_module, run_cli

INVALID = "reranker_invalid"
ERROR = "reranker_error"
CODES = {INVALID, ERROR}

#: Markers that must never reach a log line or a return field (L132-L134).
QUERY_MARK = "QMARK-7c1f"
DOC_MARK = "DMARK-41aa"
RESP_MARK = "RMARK-e93b"

FAST_TIMEOUT = 0.3

# The socket primitives, captured at import (before any repository-wide
# guard replaces them during fixture setup).
_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex
_REAL_CREATE_CONNECTION = socket.create_connection
_REAL_GETADDRINFO = socket.getaddrinfo


def _is_loopback(host: Any) -> bool:
    text = str(host)
    return text.startswith("127.") or text in {"::1", "localhost"}


def _is_numeric(host: Any) -> bool:
    try:
        ipaddress.ip_address(str(host))
    except ValueError:
        return False
    return True


@pytest.fixture(autouse=True)
def _gap_loopback_only(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Loopback only: any other address is refused before a socket opens."""

    def host_of(address: Any) -> str:
        return str(address[0] if isinstance(address, tuple) else address)

    def guard(host: str) -> None:
        if not _is_loopback(host):
            raise AssertionError(f"非回环连接被拦截 host={host!r}")

    def connect(self: Any, address: Any) -> Any:
        if self.family in (socket.AF_INET, socket.AF_INET6):
            guard(host_of(address))
        return _REAL_CONNECT(self, address)

    def connect_ex(self: Any, address: Any) -> Any:
        if self.family in (socket.AF_INET, socket.AF_INET6):
            guard(host_of(address))
        return _REAL_CONNECT_EX(self, address)

    def create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        guard(host_of(address))
        return _REAL_CREATE_CONNECTION(address, *args, **kwargs)

    def getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host is not None and not _is_loopback(host) and not _is_numeric(host):
            raise AssertionError(f"不许解析远程主机名 host={host!r}")
        return _REAL_GETADDRINFO(host, port, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NO_PROXY", "*")
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("MEMFW_EMBEDDING_ALLOW_REMOTE", raising=False)
    monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
    urllib.request._proxy = None  # noqa: SLF001 - drop a cached proxy table
    yield
    urllib.request._proxy = None  # noqa: SLF001


# ---------------------------------------------------------------------------
# a scripted raw HTTP fake (loopback, ephemeral port)
# ---------------------------------------------------------------------------

Step = dict[str, Any]


def respond(body: bytes | str, status: int = 200) -> Step:
    if isinstance(body, str):
        body = body.encode("utf-8")
    return {"kind": "respond", "status": status, "body": body}


class ScriptServer:
    """One scripted step per request; the last step repeats when exhausted.

    A step is a dict, or a callable ``(request_json) -> dict``:

    ``respond``  status + body bytes (Content-Length correct)
    ``hang``     accept, read the request, never answer (until stop)
    ``close``    read the request, close without any byte
    ``raw``      write these raw bytes, then close
    ``partial``  declare ``declared`` bytes, send ``bytes``, then close/hang
    """

    def __init__(self, steps: list[Step | Callable[[Any], Step]]) -> None:
        self.steps = list(steps)
        self.requests: list[Any] = []
        self.sent: list[Any] = []
        self._stop = threading.Event()
        self._lock = threading.Lock()
        outer = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:  # noqa: D401
                outer._handle(self.request)

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._server = Server(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1/rerank"

    def stop(self) -> None:
        self._stop.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def __enter__(self) -> ScriptServer:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    # -- internals -----------------------------------------------------------
    def _next_step(self, body: Any) -> Step:
        with self._lock:
            step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        return step(body) if callable(step) else step

    def _handle(self, conn: socket.socket) -> None:
        conn.settimeout(5)
        data = b""
        try:
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                data += chunk
            head, _, rest = data.partition(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n")[1:]:
                key, _, value = line.partition(b":")
                if key.strip().lower() == b"content-length":
                    length = int(value.strip())
            while len(rest) < length:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                rest += chunk
        except OSError:
            return
        try:
            body: Any = json.loads(rest.decode("utf-8"))
        except Exception:
            body = {"_raw": rest.decode("utf-8", "replace")}
        with self._lock:
            self.requests.append(body)
        step = self._next_step(body)
        with self._lock:
            self.sent.append(
                {
                    k: (v.decode("utf-8", "replace") if isinstance(v, bytes) else v)
                    for k, v in step.items()
                }
            )
        kind = step["kind"]
        try:
            if kind == "respond":
                payload = step["body"]
                reason = {200: "OK", 204: "No Content"}.get(step["status"], "X")
                header = (
                    f"HTTP/1.1 {step['status']} {reason}\r\n"
                    "Content-Type: application/json\r\n"
                    f"Content-Length: {len(payload)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
                conn.sendall(header + payload)
            elif kind == "hang":
                self._stop.wait(10)
            elif kind == "close":
                pass
            elif kind == "raw":
                conn.sendall(step["bytes"])
            elif kind == "partial":
                header = (
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {step['declared']}\r\nConnection: close\r\n\r\n"
                ).encode("ascii")
                conn.sendall(header + step["bytes"])
                if step.get("then") == "hang":
                    self._stop.wait(10)
        except OSError:
            pass
        finally:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()

    def dump(self) -> str:
        return (
            f"\n  真正发出的请求体: {json.dumps(self.requests, ensure_ascii=False)[:1500]}"
            f"\n  假服务的回复: {json.dumps(self.sent, ensure_ascii=False)[:1500]}"
        )


# ---------------------------------------------------------------------------
# response builders (per wire format)
# ---------------------------------------------------------------------------

#: backend value -> (score key, wraps in {"results": ...})
FORMATS = {"llama.cpp": ("relevance_score", True), "tei": ("score", False)}
BACKENDS = list(FORMATS)


def rows_text(backend: str, rows: list[str]) -> str:
    """Join already-serialised rows into the backend's top-level shape."""
    inner = "[" + ",".join(rows) + "]"
    return '{"results":' + inner + ',"meta":"' + RESP_MARK + '"}' if FORMATS[backend][1] else inner


def row(backend: str, index: str, score: str, extra: str = "") -> str:
    """A raw row; ``index`` and ``score`` are JSON literals (or ``None`` = key absent)."""
    key = FORMATS[backend][0]
    parts = []
    if index is not None:
        parts.append(f'"index":{index}')
    if score is not None:
        parts.append(f'"{key}":{score}')
    parts.append(f'"text":"{RESP_MARK}"')
    if extra:
        parts.append(extra)
    return "{" + ",".join(parts) + "}"


def scored(backend: str, scores: list[Any]) -> str:
    """A valid body: row ``i`` scores ``scores[i]``, rows emitted in reverse."""
    rows = [row(backend, str(i), json.dumps(s)) for i, s in enumerate(scores)]
    return rows_text(backend, list(reversed(rows)))


def auto_reverse(backend: str) -> Callable[[Any], Step]:
    """A valid answer for any batch: the last candidate scores highest."""

    def step(body: Any) -> Step:
        docs = body.get("documents") or body.get("texts") or []
        return respond(scored(backend, [float(i) for i in range(len(docs))]))

    return step


# ---------------------------------------------------------------------------
# public surface helpers
# ---------------------------------------------------------------------------


def rerank_api() -> Any:
    return require_module(
        "memfw.retrieval.rerank",
        why=(
            "契约 rerank-http-v1.md §7（L139-L152）要求 HTTP rerank 适配器 "
            "HttpReranker 与公开管道 rerank_for_tier"
        ),
    )


def make_reranker(api: Any, endpoint: str, backend: str, **kwargs: Any) -> Any:
    cls = require_attr(api, "HttpReranker", why="契约 rerank-http-v1.md §7 的 HTTP 适配器")
    kwargs.setdefault("model", "M")
    kwargs.setdefault("timeout", 5.0)
    kwargs.setdefault("retries", 0)
    try:
        return cls(endpoint, backend=backend, **kwargs)
    except TypeError as exc:
        pytest.fail(
            f"HttpReranker 不接受 backend=/{sorted(kwargs)}（契约 L11-L12 要求 backend 配置）："
            f"{exc}"
        )


def pipeline(api: Any, query: Any, candidates: Any, reranker: Any) -> Any:
    fn = require_attr(api, "rerank_for_tier", why="契约 L10 公开管道 rerank_for_tier")
    return fn("balanced", query, candidates, reranker=reranker)


def make_candidates(count: int) -> list[dict[str, Any]]:
    return [{"id": f"c{i}", "text": f"synthetic doc {DOC_MARK} {i}"} for i in range(count)]


def ids(items: Any) -> list[Any]:
    return [item["id"] for item in items]


def run_logged(
    api: Any, caplog: pytest.LogCaptureFixture, query: Any, candidates: Any, reranker: Any
) -> Any:
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        try:
            return pipeline(api, query, candidates, reranker)
        except Exception as exc:  # the boundary must not raise (L111, v1 L14)
            pytest.fail(
                f"公开边界 rerank_for_tier 抛出了 {type(exc).__name__}（契约 L111 / v1 L14 不允许）"
            )


def check_logs(caplog: pytest.LogCaptureFixture, expected: str | None, context: str) -> None:
    """L131-L133: WARNING+ memfw records are exactly the expected code; nothing leaks."""
    loud = [
        r.getMessage()
        for r in caplog.records
        if r.name.startswith("memfw") and r.levelno >= logging.WARNING
    ]
    if expected is not None:
        assert loud and set(loud) == {expected}, (
            f"期望日志短码恰好为 {{{expected!r}}}，实际 WARNING+ 记录为 {loud!r}{context}"
        )
    else:
        assert set(loud) <= CODES, f"日志里出现了短码以外的内容 {loud!r}{context}"
    for record in caplog.records:
        message = record.getMessage()
        for mark in (QUERY_MARK, DOC_MARK, RESP_MARK):
            assert mark not in message, f"日志正文泄露了 {mark}：{message!r}{context}"
        if record.name.startswith("memfw"):
            assert not record.exc_info, f"日志附带了异常/堆栈（L132）：{message!r}{context}"
            assert not record.stack_info, f"日志附带了 stack_info（L132）：{message!r}{context}"
    text = caplog.text
    for mark in (QUERY_MARK, DOC_MARK, RESP_MARK):
        assert mark not in text, f"格式化后的日志泄露了 {mark}{context}"


def check_fallback(result: Any, candidates: list[dict[str, Any]], context: str) -> None:
    """L99 / L103 / L109: the whole input, original order, the very objects."""
    assert isinstance(result, list) and len(result) == len(candidates), (
        f"回退结果长度不对：{len(result) if hasattr(result, '__len__') else result!r}{context}"
    )
    assert ids(result) == ids(candidates), f"没有回整个原顺序：{ids(result)}{context}"
    assert all(a is b for a, b in zip(result, candidates, strict=False)), (
        f"回退结果不是原对象{context}"
    )
    assert RESP_MARK not in json.dumps(result, ensure_ascii=False, default=str), (
        f"返回字段混入了服务响应内容{context}"
    )


def assert_code(
    api: Any,
    caplog: pytest.LogCaptureFixture,
    server: ScriptServer,
    backend: str,
    expected: str,
    *,
    count: int = 3,
    **kwargs: Any,
) -> None:
    candidates = make_candidates(count)
    reranker = make_reranker(api, server.url, backend, **kwargs)
    result = run_logged(api, caplog, f"query {QUERY_MARK}", candidates, reranker)
    context = server.dump()
    check_fallback(result, candidates, context)
    check_logs(caplog, expected, context)


# ---------------------------------------------------------------------------
# control: the fake really drives each backend (so fallbacks are not vacuous)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", BACKENDS)
def test_control_explicit_backend_valid_answer_reorders_and_logs_nothing(
    backend: str, caplog: pytest.LogCaptureFixture
) -> None:
    """L11-L12, L40-L71, L152: explicit backend picks the wire format; a valid answer reorders.

    Also L96: integer and negative scores are finite JSON numbers and valid.
    """
    api = rerank_api()
    with ScriptServer([respond(scored(backend, [-3, 2, 0.5]))]) as server:
        candidates = make_candidates(3)
        result = run_logged(api, caplog, "q", candidates, make_reranker(api, server.url, backend))
        body = server.requests[0] if server.requests else {}
        want = {"query", "texts"} if backend == "tei" else {"model", "query", "documents", "top_n"}
        assert set(body) == want, f"backend={backend} 的请求体字段不对{server.dump()}"
        assert ids(result) == ["c1", "c2", "c0"], f"有效响应没有改变顺序{server.dump()}"
        check_logs(caplog, None, server.dump())
        assert not [
            r for r in caplog.records if r.levelno >= logging.WARNING and r.name.startswith("memfw")
        ], f"成功时也记了失败短码{server.dump()}"


# ---------------------------------------------------------------------------
# §5.1  batch_size configuration (L123)
# ---------------------------------------------------------------------------

# True / False: contracts/rerank-http-v1.md §5.1 item 1, L125 (Leo 2026-11-25 MX18-5 #4):
# 「布尔值不算整数，与 §3.1 第 3 条对 index 的规则一致」 -- already asserted as refused below.
BAD_BATCH_SIZES = [None, "", "   ", "20", 20.0, 1.5, True, False, 0, -1, 33, "abc"]


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("value", BAD_BATCH_SIZES, ids=repr)
def test_library_rejects_an_illegal_batch_size_at_construction(backend: str, value: Any) -> None:
    """L123: batch_size is an integer 1..32; anything else is refused at construction.

    null / empty / blank / numeric string / float / bool / 0 / -1 / 33.  A bool
    is not an integer (L125, Leo 2026-11-25 MX18-5 #4; same rule as ``index``,
    L96).  Zero requests must have been sent.
    """
    api = rerank_api()
    cls = require_attr(api, "HttpReranker", why="契约 rerank-http-v1.md §7 的 HTTP 适配器")
    if "backend" not in inspect.signature(cls.__init__).parameters:
        pytest.fail("HttpReranker 没有 backend 参数（契约 L11-L12）")
    with ScriptServer([auto_reverse(backend)]) as server:
        try:
            reranker = cls(
                server.url, model="M", backend=backend, timeout=5.0, retries=0, batch_size=value
            )
        except Exception:
            assert server.requests == [], f"拒绝前已经发了请求{server.dump()}"
            return
        observed = ""
        try:
            reranker.rerank("q", make_candidates(3))
            observed = f"rerank 也成功了，请求 {len(server.requests)} 次"
        except Exception as exc:
            observed = f"rerank 时才抛 {type(exc).__name__}"
        pytest.fail(
            f"batch_size={value!r} 构造时没有被拒绝（契约 L123）；{observed}{server.dump()}"
        )


@pytest.mark.parametrize("value", BAD_BATCH_SIZES, ids=repr)
def test_notes_provider_rejects_an_illegal_batch_size_at_construction(value: Any) -> None:
    (
        """L123 (and L11: the CLI / notes layer share the defaults): same rule on """
        """HttpRerankerProvider."""
    )
    module = require_module("memfw.notes.retrieval", why="CLI notes search 用的公开 provider")
    cls = require_attr(module, "HttpRerankerProvider", why="notes 层 HTTP rerank provider")
    if "backend" not in inspect.signature(cls.__init__).parameters:
        pytest.fail("HttpRerankerProvider 没有 backend 参数（契约 L11-L12）")
    try:
        cls("http://127.0.0.1:9/v1/rerank", model="M", backend="llama.cpp", batch_size=value)
    except Exception:
        return
    pytest.fail(f"HttpRerankerProvider 接受了 batch_size={value!r}（契约 L123 要求拒绝）")


@pytest.mark.parametrize("backend", BACKENDS)
def test_missing_batch_size_key_defaults_to_twenty(backend: str) -> None:
    """L123, L151: the key absent means 20 -- 25 candidates go out as 20 + 5."""
    api = rerank_api()
    with ScriptServer([auto_reverse(backend)]) as server:
        result = make_reranker(api, server.url, backend).rerank("q", make_candidates(25))
        field = "texts" if backend == "tei" else "documents"
        sizes = [len(body.get(field, [])) for body in server.requests]
        assert sizes == [20, 5], f"默认批大小不是 20：{sizes}{server.dump()}"
        # local scores: batch0 c0..c19 -> 0..19, batch1 c20..c24 -> 0..4 (global sort)
        assert ids(result)[:3] == ["c19", "c18", "c17"], (
            f"两批成功后没有全局排序：{ids(result)[:6]}{server.dump()}"
        )
        # equal scores across batches keep the whole-input order (L116, L127): c4 then c24
        assert ids(result)[15:17] == ["c4", "c24"], (
            f"跨批同分没有保原序：{ids(result)}{server.dump()}"
        )


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(("size", "count", "expected"), [(1, 3, [1, 1, 1]), (32, 33, [32, 1])])
def test_boundary_batch_sizes_are_honoured(
    backend: str, size: int, count: int, expected: list[int]
) -> None:
    """L123-L125: 1 and 32 are legal and really cut the batches; Jina top_n = batch length."""
    api = rerank_api()
    with ScriptServer([auto_reverse(backend)]) as server:
        result = make_reranker(api, server.url, backend, batch_size=size).rerank(
            "q", make_candidates(count)
        )
        field = "texts" if backend == "tei" else "documents"
        sizes = [len(body.get(field, [])) for body in server.requests]
        assert sizes == expected, f"batch_size={size} 切批不对：{sizes}{server.dump()}"
        if backend == "llama.cpp":
            assert [b.get("top_n") for b in server.requests] == expected, server.dump()
        else:
            assert all("top_n" not in b for b in server.requests), server.dump()
        assert sorted(ids(result)) == sorted(ids(make_candidates(count)))


# ---------------------------------------------------------------------------
# §3.1  every trigger is exactly reranker_invalid (L90-L99)
# ---------------------------------------------------------------------------


def _three(backend: str, override: dict[int, str] | None = None) -> list[str]:
    override = override or {}
    out = []
    for i, s in enumerate(["0.9", "0.5", "0.1"]):
        out.append(override.get(i, row(backend, str(i), s)))
    return out


def invalid_bodies(backend: str) -> list[tuple[str, str]]:
    """(case id, raw body) -- each violates exactly one §3.1 item, n = 3."""
    r = lambda idx, sc: row(backend, idx, sc)  # noqa: E731
    cases: list[tuple[str, str]] = []
    # L96: score not a finite JSON number
    for name, lit in [
        ("null", "null"),
        ("empty_string", '""'),
        ("string_number", '"0.5"'),
        ("true", "true"),
        ("false", "false"),
        ("list", "[0.5]"),
        ("object", '{"v":0.5}'),
        ("overflow_1e400", "1e400"),
        ("neg_overflow", "-1e400"),
    ]:
        cases.append((f"score_{name}", rows_text(backend, _three(backend, {0: r("0", lit)}))))
    cases.append(("score_key_missing", rows_text(backend, _three(backend, {0: r("0", None)}))))
    other = "score" if backend == "llama.cpp" else "relevance_score"
    cases.append(
        (
            "score_under_the_other_formats_key",
            rows_text(backend, [f'{{"index":{i},"{other}":0.5}}' for i in range(3)]),
        )
    )
    # L94: index not an integer in range (bool is not an integer)
    for name, lit in [
        ("null", "null"),
        ("string", '"0"'),
        ("float_1_0", "1.0"),
        ("float_0_5", "0.5"),
        ("true", "true"),
        ("false", "false"),
        ("negative", "-1"),
        ("equal_n", "3"),
        ("list", "[0]"),
    ]:
        slot = 1 if name in {"float_1_0", "true"} else 0
        cases.append((f"index_{name}", rows_text(backend, _three(backend, {slot: r(lit, "0.5")}))))
    cases.append(("index_key_missing", rows_text(backend, _three(backend, {0: r(None, "0.9")}))))
    # L95, L97: exactly once, count equal
    cases.append(
        ("duplicate_index", rows_text(backend, [r("0", "0.9"), r("0", "0.8"), r("1", "0.1")]))
    )
    cases.append(("missing_index", rows_text(backend, [r("0", "0.9"), r("1", "0.1")])))
    cases.append(("extra_duplicate_row", rows_text(backend, _three(backend) + [r("2", "0.3")])))
    cases.append(("empty_rows", rows_text(backend, [])))
    # L93: rows must be objects
    for name, lit in [
        ("null", "null"),
        ("string", f'"{RESP_MARK}"'),
        ("number", "1"),
        ("list", "[0,0.9]"),
    ]:
        cases.append((f"row_{name}", rows_text(backend, _three(backend, {2: lit}))))
    # L93: top level shape
    valid_rows = ",".join(_three(backend))
    if backend == "llama.cpp":
        for name, body in [
            ("top_is_list", f"[{valid_rows}]"),
            ("top_is_null", "null"),
            ("top_is_string", f'"{RESP_MARK}"'),
            ("top_is_number", "3"),
            ("results_null", '{"results":null}'),
            ("results_object", '{"results":{"0":{"index":0,"relevance_score":0.9}}}'),
            ("results_string", f'{{"results":"{RESP_MARK}"}}'),
            ("results_missing", f'{{"data":[{valid_rows}]}}'),
        ]:
            cases.append((name, body))
    else:
        for name, body in [
            ("top_is_object", f'{{"results":[{valid_rows}]}}'),
            ("top_is_null", "null"),
            ("top_is_string", f'"{RESP_MARK}"'),
            ("top_is_number", "3"),
        ]:
            cases.append((name, body))
    return cases


INVALID_PARAMS = [
    pytest.param(backend, body, id=f"{backend}-{case}")
    for backend in BACKENDS
    for case, body in invalid_bodies(backend)
]


@pytest.mark.parametrize(("backend", "body"), INVALID_PARAMS)
def test_each_section_3_1_trigger_is_exactly_reranker_invalid(
    backend: str, body: str, caplog: pytest.LogCaptureFixture
) -> None:
    """L88-L99 (and L105): HTTP 200 + legal JSON but wrong content -> only ``reranker_invalid``.

    Whole input in original order, the same objects, no ``reranker_error``
    (L105: must not be mis-filed), nothing from the response in log/return.
    """
    api = rerank_api()
    with ScriptServer([respond(body)]) as server:
        assert_code(api, caplog, server, backend, INVALID)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_non_standard_json_literal_scores_are_exactly_reranker_invalid(
    backend: str, literal: str, caplog: pytest.LogCaptureFixture
) -> None:
    (
        """L98 (§3.1 item 5): a bare ``NaN`` / ``Infinity`` / ``-Infinity`` literal is a """
        """non-finite score.

    Leo 2026-11-25 MX18-5 #3 closed the former gap (L96 vs L103): a token the
    JSON parser accepts is filed as a non-finite score -> **only**
    ``reranker_invalid``, never ``reranker_error``.  Whole original order, the
    same objects, no leak.
    """
    )
    # contracts/rerank-http-v1.md §3.1 item 5, L98 (Leo 2026-11-25 MX18-5 #3):
    # 「JSON 解析器接受的裸 NaN/Infinity/-Infinity 记号按非有限分数处理，
    # 记 reranker_invalid，不记 reranker_error」
    # before: exactly one code from {invalid, error}; after: code set == {reranker_invalid}.
    api = rerank_api()
    body = rows_text(backend, _three(backend, {0: row(backend, "0", literal)}))
    with ScriptServer([respond(body)]) as server:
        assert_code(api, caplog, server, backend, INVALID)


# ---------------------------------------------------------------------------
# §3.2  every trigger is exactly reranker_error (L101-L105)
# ---------------------------------------------------------------------------


def error_steps(backend: str) -> list[tuple[str, Step]]:
    valid = scored(backend, [0.1, 0.5, 0.9])
    return [
        # L103 non-success status, even with a body that would be valid (L105)
        ("status_400_valid_body", respond(valid, 400)),
        ("status_404_valid_body", respond(valid, 404)),
        ("status_500_valid_body", respond(valid, 500)),
        ("status_503_mark_body", respond(json.dumps({"error": RESP_MARK}), 503)),
        # §3.1 item 1, L94 (Leo 2026-11-25 MX18-5 #5): success means HTTP 200
        # exactly; any other 2xx -- even with a body that would be valid -- is
        # §3.2 reranker_error.  Before: no 2xx-but-not-200 case at all.
        ("status_201_valid_body", respond(valid, 201)),
        ("status_202_valid_body", respond(valid, 202)),
        ("status_204_no_body", respond(b"", 204)),
        # L103 read timeout (accepts, never answers) and mid-body stall
        ("read_timeout_no_answer", {"kind": "hang"}),
        (
            "read_timeout_mid_body",
            {"kind": "partial", "declared": 400, "bytes": b'{"results":[', "then": "hang"},
        ),
        # L103 HTTP protocol exceptions
        ("closed_without_response", {"kind": "close"}),
        ("garbage_status_line", {"kind": "raw", "bytes": f"NOT-HTTP {RESP_MARK}\r\n\r\n".encode()}),
        (
            "truncated_body",
            {
                "kind": "partial",
                "declared": 400,
                "bytes": b'{"results":[{"index":0',
                "then": "close",
            },
        ),
        # L103 JSON syntax / decode errors
        ("json_syntax_error", respond('{"results": [ ' + RESP_MARK)),
        ("empty_body_200", respond(b"")),
        ("non_utf8_body", respond(b"\xff\xfe\xfa\x00")),
        ("trailing_garbage", respond(valid + " " + RESP_MARK)),
        ("html_body", respond(f"<html>{RESP_MARK}</html>")),
    ]


#: MX18-5 #5: the 201/202 cases failed on kimi/rerank @ b7366eb7 and pass on
#: gemini/rerank-bge @ d5fe36c7 (rev 41, "HTTP 200 only"); the strict xfail
#: that tracked them was removed on 2026-11-26.
ERROR_PARAMS = [
    pytest.param(backend, step, id=f"{backend}-{case}")
    for backend in BACKENDS
    for case, step in error_steps(backend)
]


@pytest.mark.parametrize(("backend", "step"), ERROR_PARAMS)
def test_each_section_3_2_trigger_is_exactly_reranker_error(
    backend: str, step: Step, caplog: pytest.LogCaptureFixture
) -> None:
    """L101-L105: transport / status / protocol / JSON failures -> only ``reranker_error``.

    A non-success status with a body that *would* be a valid answer must not
    be used (L90) and must not be filed as invalid (L105).  Timeouts use
    timeout=0.3 s, retries=0.
    """
    api = rerank_api()
    with ScriptServer([step]) as server:
        assert_code(api, caplog, server, backend, ERROR, timeout=FAST_TIMEOUT)


@pytest.mark.parametrize("backend", BACKENDS)
def test_connection_refused_is_exactly_reranker_error(
    backend: str, caplog: pytest.LogCaptureFixture
) -> None:
    """L103: a refused connection (nothing listens on the port) -> only ``reranker_error``."""
    api = rerank_api()
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    candidates = make_candidates(3)
    reranker = make_reranker(
        api, f"http://127.0.0.1:{port}/v1/rerank", backend, timeout=FAST_TIMEOUT
    )
    result = run_logged(api, caplog, f"q {QUERY_MARK}", candidates, reranker)
    check_fallback(result, candidates, f" (port {port})")
    check_logs(caplog, ERROR, f" (port {port})")


# ---------------------------------------------------------------------------
# §3.3 / §5.4  multi batch: any failing batch discards every batch
# ---------------------------------------------------------------------------


def failing_step(kind: str, backend: str) -> Step:
    if kind == INVALID:
        return respond(rows_text(backend, [row(backend, "0", "0.9"), row(backend, "0", "0.8")]))
    return respond(json.dumps({"error": RESP_MARK}), 500)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("kind", [INVALID, ERROR])
@pytest.mark.parametrize("fail_at", [0, 1, 2])
def test_one_failing_batch_discards_every_batch(
    backend: str, kind: str, fail_at: int, caplog: pytest.LogCaptureFixture
) -> None:
    """L107-L111, L126: batch_size=2, 5 candidates -> 3 batches; batch ``fail_at`` fails.

    The other batches answer validly and *reorder* (so a partial application
    would be visible).  Result: whole input in original order, and exactly
    the failing batch's code.  Whether later batches are still sent is not
    fixed by the contract and is not asserted (printed on failure).
    """
    api = rerank_api()
    steps: list[Any] = [auto_reverse(backend)] * 3
    steps[fail_at] = failing_step(kind, backend)
    steps.append(auto_reverse(backend))
    with ScriptServer(steps) as server:
        assert_code(api, caplog, server, backend, kind, count=5, batch_size=2)
        assert len(server.requests) >= fail_at + 1, f"失败批之前的批次没有发出{server.dump()}"


@pytest.mark.parametrize("backend", BACKENDS)
def test_control_all_batches_valid_are_sorted_globally_with_local_indices(
    backend: str, caplog: pytest.LogCaptureFixture
) -> None:
    """L115, L124-L127: the control for the test above -- three valid batches apply.

    Local scores per batch (index 0..len-1): batch0 [0.2, 0.8], batch1
    [0.9, 0.1], batch2 [0.5]; global order c2, c1, c4, c0, c3.
    """
    api = rerank_api()
    steps = [
        respond(scored(backend, [0.2, 0.8])),
        respond(scored(backend, [0.9, 0.1])),
        respond(scored(backend, [0.5])),
    ]
    with ScriptServer(steps) as server:
        candidates = make_candidates(5)
        result = run_logged(
            api, caplog, "q", candidates, make_reranker(api, server.url, backend, batch_size=2)
        )
        assert ids(result) == ["c2", "c1", "c4", "c0", "c3"], (
            f"跨批全局排序不对：{ids(result)}{server.dump()}"
        )
        field = "texts" if backend == "tei" else "documents"
        assert [len(b.get(field, [])) for b in server.requests] == [2, 2, 1], server.dump()
        check_logs(caplog, None, server.dump())


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_batch_answering_with_global_indices_is_invalid(
    backend: str, caplog: pytest.LogCaptureFixture
) -> None:
    """L124-L125, L94: batch 2 must use local indices 0..1; global 2..3 are out of range."""
    api = rerank_api()
    global_rows = rows_text(backend, [row(backend, "2", "0.9"), row(backend, "3", "0.1")])
    steps = [respond(scored(backend, [0.2, 0.8])), respond(global_rows), auto_reverse(backend)]
    with ScriptServer(steps) as server:
        assert_code(api, caplog, server, backend, INVALID, count=4, batch_size=2)


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_timeout_in_a_later_batch_discards_the_earlier_batches(
    backend: str, caplog: pytest.LogCaptureFixture
) -> None:
    """L103, L109: batch 0 valid and reordering, batch 1 times out (0.3 s) -> original order."""
    api = rerank_api()
    steps = [respond(scored(backend, [0.1, 0.9])), {"kind": "hang"}]
    with ScriptServer(steps) as server:
        assert_code(
            api, caplog, server, backend, ERROR, count=4, batch_size=2, timeout=FAST_TIMEOUT
        )


# ---------------------------------------------------------------------------
# entry parameters the contract does not fix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("query", ["", "   ", None, 123, b"bytes"], ids=repr)
def test_odd_queries_never_escape_the_public_boundary(
    backend: str, query: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Contract gap: neither contract fixes an empty / blank / non string query.

    Only what v1 L12-L14 and L111, L117-L118, L131-L132 support is asserted:
    ``rerank_for_tier`` does not raise, returns a permutation of the very
    input objects, and logs nothing but a fixed short code.
    """
    api = rerank_api()
    with ScriptServer([auto_reverse(backend)]) as server:
        candidates = make_candidates(3)
        result = run_logged(api, caplog, query, candidates, make_reranker(api, server.url, backend))
        assert sorted(map(id, result)) == sorted(map(id, candidates)), (
            f"候选对象被增删或替换{server.dump()}"
        )
        check_logs(caplog, None, server.dump())


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("text", [None, 123, ["list"], "__missing__"], ids=repr)
def test_odd_candidate_text_never_escapes_the_public_boundary(
    backend: str, text: Any, caplog: pytest.LogCaptureFixture
) -> None:
    (
        """Contract gap: L33 puts the candidate text into the request but does not fix a """
        """non string text.

    Asserted only: no raise at the boundary (v1 L14, L111), the same objects
    in some order (L117-L118), only fixed short codes in the log, and the
    candidate id is never sent in place of a text (L33).
    """
    )
    api = rerank_api()
    with ScriptServer([auto_reverse(backend)]) as server:
        candidates = make_candidates(3)
        if text == "__missing__":
            del candidates[1]["text"]
        else:
            candidates[1]["text"] = text
        result = run_logged(api, caplog, "q", candidates, make_reranker(api, server.url, backend))
        assert sorted(map(id, result)) == sorted(map(id, candidates)), (
            f"候选对象被增删或替换{server.dump()}"
        )
        check_logs(caplog, None, server.dump())
        for body in server.requests:
            sent = body.get("documents") or body.get("texts") or []
            assert "c1" not in sent, f"用候选 id 代替了文本（L33）{server.dump()}"


# ---------------------------------------------------------------------------
# CLI: the same rules through ``memfw notes search``
# ---------------------------------------------------------------------------


def _cli_env() -> dict[str, str]:
    return {
        "no_proxy": "*",
        "NO_PROXY": "*",
        "HTTP_PROXY": "",
        "HTTPS_PROXY": "",
        "http_proxy": "",
        "https_proxy": "",
        "ALL_PROXY": "",
        "all_proxy": "",
    }


def _cli_index(tmp_path: Any, count: int) -> Any:
    root = tmp_path / "notes"
    root.mkdir()
    for i in range(count):
        (root / f"n{i:02d}.md").write_text(f"# t{i}\n\ngapprobe body {i}\n", encoding="utf-8")
    db = tmp_path / "notes.sqlite"
    proc = run_cli(["notes", "index", "--root", str(root), "--db", str(db)], env=_cli_env())
    assert proc.returncode == 0, cli_text(proc)
    return db


def _cli_search(db: Any, extra: list[str], limit: int) -> Any:
    return run_cli(
        [
            "notes",
            "search",
            "gapprobe",
            "--db",
            str(db),
            "--mode",
            "fts",
            "--limit",
            str(limit),
            *extra,
        ],
        env=_cli_env(),
        timeout=60,
    )


def _paths(proc: Any) -> tuple[list[str], list[str]]:
    try:
        doc = json.loads(proc.stdout.decode("utf-8"))
    except Exception:
        pytest.fail(f"CLI 输出不是 JSON：{cli_text(proc)}")
    return [r["path"] for r in doc.get("results", [])], list(doc.get("errors", []))


@pytest.mark.parametrize("value", ["0", "33", "-1", "abc", "", "   ", "20.0", "1.5"])
def test_cli_rejects_an_illegal_batch_size_without_a_request(tmp_path: Any, value: str) -> None:
    """L123 (refused at start) and L11 (CLI shares the defaults): non-zero exit, zero requests."""
    db = _cli_index(tmp_path, 3)
    base = ["--rerank-backend", "llama.cpp", "--rerank-candidates", "3", "--rerank-timeout", "5"]
    # control: the same command with a legal value must run, otherwise a
    # non-zero exit below could come from an unknown option, not from L123.
    with ScriptServer([auto_reverse("llama.cpp")]) as control:
        ok = _cli_search(
            db, ["--rerank-endpoint", control.url, *base, "--rerank-batch-size", "20"], 3
        )
        assert ok.returncode == 0 and control.requests, (
            f"对照组（--rerank-batch-size 20）没有正常运行：{cli_text(ok)}{control.dump()}"
        )
    with ScriptServer([auto_reverse("llama.cpp")]) as server:
        proc = _cli_search(
            db, ["--rerank-endpoint", server.url, *base, "--rerank-batch-size", value], 3
        )
        assert proc.returncode != 0, (
            f"--rerank-batch-size {value!r} 被接受了（L123）{server.dump()}"
        )
        assert server.requests == [], f"拒绝前已经发了请求{server.dump()}"


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    ("extra", "expected"), [([], [20, 5]), (["--rerank-batch-size", "7"], [7, 7, 7, 4])]
)
def test_cli_batch_size_default_and_explicit(
    tmp_path: Any, backend: str, extra: list[str], expected: list[int]
) -> None:
    """L123-L125: the CLI default is 20 (option absent) and an explicit value cuts the batches."""
    db = _cli_index(tmp_path, 25)
    with ScriptServer([auto_reverse(backend)]) as server:
        proc = _cli_search(
            db,
            [
                "--rerank-endpoint",
                server.url,
                "--rerank-backend",
                backend,
                "--rerank-candidates",
                "25",
                "--rerank-timeout",
                "5",
                *extra,
            ],
            25,
        )
        assert proc.returncode == 0, cli_text(proc)
        field = "texts" if backend == "tei" else "documents"
        sizes = [len(b.get(field, [])) for b in server.requests]
        assert sizes == expected, f"CLI 切批不对：{sizes}{server.dump()}"


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("kind", ["control", INVALID, ERROR])
def test_cli_errors_field_carries_only_the_fixed_code(
    tmp_path: Any, backend: str, kind: str
) -> None:
    """L99, L103, L131-L133 through the CLI: original order, ``errors`` == [code], no leak.

    The control (valid reversing answer) proves the backend is wired: order
    changes and ``errors`` is empty.
    """
    db = _cli_index(tmp_path, 3)
    plain = _cli_search(db, [], 3)
    assert plain.returncode == 0, cli_text(plain)
    plain_paths, _ = _paths(plain)
    step = auto_reverse(backend) if kind == "control" else failing_step(kind, backend)
    with ScriptServer([step]) as server:
        proc = _cli_search(
            db,
            [
                "--rerank-endpoint",
                server.url,
                "--rerank-backend",
                backend,
                "--rerank-candidates",
                "3",
                "--rerank-timeout",
                "1",
            ],
            3,
        )
        assert proc.returncode == 0, cli_text(proc)
        paths, errors = _paths(proc)
        out = (proc.stdout + proc.stderr).decode("utf-8", "replace")
        assert RESP_MARK not in out, f"CLI 输出泄露了服务响应内容{server.dump()}"
        if kind == "control":
            assert paths == list(reversed(plain_paths)) and errors == [], (
                f"有效响应没生效：{paths} errors={errors}{server.dump()}"
            )
        else:
            assert paths == plain_paths, f"没有回原顺序：{paths} vs {plain_paths}{server.dump()}"
            assert errors == [kind], f"errors 应恰好为 [{kind!r}]，实际 {errors!r}{server.dump()}"

"""Helpers for the ``rerank-default-llamacpp`` acceptance suite (0.8.0, A2.10).

Black box: everything here drives the *published* surface only --

* ``memfw.retrieval.rerank.HttpReranker`` and ``rerank_for_tier``
  (library constructor and public pipeline);
* ``memfw.notes.retrieval.HttpRerankerProvider`` and ``NoteHit``
  (notes-layer adapter);
* the CLI ``memfw notes search`` / ``memfw notes index``;
* the stdio MCP server whose ``--help`` names itself ``memfw-notes-mcp``
  (started as ``python -m memfw.notes.mcp``).

Names were learnt from ``dir()``, ``inspect.signature`` and ``--help`` only.
No implementation source was opened.

The module name carries a ``_rrdefault_`` prefix so it cannot collide with the
helpers of any other acceptance suite on ``sys.path``.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

# ---------------------------------------------------------------------------
# contract vocabulary (rerank-http-v1.md §2.2 / §2.3)
# ---------------------------------------------------------------------------

#: Jina/QMD/llama.cpp body: exactly these keys (§2.3).
JINA_KEYS = frozenset({"model", "query", "documents", "top_n"})
#: TEI body: exactly these keys (§2.2, §2.1.5).
TEI_KEYS = frozenset({"query", "texts"})

#: A made-up query word; it occurs in no real text.
QUERY_WORD = "zorblexq"

#: Proxy variables that must never reach a child process.
PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
)

_WEIGHT = re.compile(r"w=(\d+)")


def weight_of(text: str) -> int:
    """The synthetic relevance a fake service assigns to a document.

    Every synthetic document carries ``w=<n>``; the fake service scores it
    ``n``.  The scores depend only on the text, never on the position, so a
    multi-batch call has a well defined global order (higher ``n`` first).
    """
    match = _WEIGHT.search(text or "")
    return int(match.group(1)) if match else 0


# ---------------------------------------------------------------------------
# a recording fake rerank service
# ---------------------------------------------------------------------------


@dataclass
class Seen:
    """One request the fake service received."""

    path: str
    method: str
    body: Any
    raw: bytes

    def describe(self) -> str:
        return f"{self.method} {self.path} body={self.raw.decode('utf-8', 'replace')}"


@dataclass
class FakeRerankService:
    """A loopback-only fake that speaks exactly one dialect.

    ``dialect`` is ``"jina"`` (llama.cpp ``/v1/rerank``: object with
    ``results`` of ``{index, relevance_score}``) or ``"tei"`` (bare array of
    ``{index, score}``).  A request whose body does not have *exactly* the key
    set of that dialect is answered with HTTP 422, so a wrong wire format can
    never be mistaken for a working rerank (contract §7.10).

    Every request's path and raw body is recorded, whatever the answer.
    """

    dialect: str = "jina"
    seen: list[Seen] = field(default_factory=list)
    _server: ThreadingHTTPServer | None = None
    _thread: threading.Thread | None = None

    def start(self) -> FakeRerankService:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                return

            def _reply(self, status: int, payload: Any) -> None:
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                outer.seen.append(Seen(self.path, "GET", None, b""))
                self._reply(404, {"error": "not here"})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode("utf-8") or "null")
                except Exception:
                    body = None
                outer.seen.append(Seen(self.path, "POST", body, raw))
                if not isinstance(body, dict):
                    self._reply(400, {"error": "not a json object"})
                    return
                keys = set(body)
                if outer.dialect == "jina":
                    docs = body.get("documents")
                    if keys != JINA_KEYS or not isinstance(docs, list):
                        self._reply(422, {"error": "not a jina body"})
                        return
                    rows = [
                        {"index": i, "relevance_score": float(weight_of(str(d)))}
                        for i, d in enumerate(docs)
                    ]
                    rows.reverse()  # array order carries no meaning (§2.3)
                    self._reply(200, {"results": rows, "model": "fake"})
                else:
                    docs = body.get("texts")
                    if keys != TEI_KEYS or not isinstance(docs, list):
                        self._reply(422, {"error": "not a tei body"})
                        return
                    rows = [
                        {"index": i, "score": float(weight_of(str(d)))} for i, d in enumerate(docs)
                    ]
                    rows.reverse()
                    self._reply(200, rows)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    @property
    def base_url(self) -> str:
        assert self._server is not None, "fake service not started"
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def url(self, path: str) -> str:
        return self.base_url + path

    def dump(self) -> str:
        """Every request seen, for assertion messages (CONVENTIONS §6.1)."""
        if not self.seen:
            return "（假服务没有收到任何请求）"
        return "\n".join(f"  #{i}: {s.describe()}" for i, s in enumerate(self.seen))


# ---------------------------------------------------------------------------
# wire-format assertions (rerank-http-v1.md §1.6, §2.1, §2.2, §2.3)
# ---------------------------------------------------------------------------


def assert_jina_requests(
    service: FakeRerankService,
    *,
    path: str,
    query: str,
    batches: Sequence[int],
    model: str | None = None,
) -> None:
    """Every request is a Jina body at exactly ``path`` with the given batches."""
    where = service.dump()
    assert [s.path for s in service.seen] == [path] * len(batches), (
        f"请求路径或次数不对（契约 §1.6 端点原样使用；期望 {len(batches)} 次 POST {path}）：\n"
        f"{where}"
    )
    for i, (seen, size) in enumerate(zip(service.seen, batches, strict=False)):
        body = seen.body
        assert isinstance(body, dict), f"第 {i} 个请求体不是 JSON 对象：\n{where}"
        assert set(body) == set(JINA_KEYS), (
            f"第 {i} 个请求体的字段不是恰好 model/query/documents/top_n"
            f"（契约 §2.3、§2.1.5），实际 {sorted(body)}：\n{where}"
        )
        assert body["query"] == query, f"query 不对：\n{where}"
        assert isinstance(body["documents"], list) and len(body["documents"]) == size, (
            f"第 {i} 批 documents 数应为 {size}：\n{where}"
        )
        assert body["top_n"] == size and type(body["top_n"]) is int, (
            f"第 {i} 批 top_n 应等于该批候选数 {size}（契约 §2.1.4、§5.3）：\n{where}"
        )
        assert isinstance(body["model"], str) and body["model"], f"model 不是非空字符串：\n{where}"
        if model is not None:
            assert body["model"] == model, f"model 应为配置值 {model!r}：\n{where}"


def assert_tei_requests(
    service: FakeRerankService,
    *,
    path: str,
    query: str,
    batches: Sequence[int],
) -> None:
    """Every request is a TEI body at exactly ``path`` with the given batches."""
    where = service.dump()
    assert [s.path for s in service.seen] == [path] * len(batches), (
        f"请求路径或次数不对（契约 §1.6；期望 {len(batches)} 次 POST {path}）：\n{where}"
    )
    for i, (seen, size) in enumerate(zip(service.seen, batches, strict=False)):
        body = seen.body
        assert isinstance(body, dict), f"第 {i} 个请求体不是 JSON 对象：\n{where}"
        assert set(body) == set(TEI_KEYS), (
            f"第 {i} 个 TEI 请求体应恰好是 query/texts，不得带 top_n/documents/model"
            f"（契约 §2.2、§2.1.5），实际 {sorted(body)}：\n{where}"
        )
        assert body["query"] == query, f"query 不对：\n{where}"
        assert isinstance(body["texts"], list) and len(body["texts"]) == size, (
            f"第 {i} 批 texts 数应为 {size}：\n{where}"
        )


def sent_documents(service: FakeRerankService) -> list[str]:
    out: list[str] = []
    for seen in service.seen:
        body = seen.body if isinstance(seen.body, dict) else {}
        out.extend(body.get("documents") or body.get("texts") or [])
    return out


# ---------------------------------------------------------------------------
# library surface
# ---------------------------------------------------------------------------


def require_module(name: str, *, why: str) -> Any:
    try:
        return __import__(name, fromlist=["__name__"])
    except Exception as exc:  # pragma: no cover - depends on the ref
        pytest.fail(f"{name} 不可导入：{why}\n{type(exc).__name__}: {exc}")


def require_attr(module: Any, name: str, *, why: str) -> Any:
    value = getattr(module, name, None)
    if value is None:
        pytest.fail(f"{module.__name__} 上没有公开的 {name}：{why}")
    return value


def rerank_module() -> Any:
    return require_module(
        "memfw.retrieval.rerank",
        why="契约 rerank-http-v1.md §1.2/§1.3 的库入口在 memfw.retrieval.rerank",
    )


def http_reranker_cls() -> Any:
    return require_attr(
        rerank_module(),
        "HttpReranker",
        why="契约 §1.3 的『库构造器』；本 ref 没有 HTTP rerank 适配器",
    )


def provider_module() -> Any:
    return require_module(
        "memfw.notes.retrieval",
        why="契约 §1.3 的『通用 Mapping 适配器』/ notes 层 provider",
    )


def provider_cls() -> Any:
    return require_attr(
        provider_module(),
        "HttpRerankerProvider",
        why="契约 §1.3 的 notes 层 rerank 适配器",
    )


def require_backend_param(cls: Any) -> None:
    """The constructor must accept ``backend`` (contract §1.4).

    Without this precondition a constructor that does not know ``backend``
    would "reject" every value with ``TypeError: unexpected keyword`` and the
    rejection tests would pass for the wrong reason.
    """
    params = inspect.signature(cls.__init__).parameters
    if "backend" not in params:
        pytest.fail(
            f"{cls.__module__}.{cls.__name__} 的构造器没有 backend 参数"
            f"（契约 §1.4 要求 backend 取 llama.cpp/tei）；实际参数 {list(params)}"
        )


def require_api_format_param(cls: Any) -> None:
    params = inspect.signature(cls.__init__).parameters
    if "api_format" not in params:
        pytest.fail(
            f"{cls.__module__}.{cls.__name__} 的构造器没有 api_format 参数"
            f"（契约 §1.5 的旧线格式开关）；实际参数 {list(params)}"
        )


def backend_default(cls: Any) -> Any:
    return inspect.signature(cls.__init__).parameters["backend"].default


def make_candidates(count: int) -> list[dict[str, Any]]:
    """Synthetic Mapping candidates; weight ``i`` so the rerank reverses them."""
    return [{"id": f"cand-{i:02d}", "text": f"synthetic passage {i} w={i}"} for i in range(count)]


def ids(rows: Sequence[Any]) -> list[Any]:
    return [row["id"] for row in rows]


def expected_by_weight(rows: Sequence[dict[str, Any]]) -> list[Any]:
    return [r["id"] for r in sorted(rows, key=lambda r: -weight_of(r["text"]))]


def make_hits(count: int) -> list[Any]:
    """Synthetic ``NoteHit`` candidates for the notes-layer provider."""
    hit_cls = require_attr(provider_module(), "NoteHit", why="notes 层候选类型")
    return [
        hit_cls(
            path=f"fake/n{i}.md",
            title=f"T{i}",
            heading=f"H{i}",
            content=f"synthetic note body {i} w={i}",
            score=1.0 - 0.01 * i,
            rank=i + 1,
            source="fts",
        )
        for i in range(count)
    ]


# ---------------------------------------------------------------------------
# child processes (CLI and MCP)
# ---------------------------------------------------------------------------

#: Installed in every child before memfw is imported: only loopback (and
#: AF_UNIX) connections are allowed, a remote name is never resolved.  The
#: in-process socket fixture cannot reach a child, so the child guards itself.
_CHILD_GUARD = r"""
import socket as _s
_rc, _rce, _cc, _ga = _s.socket.connect, _s.socket.connect_ex, _s.create_connection, _s.getaddrinfo
def _lb(h):
    h = str(h)
    return h.startswith("127.") or h in ("::1", "0:0:0:0:0:0:0:1", "localhost")
def _host(a):
    return a[0] if isinstance(a, tuple) else a
def _connect(self, a):
    if self.family in (_s.AF_INET, _s.AF_INET6) and not _lb(_host(a)):
        raise OSError("acceptance guard: non-loopback connection refused")
    return _rc(self, a)
def _connect_ex(self, a):
    if self.family in (_s.AF_INET, _s.AF_INET6) and not _lb(_host(a)):
        raise OSError("acceptance guard: non-loopback connection refused")
    return _rce(self, a)
def _create_connection(a, *args, **kw):
    if not _lb(_host(a)):
        raise OSError("acceptance guard: non-loopback connection refused")
    return _cc(a, *args, **kw)
def _getaddrinfo(host, *args, **kw):
    import ipaddress
    if host is not None and not _lb(host):
        try:
            ipaddress.ip_address(str(host))
        except ValueError:
            raise OSError("acceptance guard: remote name resolution refused")
    return _ga(host, *args, **kw)
_s.socket.connect = _connect
_s.socket.connect_ex = _connect_ex
_s.create_connection = _create_connection
_s.getaddrinfo = _getaddrinfo
"""

_CLI_BOOTSTRAP = _CHILD_GUARD + "\nimport sys\nfrom memfw.cli import app\nsys.exit(app())\n"

_MCP_BOOTSTRAP = (
    _CHILD_GUARD
    + "\nimport runpy, sys\nsys.argv[0] = 'memfw-notes-mcp'\n"
    + "runpy.run_module('memfw.notes.mcp', run_name='__main__', alter_sys=False)\n"
)


def child_env(home: Path) -> dict[str, str]:
    env = dict(os.environ)
    for name in PROXY_VARS:
        env.pop(name, None)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    env.pop("MEMFW_EMBEDDING_ALLOW_REMOTE", None)
    env.pop("MEMFW_FORCE_FALLBACK", None)
    env["PYTHONWARNINGS"] = "ignore"
    env["NO_COLOR"] = "1"
    env["TERM"] = "dumb"
    env["COLUMNS"] = "80"
    home.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(home)
    return env


def run_cli(
    args: Sequence[str], *, home: Path, cwd: Path, timeout: float = 120.0
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-W", "ignore", "-c", _CLI_BOOTSTRAP, *[str(a) for a in args]],
        cwd=str(cwd),
        env=child_env(home),
        capture_output=True,
        timeout=timeout,
    )


def proc_text(proc: subprocess.CompletedProcess, limit: int = 3000) -> str:
    raw = (proc.stdout + b"\n--- stderr ---\n" + proc.stderr).decode("utf-8", "replace")
    return f"exit={proc.returncode}\n" + raw[-limit:]


def cli_help(args: Sequence[str], *, home: Path, cwd: Path) -> str:
    proc = run_cli([*args, "--help"], home=home, cwd=cwd)
    return proc.stdout.decode("utf-8", "replace") + proc.stderr.decode("utf-8", "replace")


def build_notes(tmp_path: Path, count: int = 3) -> Path:
    """A synthetic Markdown tree; note ``n<i>`` carries weight ``i``."""
    root = tmp_path / "notes"
    root.mkdir()
    for i in range(count):
        (root / f"n{i}.md").write_text(
            f"# made-up title {i}\n\n{QUERY_WORD} synthetic passage {i} w={i}\n",
            encoding="utf-8",
        )
    return root


@dataclass
class NotesFixture:
    root: Path
    db: Path
    home: Path
    cwd: Path


def index_notes(tmp_path: Path, count: int = 3) -> NotesFixture:
    root = build_notes(tmp_path, count)
    db = tmp_path / "notes.sqlite"
    home = tmp_path / "home"
    proc = run_cli(
        ["notes", "index", "--root", str(root), "--db", str(db)], home=home, cwd=tmp_path
    )
    assert proc.returncode == 0, "memfw notes index 失败：\n" + proc_text(proc)
    return NotesFixture(root=root, db=db, home=home, cwd=tmp_path)


def search_args(nf: NotesFixture, *extra: str) -> list[str]:
    return [
        "notes",
        "search",
        QUERY_WORD,
        "--db",
        str(nf.db),
        "--limit",
        "5",
        "--mode",
        "hybrid",
        *extra,
    ]


def result_paths(stdout: bytes) -> list[str]:
    doc = json.loads(stdout.decode("utf-8"))
    return [row["path"] for row in doc["results"]]


def require_cli_option(nf: NotesFixture, option: str, *, why: str) -> None:
    text = cli_help(["notes", "search"], home=nf.home, cwd=nf.cwd)
    if option not in text:
        pytest.fail(
            f"memfw notes search --help 里没有 {option}：{why}\n--help 末尾：\n{text[-1500:]}"
        )


# -- MCP -----------------------------------------------------------------------


@dataclass
class McpRun:
    proc: subprocess.CompletedProcess
    responses: dict[Any, dict[str, Any]]

    def text(self) -> str:
        return proc_text(self.proc)


def run_mcp(
    nf: NotesFixture,
    server_args: Sequence[str],
    calls: Sequence[dict[str, Any]],
    *,
    timeout: float = 120.0,
) -> McpRun:
    """Drive the stdio MCP server: initialize, then one tools/call per item.

    Framing is newline-delimited JSON-RPC 2.0; the server exits at EOF.
    """
    lines = [
        {
            "jsonrpc": "2.0",
            "id": "init",
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "acceptance", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    ]
    for n, arguments in enumerate(calls):
        lines.append(
            {
                "jsonrpc": "2.0",
                "id": f"call-{n}",
                "method": "tools/call",
                "params": {"name": "notes_search", "arguments": arguments},
            }
        )
    payload = "".join(json.dumps(line) + "\n" for line in lines).encode("utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            "-W",
            "ignore",
            "-c",
            _MCP_BOOTSTRAP,
            "--root",
            str(nf.root),
            "--db",
            str(nf.db),
            *[str(a) for a in server_args],
        ],
        cwd=str(nf.cwd),
        env=child_env(nf.home),
        input=payload,
        capture_output=True,
        timeout=timeout,
    )
    responses: dict[Any, dict[str, Any]] = {}
    for raw in proc.stdout.decode("utf-8", "replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        if isinstance(msg, dict) and "id" in msg:
            responses[msg["id"]] = msg
    return McpRun(proc=proc, responses=responses)


def mcp_search_payload(run: McpRun, call_id: str) -> dict[str, Any]:
    msg = run.responses.get(call_id)
    assert msg is not None, f"MCP 没有回应 {call_id}：\n{run.text()}"
    assert "result" in msg, f"MCP {call_id} 返回错误：{msg}\n{run.text()}"
    result = msg["result"]
    assert not result.get("isError"), f"MCP {call_id} isError：{result}"
    texts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
    assert texts, f"MCP {call_id} 没有 text 内容：{result}"
    return json.loads(texts[0])


def require_mcp_option(nf: NotesFixture, option: str, *, why: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", _MCP_BOOTSTRAP, "--help"],
        cwd=str(nf.cwd),
        env=child_env(nf.home),
        capture_output=True,
        timeout=60,
    )
    text = proc.stdout.decode("utf-8", "replace") + proc.stderr.decode("utf-8", "replace")
    if proc.returncode != 0 or "memfw-notes-mcp" not in text and "usage" not in text.lower():
        pytest.fail(
            "无法以子进程启动 memfw-notes-mcp（python -m memfw.notes.mcp --help）：\n"
            f"{proc_text(proc)}"
        )
    if option not in text:
        pytest.fail(f"memfw-notes-mcp --help 里没有 {option}：{why}\n--help：\n{text[-1500:]}")

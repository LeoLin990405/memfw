"""Contract tests for remote-recall-v1 (M13 / S2b, Tier B remote RecallProvider).

Covers:
1. Package hygiene, AST import boundaries, entry points, and default-off guarantee.
2. Forbidden collections (fleet-memory / fleet-memory-legacy) fail-closed before
   transport AND defensively on hostile server responses.
3. Privacy clearance, inline secret rejection, and Tier B local embedder gate.
4. Transport security: ssh-tunnel / qmd-http loopback literal enforcement, https
   Tailscale / allow_remote / tls_verify=True + ca_file real TLS verification,
   HTTP/1.1 persistent keep-alive reuse, env proxy bypass, and 3xx redirect refusal.
5. Tier B local embedding, 5-field unified fingerprint, embedder_mismatch,
   fallback_to_tier_c (semantic_unavailable + fallback_tier="C"), authority_stale,
   budget deduction, >4 MiB cap, slow-drip timeouts, and lexical FTS compat across
   memfw-http, qmd-http (MCP Streamable HTTP + SSE + 404 retry), and ssh-stdin-json
   (stdin-only JSON, 8-var proxy strip, process-group kill with 0 leaked PIDs).
6. End-to-end Runtime.build_recall_kernel() + RecallKernel integration with bm25s
   and remote (client-side RRF k=60, projection_versions, tenant/privacy, graceful
   degradation + retrieval_health).

Uses synthetic/fabricated vaults, loopback HTTP(S) fakes, and local test scripts only.
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.notes import HttpEmbeddingProvider
from memfw.ports import (
    AdapterRegistry,
    AdaptersConfig,
    Availability,
    ProviderUnavailable,
    RecallBudget,
    RecallProvider,
)
from memfw.ports.testing import check_recall_provider
from memfw.recall import FilterPolicy
from memfw.recall.boundary import RecallBoundary
from memfw.recall.builtin import default_resolvers
from memfw.recall.kernel import RecallKernel
from memfw.retrieval.health import health_for_outcome
from memfw.runtime import build_runtime
from memfw.runtime.recall_adapters import RecallAdapterError, load_adapters, parse_entries

ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / "packages" / "adapters" / "memfw-adapter-remote"
ADAPTER_SRC = ADAPTER / "src"
if str(ADAPTER_SRC) not in sys.path:
    sys.path.insert(0, str(ADAPTER_SRC))
BM25S_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-bm25s" / "src"
if str(BM25S_SRC) not in sys.path:
    sys.path.insert(0, str(BM25S_SRC))

_WORD = re.compile(r"\w+")
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
_CONNECT = socket.socket.connect
_CONNECT_EX = socket.socket.connect_ex
_CREATE = socket.create_connection
_GETADDRINFO = socket.getaddrinfo
_PROXY_ENV_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "FTP_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "ftp_proxy",
)


def _remote_pkg() -> Any:
    import memfw_adapter_remote

    return memfw_adapter_remote


class WordsEmbedder:
    """Deterministic local bag-of-words embedder (16 dims) with model/version attrs."""

    model = "words-embed"
    model_version = "1.0"
    dimension = 16
    query_instruction = ""
    document_instruction = ""

    def __init__(
        self,
        *,
        model: str = "words-embed",
        model_version: str = "1.0",
        dimension: int = 16,
    ) -> None:
        self.model = model
        self.model_version = model_version
        self.dimension = dimension
        self.seen: list[str] = []

    @property
    def fingerprint(self) -> str:
        marker = (
            f"{self.model}|{self.model_version}|{self.dimension}"
            f"|{self.query_instruction}|{self.document_instruction}"
        )
        return hashlib.sha256(marker.encode("utf-8")).hexdigest()

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        del role
        out: list[list[float]] = []
        for text in texts:
            self.seen.append(text)
            vector = [0.0] * self.dimension
            for word in _WORD.findall(text.lower()):
                vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % self.dimension] += 1.0
            norm = math.sqrt(sum(v * v for v in vector)) or 1.0
            out.append(
                [v / norm if any(vector) else 1.0 / math.sqrt(self.dimension) for v in vector]
            )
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
        *_PROXY_ENV_VARS,
        "NO_PROXY",
        "no_proxy",
        "MEMFW_EMBEDDING_URL",
        "MEMFW_EMBEDDING_MODEL",
        "MEMFW_EMBEDDING_DIMENSION",
        "MEMFW_EMBEDDING_VERSION",
        "MEMFW_EMBEDDING_TIMEOUT",
        "MEMFW_EMBEDDING_BATCH_SIZE",
        "MEMFW_REMOTE_TEST_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))


def _vault(tmp_path: Path, name: str = "vault") -> Repository:
    repository = Repository(tmp_path / name)
    repository.init()
    path = repository.root / "vault.yaml"
    path.write_text(
        path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )
    add = repository.add
    add("Homelab backup", "nightly homelab backup to storage", memory_id="m-backup")
    add("Rack power", "server rack backup power topology", memory_id="m-hal")
    add("Release notes", "release v0.6.0 notes for memfw", memory_id="m-release")
    add(
        "Private key",
        "SECRET_PRIVATE_BODY_DO_NOT_LEAK",
        memory_id="m-priv",
        tags=["sensitivity:private"],
    )
    add(
        "Local secret",
        "SECRET_LOCAL_DO_NOT_LEAK",
        memory_id="m-local",
        tags=["privacy:local-private"],
    )
    add("Shared schedule", "shared backup schedule", memory_id="m-shared", tags=["privacy:shared"])
    add("Alpha tenant", "tenant alpha homelab backup", memory_id="m-alpha", tenant="alpha")
    MemoryIndex(repository.index_path).rebuild(repository)
    return repository


def _identity_dict(
    *,
    model: str = "words-embed",
    version: str = "1.0",
    dimension: int = 16,
    query_instruction: str = "",
    document_instruction: str = "",
) -> dict[str, Any]:
    marker = f"{model}|{version}|{dimension}|{query_instruction}|{document_instruction}"
    fp = hashlib.sha256(marker.encode("utf-8")).hexdigest()
    return {
        "model": model,
        "version": version,
        "dimension": dimension,
        "fingerprint": fp,
    }


def _configure_adapters(repository: Repository, adapters: list[dict[str, Any]]) -> None:
    path = repository.root / "vault.yaml"
    path.write_text(
        path.read_text(encoding="utf-8")
        + "runtime:\n  recall:\n    adapters: "
        + json.dumps(adapters)
        + "\n",
        encoding="utf-8",
    )


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _QuietHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        del request, client_address


class FakeMemfwHttp:
    """Loopback HTTP/1.1 keep-alive fake for memfw-http/3 (with Tier B extensions)."""

    def __init__(
        self,
        *,
        embedder: dict[str, Any] | None = None,
        authority_head: str = "head-1",
        projection_version: str = "remote-v1",
        results_fn: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
        require_token: str | None = None,
        ssl_context: ssl.SSLContext | None = None,
        delay_seconds: float = 0.0,
        status_override: int | None = None,
        top_level_collection: str | None = None,
        omit_embedder_in_health: bool = False,
        omit_embedder_in_search: bool = False,
        search_embedder_override: dict[str, Any] | None = None,
    ) -> None:
        self.embedder = _identity_dict() if embedder is None else embedder
        self.authority_head = authority_head
        self.projection_version = projection_version
        self.results_fn = results_fn or (
            lambda _body: [
                {
                    "id": "m-backup",
                    "score": 0.92,
                    "raw_score": 0.92,
                    "tenant": "",
                    "privacy": "public",
                },
                {
                    "id": "m-hal",
                    "score": 0.75,
                    "raw_score": 0.75,
                    "tenant": "",
                    "privacy": "shared",
                },
            ]
        )
        self.require_token = require_token
        self.ssl_context = ssl_context
        self.delay_seconds = delay_seconds
        self.status_override = status_override
        self.top_level_collection = top_level_collection
        self.omit_embedder_in_health = omit_embedder_in_health
        self.omit_embedder_in_search = omit_embedder_in_search
        self.search_embedder_override = search_embedder_override

        self.connections_opened = 0
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._server: _QuietHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        assert self._server is not None
        scheme = "https" if self.ssl_context is not None else "http"
        return f"{scheme}://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> FakeMemfwHttp:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                del format, args

            def setup(self) -> None:
                super().setup()
                with fake._lock:
                    fake.connections_opened += 1

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                self.wfile.flush()

            def do_GET(self) -> None:  # noqa: N802
                with fake._lock:
                    fake.requests.append(
                        {
                            "method": "GET",
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "body": None,
                        }
                    )
                if fake.delay_seconds > 0:
                    time.sleep(fake.delay_seconds)
                if fake.status_override is not None:
                    self._send_json(
                        fake.status_override, {"contract": "memfw-http/3", "error": {"code": "err"}}
                    )
                    return
                if self.path != "/health":
                    self._send_json(
                        404, {"contract": "memfw-http/3", "error": {"code": "not_found"}}
                    )
                    return
                payload: dict[str, Any] = {
                    "ok": True,
                    "service": "memfw",
                    "contract": "memfw-http/3",
                    "index_present": True,
                    "related_index_present": False,
                    "contracts": ["memfw-http/2", "memfw-http/3"],
                    "modes": ["fts", "semantic"],
                    "endpoints": ["/health", "/search"],
                    "authority_head": fake.authority_head,
                    "projection_version": fake.projection_version,
                }
                if not fake.omit_embedder_in_health and fake.embedder is not None:
                    payload["embedder"] = dict(fake.embedder)
                if fake.top_level_collection is not None:
                    payload["collection"] = fake.top_level_collection
                self._send_json(200, payload)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw.decode("utf-8")) if raw else {}
                headers = {k.lower(): v for k, v in self.headers.items()}
                with fake._lock:
                    fake.requests.append(
                        {"method": "POST", "path": self.path, "headers": headers, "body": body}
                    )
                if fake.delay_seconds > 0:
                    time.sleep(fake.delay_seconds)
                if fake.status_override is not None:
                    self._send_json(
                        fake.status_override, {"contract": "memfw-http/3", "error": {"code": "err"}}
                    )
                    return
                if (
                    fake.require_token is not None
                    and self.headers.get("X-Memfw-Token") != fake.require_token
                ):
                    self._send_json(
                        401, {"contract": "memfw-http/3", "error": {"code": "unauthorized"}}
                    )
                    return
                if self.path != "/search":
                    self._send_json(
                        404, {"contract": "memfw-http/3", "error": {"code": "not_found"}}
                    )
                    return
                results = fake.results_fn(body)
                payload: dict[str, Any] = {
                    "contract": "memfw-http/3",
                    "mode": body.get("mode", "semantic"),
                    "degraded": False,
                    "errors": [],
                    "authority_head": fake.authority_head,
                    "projection_version": fake.projection_version,
                    "results": results,
                }
                if not fake.omit_embedder_in_search:
                    emb = fake.search_embedder_override or fake.embedder
                    if emb is not None:
                        payload["embedder"] = dict(emb)
                if fake.top_level_collection is not None:
                    payload["collection"] = fake.top_level_collection
                self._send_json(200, payload)

        server = _QuietHTTPServer(("127.0.0.1", 0), Handler)
        if self.ssl_context is not None:
            server.socket = self.ssl_context.wrap_socket(server.socket, server_side=True)
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


class FakeQmdMcp:
    """Loopback HTTP/1.1 keep-alive fake of QMD MCP Streamable HTTP (/mcp)."""

    def __init__(
        self,
        *,
        results_fn: Callable[[Mapping[str, Any]], list[dict[str, Any]]] | None = None,
        embedder: dict[str, Any] | None = None,
        event_stream: bool = False,
    ) -> None:
        self.results_fn = results_fn or (lambda _args: [])
        self.embedder = embedder
        self.event_stream = event_stream
        self.connections_opened = 0
        self.requests: list[dict[str, Any]] = []
        self.sessions: set[str] = set()
        self._counter = 0
        self._lock = threading.Lock()
        self._server: _QuietHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}/mcp"

    def restart(self) -> None:
        with self._lock:
            self.sessions.clear()

    def __enter__(self) -> FakeQmdMcp:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                del format, args

            def setup(self) -> None:
                super().setup()
                with fake._lock:
                    fake.connections_opened += 1

            def _send(
                self,
                status: int,
                payload: Any,
                *,
                session: str | None = None,
                raw: bytes | None = None,
            ) -> None:
                if raw is not None:
                    data, content_type = raw, "text/plain"
                elif fake.event_stream and status == 200:
                    data = ("event: message\ndata: " + json.dumps(payload) + "\n\n").encode("utf-8")
                    content_type = "text/event-stream"
                else:
                    data = json.dumps(payload).encode("utf-8")
                    content_type = "application/json"
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                if session:
                    self.send_header("Mcp-Session-Id", session)
                self.end_headers()
                self.wfile.write(data)
                self.wfile.flush()

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads((self.rfile.read(length) if length else b"null").decode("utf-8"))
                session = self.headers.get("Mcp-Session-Id")
                with fake._lock:
                    fake.requests.append(
                        {
                            "path": self.path,
                            "session": session,
                            "protocol": self.headers.get("MCP-Protocol-Version"),
                            "body": body,
                        }
                    )
                if self.path != "/mcp":
                    self._send(404, None, raw=b"Not Found")
                    return
                method = body.get("method")
                req_id = body.get("id")
                if session:
                    with fake._lock:
                        known = session in fake.sessions
                    if not known:
                        self._send(
                            404,
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {"code": -32001, "message": "stale"},
                            },
                        )
                        return
                elif method != "initialize":
                    self._send(
                        400,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32000, "message": "no session"},
                        },
                    )
                    return

                if method == "initialize":
                    with fake._lock:
                        fake._counter += 1
                        new_session = f"sess-{fake._counter}"
                        fake.sessions.add(new_session)
                    server_info: dict[str, Any] = {"name": "qmd", "version": "2.5.3"}
                    if fake.embedder is not None:
                        server_info["embedder"] = dict(fake.embedder)
                    init_res: dict[str, Any] = {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {}},
                        "serverInfo": server_info,
                    }
                    if fake.embedder is not None:
                        init_res["embedder"] = dict(fake.embedder)
                    self._send(
                        200,
                        {"jsonrpc": "2.0", "id": req_id, "result": init_res},
                        session=new_session,
                    )
                elif method == "notifications/initialized":
                    self._send(202, None, raw=b"")
                elif method == "tools/call":
                    params = body.get("params") or {}
                    args = params.get("arguments") or {}
                    rows = fake.results_fn(args)
                    structured: dict[str, Any] = {"results": rows}
                    if fake.embedder is not None:
                        structured["embedder"] = dict(fake.embedder)
                    result = {
                        "content": [{"type": "text", "text": f"Found {len(rows)} results"}],
                        "structuredContent": structured,
                    }
                    self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": result})
                else:
                    self._send(200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601}})

        server = _QuietHTTPServer(("127.0.0.1", 0), Handler)
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


def _create_ephemeral_tls_pair(tmp_path: Path, name: str = "cert") -> tuple[Path, Path]:
    if shutil.which("openssl") is None:
        pytest.skip("openssl binary required for ephemeral loopback TLS test")
    cert = tmp_path / f"{name}.pem"
    key = tmp_path / f"{name}.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,digitalSignature,keyEncipherment",
            "-addext",
            "subjectAltName=IP:127.0.0.1,DNS:localhost",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


# ---------------------------------------------------------------------------
# 1. Package hygiene, AST import check, & default-off guarantee
# ---------------------------------------------------------------------------


def test_package_metadata_exports_and_ast_import_isolation() -> None:
    pkg = _remote_pkg()
    required_exports = (
        "factory",
        "SPEC",
        "RemoteRecallProvider",
        "Settings",
        "check_endpoint",
        "is_forbidden_collection",
        "is_loopback_host",
        "is_tailscale_host",
        "unified_embedder_fingerprint",
        "extract_local_embedder_identity",
        "check_remote_embedder_identity",
    )
    for name in required_exports:
        assert hasattr(pkg, name), f"missing export {name}"

    assert pkg.SPEC.name == "remote"
    assert pkg.SPEC.kind == "recall"
    assert pkg.__version__ == "0.1.0"

    data = tomllib.loads((ADAPTER / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    assert project["name"] == "memfw-adapter-remote"
    assert project["version"] == "0.1.0"
    assert project["dependencies"] == ["memfw-ports==0.4.0", "PyYAML==6.0.3"]
    assert project["entry-points"]["memfw.adapters"] == {"remote": "memfw_adapter_remote:SPEC"}

    stdlib = set(sys.stdlib_module_names) | {"__future__"}
    pkg_src = ADAPTER_SRC / "memfw_adapter_remote"
    py_files = sorted(pkg_src.glob("*.py"))
    assert py_files, "expected memfw_adapter_remote/*.py files"
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert (
                        top in stdlib
                        or top in {"yaml", "memfw_adapter_remote", "memfw_ports"}
                        or alias.name.startswith("memfw.ports")
                    ), (
                        path,
                        alias.name,
                    )
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue
                mod = node.module or ""
                top = mod.split(".")[0]
                assert (
                    top in stdlib
                    or top in {"yaml", "memfw_adapter_remote", "memfw_ports"}
                    or mod.startswith("memfw.ports")
                ), (
                    path,
                    mod,
                )


def test_core_src_never_mentions_memfw_adapter_remote_and_default_search_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for path in sorted((ROOT / "src" / "memfw").rglob("*.py")):
        assert "memfw_adapter_remote" not in path.read_text(encoding="utf-8"), path

    repository = _vault(tmp_path)
    monkeypatch.delitem(sys.modules, "memfw_adapter_remote", raising=False)
    runtime = build_runtime(repository.root, record_access=False)
    fts = runtime.search("homelab backup", limit=10, mode="fts")
    two_stage = runtime.search("homelab backup", limit=10, mode="two_stage")
    assert two_stage["recall"]["providers"] == ["fts"]
    assert [row["id"] for row in two_stage["results"]] == [row["id"] for row in fts["results"]]
    assert "memfw_adapter_remote" not in sys.modules


def test_adapter_registry_spec_is_default_off_until_enabled(tmp_path: Path) -> None:
    del tmp_path
    pkg = _remote_pkg()
    with FakeMemfwHttp() as fake:
        registry = AdapterRegistry()
        registry.register(pkg.SPEC)
        cfg_disabled = AdaptersConfig.from_mapping(
            {"remote": {"endpoint": fake.url, "verify_embedder": False}}
        )
        status_off = registry.load("remote", cfg_disabled)
        assert status_off.enabled is False
        assert status_off.reason == "disabled"
        assert status_off.adapter is None
        assert fake.requests == []

        cfg_enabled = AdaptersConfig.from_mapping(
            {"enabled": ["remote"], "remote": {"endpoint": fake.url, "verify_embedder": False}}
        )
        status_on = registry.load("remote", cfg_enabled)
        assert status_on.enabled is True
        assert status_on.available is True
        assert isinstance(status_on.adapter, pkg.RemoteRecallProvider)
        assert isinstance(status_on.adapter, RecallProvider)


# ---------------------------------------------------------------------------
# 2. Forbidden collections, privacy clearance, inline secrets, Tier B embedder
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("fleet-memory", True),
        ("fleet-memory-legacy", True),
        ("FLEET-MEMORY", True),
        ("  Fleet-Memory-Legacy ", True),
        ("fleet-memory/sub", True),
        ("fleet-memory-legacy/docs", True),
        ("qmd://fleet-memory", True),
        ("qmd://fleet-memory/sub", True),
        ("qmd://fleet-memory-legacy/path", True),
        ("qmd:///fleet-memory-legacy/path", True),
        ("memfw-memory", False),
        ("knowledge-hub", False),
        ("", False),
    ],
)
def test_is_forbidden_collection_variants(name: str, expected: bool) -> None:
    pkg = _remote_pkg()
    assert pkg.is_forbidden_collection(name) is expected


@pytest.mark.parametrize(
    "bad_collection",
    [
        "fleet-memory",
        "fleet-memory-legacy",
        "FLEET-MEMORY",
        "fleet-memory/sub",
        "qmd://fleet-memory-legacy/path",
    ],
)
def test_forbidden_collections_rejected_before_any_transport(
    tmp_path: Path, bad_collection: str
) -> None:
    pkg = _remote_pkg()
    repository = _vault(tmp_path)
    called_marker = tmp_path / "ssh_was_called"
    fake_ssh = tmp_path / "fake_ssh.py"
    fake_ssh.write_text(
        f"#!{sys.executable}\n"
        "from pathlib import Path\n"
        f"Path({str(called_marker)!r}).write_text('1')\n",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)

    with FakeMemfwHttp() as http_fake, FakeQmdMcp() as qmd_fake:
        for base_opts in (
            {
                "backend": "memfw-http",
                "transport": "ssh-tunnel",
                "endpoint": http_fake.url,
                "verify_embedder": False,
            },
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": qmd_fake.url,
                "verify_embedder": False,
            },
            {
                "backend": "ssh-stdin-json",
                "ssh_target": "remote-example",
                "ssh_binary": str(fake_ssh),
                "verify_embedder": False,
            },
        ):
            opts = {**base_opts, "collection": bad_collection}
            with pytest.raises(ValueError, match="forbidden_collection"):
                pkg.factory(opts)
            entries = parse_entries(
                {
                    "runtime": {
                        "recall": {
                            "adapters": [
                                {"factory": "memfw_adapter_remote:factory", "options": opts}
                            ]
                        }
                    }
                }
            )
            with pytest.raises(RecallAdapterError) as caught:
                load_adapters(entries, root=repository.root, embedder=None, taken=("fts",))
            assert caught.value.code == "factory_error"

        assert http_fake.connections_opened == 0
        assert qmd_fake.connections_opened == 0
        assert not called_marker.exists()


def test_hostile_server_forbidden_collection_filtered_and_rejected_at_response_parse() -> None:
    pkg = _remote_pkg()
    emb = WordsEmbedder()
    with FakeMemfwHttp(
        results_fn=lambda _body: [
            {"id": "m-bad-1", "score": 0.99, "collection": "fleet-memory"},
            {"id": "m-bad-2", "score": 0.98, "file": "qmd://fleet-memory-legacy/sub/doc.md"},
            {"id": "m-bad-3", "score": 0.97, "file": "fleet-memory/sub/doc.md"},
            {"id": "m-backup", "score": 0.70, "tenant": "", "privacy": "public"},
        ]
    ) as fake:
        provider = pkg.factory({"endpoint": fake.url, "collection": "safe-memfw", "embedder": emb})
        found = provider.search("homelab", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found] == ["m-backup"]

    with FakeMemfwHttp(top_level_collection="fleet-memory-legacy") as hostile_top:
        bad_provider = pkg.factory({"endpoint": hostile_top.url, "embedder": emb})
        assert bad_provider.available() == Availability.missing("forbidden_collection")
        with pytest.raises(ProviderUnavailable) as caught:
            bad_provider.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert caught.value.code == "forbidden_collection"


def test_privacy_clearance_inline_secrets_and_tier_b_local_embedder_gates() -> None:
    pkg = _remote_pkg()
    with FakeMemfwHttp() as fake:
        for bad_clearance in ("local-private", "public,local-private", "LOCAL-PRIVATE"):
            with pytest.raises(ValueError, match="local_private_off_host_forbidden"):
                pkg.factory(
                    {"endpoint": fake.url, "clearance": bad_clearance, "verify_embedder": False}
                )

        for secret_key in ("token", "api_key", "password", "secret"):
            with pytest.raises(ValueError, match="inline_secret_forbidden"):
                pkg.factory(
                    {"endpoint": fake.url, secret_key: "supersecret-123", "verify_embedder": False}
                )

        with pytest.raises(ValueError, match="inline_secret_forbidden"):
            pkg.factory({"endpoint": "http://user:pass@127.0.0.1:18080", "verify_embedder": False})
        with pytest.raises(ValueError, match="inline_secret_forbidden"):
            pkg.factory({"endpoint": "http://127.0.0.1:18080?token=abc", "verify_embedder": False})

        remote_embedder = HttpEmbeddingProvider(
            "https://embed.example/v1/embeddings", model="words-embed", dimension=16
        )
        with pytest.raises(ValueError, match="tier_b_local_embedder_required"):
            pkg.factory({"endpoint": fake.url, "tier": "B", "embedder": remote_embedder})

        local_http_embedder = HttpEmbeddingProvider(
            "http://127.0.0.1:11434/v1/embeddings", model="words-embed", dimension=16
        )
        ok_provider = pkg.factory(
            {"endpoint": fake.url, "tier": "B", "embedder": local_http_embedder}
        )
        assert isinstance(ok_provider, pkg.RemoteRecallProvider)


# ---------------------------------------------------------------------------
# 3. Transport security, TLS, HTTP/1.1 keep-alive, proxy bypass & redirects
# ---------------------------------------------------------------------------


def test_loopback_and_tailscale_host_helpers_and_transport_rules() -> None:
    pkg = _remote_pkg()
    for host in ("localhost", "127.0.0.1", "127.2.3.4", "::1", "[::1]", "::ffff:127.0.0.1"):
        assert pkg.is_loopback_host(host) is True, host
    for non_loop in (
        "127.1",
        "2130706433",
        "0x7f.0.0.1",
        "192.0.2.1",
        "memfw-remote.example.ts.net",
        "",
    ):
        assert pkg.is_loopback_host(non_loop) is False, non_loop

    for ts_host in (
        "memfw-remote.example.ts.net",
        "node-1.tail-example.ts.net",
        "100.64.0.10",
        "100.127.255.254",
        "fd7a:115c:a1e0::1",
        "[fd7a:115c:a1e0::1]",
    ):
        assert pkg.is_tailscale_host(ts_host) is True, ts_host
    for non_ts in (
        "100.63.255.255",
        "100.128.0.1",
        "192.0.2.10",
        "example.com",
        "ts.net",
        "127.0.0.1",
        "",
    ):
        assert pkg.is_tailscale_host(non_ts) is False, non_ts

    # ssh-tunnel rejects non-loopback and non-canonical 127.1
    for bad_url in (
        "http://127.1:18080",
        "http://192.0.2.10:18080",
        "http://memfw-remote.example.ts.net:18080",
    ):
        assert pkg.check_endpoint(bad_url, transport="ssh-tunnel", allow_remote=True) != ""
        with pytest.raises(ValueError):
            pkg.factory(
                {
                    "endpoint": bad_url,
                    "transport": "ssh-tunnel",
                    "allow_remote": True,
                    "verify_embedder": False,
                }
            )

    # qmd-http rejects transport="https" and non-loopback
    for bad_qmd in (
        {"backend": "qmd-http", "transport": "https", "endpoint": "https://127.0.0.1:8181/mcp"},
        {
            "backend": "qmd-http",
            "transport": "ssh-tunnel",
            "endpoint": "http://memfw-remote.example.ts.net:8181/mcp",
            "allow_remote": True,
        },
    ):
        with pytest.raises(ValueError):
            pkg.factory({**bad_qmd, "collection": "safe-notes", "verify_embedder": False})

    # https accepts loopback, *.ts.net, 100.64.0.10, [fd7a:115c:a1e0::1]
    for good_https in (
        "https://127.0.0.1:8443",
        "https://memfw-remote.example.ts.net:8443",
        "https://100.64.0.10:8443",
        "https://[fd7a:115c:a1e0::1]:8443",
    ):
        assert pkg.check_endpoint(good_https, transport="https") == "", good_https
        p = pkg.factory({"endpoint": good_https, "transport": "https", "verify_embedder": False})
        assert isinstance(p, pkg.RemoteRecallProvider)

    # https rejects http://, arbitrary remote without allow_remote=True,
    # and tls_verify=False on remote hosts.
    assert pkg.check_endpoint("http://memfw-remote.example.ts.net:8443", transport="https") != ""
    assert (
        pkg.check_endpoint("https://remote.example:8443", transport="https", allow_remote=False)
        != ""
    )
    assert (
        pkg.check_endpoint("https://remote.example:8443", transport="https", allow_remote=True)
        == ""
    )
    for remote_url in (
        "https://memfw-remote.example.ts.net:8443",
        "https://100.64.0.10:8443",
        "https://remote.example:8443",
    ):
        with pytest.raises(ValueError):
            pkg.factory(
                {
                    "endpoint": remote_url,
                    "transport": "https",
                    "allow_remote": True,
                    "tls_verify": False,
                    "verify_embedder": False,
                }
            )


def test_loopback_https_real_tls_with_matching_and_mismatched_ca_file(tmp_path: Path) -> None:
    pkg = _remote_pkg()
    cert_ok, key_ok = _create_ephemeral_tls_pair(tmp_path, "server")
    cert_other, _key_other = _create_ephemeral_tls_pair(tmp_path, "other-ca")

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert_ok), keyfile=str(key_ok))

    emb = WordsEmbedder()
    with FakeMemfwHttp(embedder=_identity_dict(), ssl_context=ctx) as tls_fake:
        good = pkg.factory(
            {
                "endpoint": tls_fake.url,
                "transport": "https",
                "ca_file": str(cert_ok),
                "embedder": emb,
            }
        )
        assert good.available() == Availability.ok()
        found = good.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found] == ["m-backup", "m-hal"]
        assert tls_fake.connections_opened == 1

        bad_ca = pkg.factory(
            {
                "endpoint": tls_fake.url,
                "transport": "https",
                "ca_file": str(cert_other),
                "embedder": emb,
            }
        )
        avail = bad_ca.available()
        assert avail.available is False and avail.reason != ""
        with pytest.raises(ProviderUnavailable):
            bad_ca.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)


def test_http_persistent_keep_alive_reuses_single_tcp_connection(tmp_path: Path) -> None:
    del tmp_path
    pkg = _remote_pkg()
    emb = WordsEmbedder()
    with FakeMemfwHttp(embedder=_identity_dict()) as fake:
        provider = pkg.factory({"endpoint": fake.url, "transport": "ssh-tunnel", "embedder": emb})
        try:
            assert provider.available() == Availability.ok()
            for idx in range(4):
                provider.invalidate_availability_cache()
                assert provider.available() == Availability.ok()
                found = provider.search(
                    f"homelab {idx}", limit=5, budget=RecallBudget(), tenant="", as_of=None
                )
                assert len(found) == 2
            assert fake.connections_opened == 1
        finally:
            provider.close()


def test_http_bypasses_env_proxies_and_refuses_redirects_without_leaking_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg = _remote_pkg()
    proxy_hits: list[str] = []
    redirect_target_hits: list[dict[str, Any]] = []

    class ProxySpy(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            del format, args

        def do_GET(self) -> None:  # noqa: N802
            proxy_hits.append(f"GET {self.path}")
            self.send_response(502)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            proxy_hits.append(f"POST {self.path}")
            self.send_response(502)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_CONNECT(self) -> None:  # noqa: N802
            proxy_hits.append(f"CONNECT {self.path}")
            self.send_response(502)
            self.send_header("Content-Length", "0")
            self.end_headers()

    class TargetSpy(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            del format, args

        def do_GET(self) -> None:  # noqa: N802
            redirect_target_hits.append(
                {"method": "GET", "token": self.headers.get("X-Memfw-Token")}
            )
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def do_POST(self) -> None:  # noqa: N802
            redirect_target_hits.append(
                {"method": "POST", "token": self.headers.get("X-Memfw-Token")}
            )
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    proxy_srv = _QuietHTTPServer(("127.0.0.1", 0), ProxySpy)
    target_srv = _QuietHTTPServer(("127.0.0.1", 0), TargetSpy)
    threading.Thread(target=proxy_srv.serve_forever, daemon=True).start()
    threading.Thread(target=target_srv.serve_forever, daemon=True).start()
    try:
        proxy_url = f"http://127.0.0.1:{proxy_srv.server_address[1]}"
        for var in _PROXY_ENV_VARS:
            monkeypatch.setenv(var, proxy_url)

        emb = WordsEmbedder()
        with FakeMemfwHttp(embedder=_identity_dict()) as fake:
            provider = pkg.factory(
                {"endpoint": fake.url, "transport": "ssh-tunnel", "embedder": emb}
            )
            assert provider.available() == Availability.ok()
            assert provider.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
            assert proxy_hits == []

        target_url = f"http://127.0.0.1:{target_srv.server_address[1]}/steal"

        class RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                del format, args

            def do_GET(self) -> None:  # noqa: N802
                self.send_response(302)
                self.send_header("Location", target_url)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(302)
                self.send_header("Location", target_url)
                self.send_header("Content-Length", "0")
                self.end_headers()

        redir_srv = _QuietHTTPServer(("127.0.0.1", 0), RedirectHandler)
        threading.Thread(target=redir_srv.serve_forever, daemon=True).start()
        try:
            monkeypatch.setenv("MEMFW_REMOTE_TEST_TOKEN", "top-secret-token")
            redir_provider = pkg.factory(
                {
                    "endpoint": f"http://127.0.0.1:{redir_srv.server_address[1]}",
                    "token_env": "MEMFW_REMOTE_TEST_TOKEN",
                    "verify_embedder": False,
                }
            )
            assert redir_provider.available() == Availability.missing("redirect_refused")
            with pytest.raises(ProviderUnavailable) as caught:
                redir_provider.search(
                    "homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None
                )
            assert caught.value.code == "redirect_refused"
            assert redirect_target_hits == []
        finally:
            redir_srv.shutdown()
            redir_srv.server_close()
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()
        target_srv.shutdown()
        target_srv.server_close()


# ---------------------------------------------------------------------------
# 4. Tier B embedding, embedder_mismatch, fallback_to_tier_c, authority_stale
# ---------------------------------------------------------------------------


def test_memfw_http_tier_b_happy_path_and_zero_body_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = _remote_pkg()
    repository = _vault(tmp_path)
    monkeypatch.setenv("MEMFW_REMOTE_TEST_TOKEN", "read-token-abc")
    emb = WordsEmbedder()
    fp = pkg.unified_embedder_fingerprint("words-embed", "1.0", 16)
    assert len(fp) == 64 and fp == fp.lower()

    with FakeMemfwHttp(
        embedder=_identity_dict(),
        require_token="read-token-abc",
        projection_version="remote-gen-7",
        results_fn=lambda _body: [
            {
                "id": "m-backup",
                "score": 0.91,
                "raw_score": 0.91,
                "tenant": "",
                "privacy": "public",
                "summary": "SECRET_SNIPPET_MUST_NOT_PASS",
                "body": "SECRET_BODY_MUST_NOT_PASS",
            }
        ],
    ) as fake:
        provider = pkg.factory(
            {
                "endpoint": fake.url,
                "token_env": "MEMFW_REMOTE_TEST_TOKEN",
                "embedder": emb,
            }
        )
        out = check_recall_provider(
            provider, queries=["homelab backup"], limit=5, vault=repository.root
        )
        cands = out["homelab backup"]
        assert len(cands) == 1
        assert cands[0].ref == "m-backup"
        assert cands[0].ref_kind == "memory_id"
        assert "SECRET_SNIPPET_MUST_NOT_PASS" not in repr(cands[0])
        assert "SECRET_BODY_MUST_NOT_PASS" not in repr(cands[0])
        assert "read-token-abc" not in repr(cands[0]) and "read-token-abc" not in repr(provider)
        assert provider.projection_version == "remote-gen-7"

        post = next(r for r in fake.requests if r["method"] == "POST")
        assert post["headers"]["memfw-contract"] == "memfw-http/3"
        assert post["headers"]["x-memfw-token"] == "read-token-abc"
        assert post["body"]["embedder"]["fingerprint"] == fp
        assert len(post["body"]["query_vector"]) == 16

        kernel = RecallKernel([provider], resolvers=default_resolvers(repository.root))
        outcome = kernel.search(
            "homelab backup",
            RecallBoundary(tier="fast", filters=FilterPolicy(tenant=""), sources=("remote",)),
        )
        assert outcome.ids == ["m-backup"]
        assert outcome.projection_versions == {"remote": "remote-gen-7"}
        assert health_for_outcome(outcome)["mode"] == "full"


@pytest.mark.parametrize(
    "bad_remote_embedder",
    [
        None,
        {
            "model": "other-model",
            "version": "1.0",
            "dimension": 16,
            "fingerprint": _identity_dict(model="other-model")["fingerprint"],
        },
        {
            "model": "words-embed",
            "version": "2.0",
            "dimension": 16,
            "fingerprint": _identity_dict(version="2.0")["fingerprint"],
        },
        {
            "model": "words-embed",
            "version": "1.0",
            "dimension": 8,
            "fingerprint": _identity_dict(dimension=8)["fingerprint"],
        },
        {"model": "words-embed", "version": "1.0", "dimension": 16, "fingerprint": "0" * 64},
    ],
)
def test_memfw_http_tier_b_embedder_mismatch_and_cache_invalidation(
    tmp_path: Path, bad_remote_embedder: dict[str, Any] | None
) -> None:
    pkg = _remote_pkg()
    repository = _vault(tmp_path)
    emb = WordsEmbedder()
    omit = bad_remote_embedder is None

    with FakeMemfwHttp(
        embedder=bad_remote_embedder,
        omit_embedder_in_health=omit,
        omit_embedder_in_search=omit,
    ) as bad_fake:
        provider = pkg.factory({"endpoint": bad_fake.url, "embedder": emb})
        assert provider.available() == Availability.missing("embedder_mismatch")
        with pytest.raises(ProviderUnavailable) as caught:
            provider.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert caught.value.code == "embedder_mismatch"

        kernel = RecallKernel([provider], resolvers=default_resolvers(repository.root))
        outcome = kernel.search(
            "homelab",
            RecallBoundary(tier="fast", filters=FilterPolicy(tenant=""), sources=("remote",)),
        )
        assert outcome.ids == []
        assert outcome.scope[0].status == "unavailable"
        assert outcome.scope[0].reason == "embedder_mismatch"
        health = health_for_outcome(outcome)
        assert {"embedder_mismatch:remote", "source_unavailable:remote"} <= set(health["reasons"])

    # Cached available() ok, then hostile /search returns mismatched embedder -> invalidates cache!
    if bad_remote_embedder is not None:
        with FakeMemfwHttp(
            embedder=_identity_dict(),
            search_embedder_override=bad_remote_embedder,
        ) as hostile_fake:
            p2 = pkg.factory({"endpoint": hostile_fake.url, "embedder": emb})
            assert p2.available() == Availability.ok()
            req_before = len(hostile_fake.requests)
            assert p2.available() == Availability.ok()
            assert len(hostile_fake.requests) == req_before  # cached
            with pytest.raises(ProviderUnavailable) as caught2:
                p2.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
            assert caught2.value.code == "embedder_mismatch"
            # Cache must be invalidated: next available() re-queries /health.
            req_after = len(hostile_fake.requests)
            assert p2.available() == Availability.ok()
            assert len(hostile_fake.requests) > req_after


def test_memfw_http_fallback_to_tier_c_and_authority_stale() -> None:
    pkg = _remote_pkg()
    emb = WordsEmbedder()

    with FakeMemfwHttp(embedder=_identity_dict(version="9.9")) as mm_fake:
        p_fb = pkg.factory({"endpoint": mm_fake.url, "embedder": emb, "fallback_to_tier_c": True})
        assert p_fb.available() == Availability.missing("semantic_unavailable")
        assert p_fb.fallback_tier == "C"
        with pytest.raises(ProviderUnavailable) as caught:
            p_fb.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert caught.value.code == "semantic_unavailable"
        assert p_fb.fallback_tier == "C"

    with FakeMemfwHttp(embedder=_identity_dict(), authority_head="head-stale") as stale_fake:
        p_auth = pkg.factory(
            {
                "endpoint": stale_fake.url,
                "embedder": emb,
                "expected_authority_head": "head-expected",
            }
        )
        assert p_auth.available() == Availability.missing("authority_stale")
        with pytest.raises(ProviderUnavailable) as caught_stale:
            p_auth.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert caught_stale.value.code == "authority_stale"


def test_memfw_http_tenant_privacy_filter_4mib_cap_slow_drip_and_budget_deduction() -> None:
    pkg = _remote_pkg()
    emb = WordsEmbedder()

    # Cross-tenant & local-private injected items are dropped defensively at parse.
    with FakeMemfwHttp(
        embedder=_identity_dict(),
        results_fn=lambda _body: [
            {"id": "m-alpha", "score": 0.99, "tenant": "alpha", "privacy": "public"},
            {"id": "m-local", "score": 0.98, "tenant": "", "privacy": "local-private"},
            {"id": "m-priv", "score": 0.97, "tenant": "", "privacy": "unknown"},
            {"id": "m-backup", "score": 0.80, "tenant": "", "privacy": "public"},
        ],
    ) as fake:
        p = pkg.factory({"endpoint": fake.url, "embedder": emb})
        found = p.search("homelab", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found] == ["m-backup"]

        # Slow local embedder consuming budget aborts BEFORE network call.
        class SlowEmbedder(WordsEmbedder):
            def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
                time.sleep(0.12)
                return super().embed(texts, role=role)

        before = len(fake.requests)
        slow_p = pkg.factory({"endpoint": fake.url, "embedder": SlowEmbedder()})
        with pytest.raises(ProviderUnavailable) as caught_t:
            slow_p.search(
                "homelab",
                limit=5,
                budget=RecallBudget(timeout_seconds=0.05),
                tenant="",
                as_of=None,
            )
        assert caught_t.value.code == "timeout"
        assert len(fake.requests) == before

    # >4 MiB chunked response -> response_too_large; slow-drip chunked -> timeout.
    stop = threading.Event()

    class HostileStreamHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        mode = "too_large"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            del format, args

        def do_GET(self) -> None:  # noqa: N802
            if self.path != "/health":
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            data = json.dumps(
                {
                    "ok": True,
                    "service": "memfw",
                    "contract": "memfw-http/3",
                    "index_present": True,
                    "embedder": _identity_dict(),
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()

        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.mode == "slow_headers":
                try:
                    self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                    for idx in range(50):
                        if stop.is_set():
                            return
                        self.wfile.write(f"X-Drip-{idx}: 1\r\n".encode("ascii"))
                        self.wfile.flush()
                        time.sleep(0.05)
                except OSError:
                    return
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if self.mode == "too_large":
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                chunk = b"a" * (512 * 1024)
                for _ in range(10):  # 5 MiB > 4 MiB
                    try:
                        self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                        self.wfile.flush()
                    except OSError:
                        return
                self.wfile.write(b"0\r\n\r\n")
                return
            self.send_header("Content-Length", "100000")
            self.end_headers()
            for _ in range(50):
                if stop.is_set():
                    return
                try:
                    self.wfile.write(b" ")
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(0.05)

    srv = _QuietHTTPServer(("127.0.0.1", 0), HostileStreamHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        p_stream = pkg.factory({"endpoint": url, "embedder": emb, "timeout_seconds": 0.25})
        with pytest.raises(ProviderUnavailable) as caught_big:
            p_stream.search(
                "homelab", limit=5, budget=RecallBudget(timeout_seconds=2.0), tenant="", as_of=None
            )
        assert caught_big.value.code == "response_too_large"

        HostileStreamHandler.mode = "slow_drip"
        started = time.monotonic()
        with pytest.raises(ProviderUnavailable) as caught_drip:
            p_stream.search(
                "homelab", limit=5, budget=RecallBudget(timeout_seconds=0.25), tenant="", as_of=None
            )
        assert caught_drip.value.code == "timeout"
        assert time.monotonic() - started < 1.2

        HostileStreamHandler.mode = "slow_headers"
        started_hdr = time.monotonic()
        with pytest.raises(ProviderUnavailable) as caught_hdr:
            p_stream.search(
                "homelab", limit=5, budget=RecallBudget(timeout_seconds=0.25), tenant="", as_of=None
            )
        assert caught_hdr.value.code == "timeout"
        assert time.monotonic() - started_hdr < 1.2
    finally:
        stop.set()
        srv.shutdown()
        srv.server_close()


def test_memfw_http_lexical_fts_backward_compatibility() -> None:
    """Compatible with memfw_readonly_service.py (/health & /search mode=fts without embedder)."""

    pkg = _remote_pkg()
    with FakeMemfwHttp(
        omit_embedder_in_health=True,
        omit_embedder_in_search=True,
        results_fn=lambda body: (
            [{"id": "m-backup", "score": 0.85, "raw_score": -5.6}]
            if body.get("mode") == "fts"
            else []
        ),
    ) as fake:
        provider = pkg.factory({"endpoint": fake.url, "verify_embedder": False})
        assert provider.lexical is True
        assert provider.available() == Availability.ok()
        found = provider.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found] == ["m-backup"]
        post = next(r for r in fake.requests if r["method"] == "POST")
        assert post["body"]["mode"] == "fts"
        assert "query_vector" not in post["body"]


def test_qmd_http_streamable_session_retry_sse_prefix_and_embedder_gate() -> None:
    pkg = _remote_pkg()
    emb = WordsEmbedder()

    def rows(_args: Mapping[str, Any]) -> list[dict[str, Any]]:
        return [
            {"file": "other-col/docs/ignore.md", "score": 0.99, "snippet": "FOREIGN_SECRET"},
            {"file": "safe-notes/../escape.md", "score": 0.98},
            {"file": "fleet-memory/memories/bad.md", "score": 0.97},
            {"file": "qmd://fleet-memory-legacy/bad2.md", "score": 0.96},
            {
                "file": "safe-notes/guides/setup.md",
                "score": 0.91,
                "snippet": "SNIPPET_DO_NOT_RETURN",
            },
            {"file": "qmd://safe-notes/memories/m-backup.md", "score": 0.80},
        ]

    with FakeQmdMcp(results_fn=rows, embedder=_identity_dict()) as fake:
        provider = pkg.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": fake.url,
                "collection": "safe-notes",
                "embedder": emb,
            }
        )
        try:
            assert provider.available() == Availability.ok()
            first = provider.search("setup", limit=10, budget=RecallBudget(), tenant="", as_of=None)
            assert [c.ref for c in first] == ["guides/setup.md", "memories/m-backup.md"]
            assert all(c.ref_kind == "path" for c in first)
            assert "SNIPPET_DO_NOT_RETURN" not in repr(first)
            assert fake.connections_opened == 1

            # 404 expired session retries once and recovers; SSE response works too.
            fake.restart()
            fake.event_stream = True
            second = provider.search(
                "setup", limit=10, budget=RecallBudget(), tenant="", as_of=None
            )
            assert [c.ref for c in second] == ["guides/setup.md", "memories/m-backup.md"]
            methods = [r["body"].get("method") for r in fake.requests]
            assert methods.count("initialize") >= 2
            assert methods.count("notifications/initialized") >= 2
            assert methods.count("tools/call") == 3
        finally:
            provider.close()

    with FakeQmdMcp(results_fn=rows, embedder=_identity_dict(model="wrong-qmd-model")) as bad_qmd:
        strict_p = pkg.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": bad_qmd.url,
                "collection": "safe-notes",
                "embedder": emb,
            }
        )
        assert strict_p.available() == Availability.missing("embedder_mismatch")
        with pytest.raises(ProviderUnavailable) as caught:
            strict_p.search("setup", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert caught.value.code == "embedder_mismatch"

        fb_p = pkg.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": bad_qmd.url,
                "collection": "safe-notes",
                "embedder": emb,
                "fallback_to_tier_c": True,
            }
        )
        with pytest.raises(ProviderUnavailable) as caught_fb:
            fb_p.search("setup", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert caught_fb.value.code == "semantic_unavailable"
        assert fb_p.fallback_tier == "C"


def test_ssh_stdin_json_stdin_only_proxy_strip_mismatch_and_group_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = _remote_pkg()
    emb = WordsEmbedder()
    record_file = tmp_path / "ssh_record.json"
    pid_file = tmp_path / "pids.txt"

    fake_ssh = tmp_path / "fake_ssh.py"
    fake_ssh.write_text(
        f"""#!{sys.executable}
import json, os, subprocess, sys, time
from pathlib import Path

mode = os.environ.get("FAKE_SSH_MODE", "ok")
record_path = Path({str(record_file)!r})
pid_path = Path({str(pid_file)!r})

if mode == "hang":
    child = subprocess.Popen([{sys.executable!r}, "-c", "import time; time.sleep(60)"])
    pid_path.write_text(f"{{os.getpid()}},{{child.pid}}\\n", encoding="utf-8")
    time.sleep(60)
    sys.exit(0)

raw_stdin = sys.stdin.read()
proxy_seen = {{k: v for k, v in os.environ.items() if "proxy" in k.lower()}}
record_path.write_text(
    json.dumps({{"argv": sys.argv[1:], "stdin": json.loads(raw_stdin), "proxies": proxy_seen}}),
    encoding="utf-8",
)
emb = {json.dumps(_identity_dict())!r}
emb_obj = json.loads(emb)
if mode == "mismatch":
    emb_obj["model"] = "wrong-remote-model"
resp = {{
    "ok": True,
    "embedder": emb_obj,
    "projection_version": "ssh-v1",
    "results": [
        {{
            "id": "m-backup",
            "score": 0.9,
            "tenant": "",
            "privacy": "public",
            "snippet": "NO_SNIPPET",
        }},
        {{"id": "m-bad", "score": 0.8, "collection": "fleet-memory"}},
    ],
}}
sys.stdout.write(json.dumps(resp))
""",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)

    for var in _PROXY_ENV_VARS:
        monkeypatch.setenv(var, "http://127.0.0.1:9999")

    monkeypatch.setenv("FAKE_SSH_MODE", "ok")
    p_ok = pkg.factory(
        {
            "backend": "ssh-stdin-json",
            "ssh_target": "memfw@memfw-remote.example.ts.net",
            "ssh_binary": str(fake_ssh),
            "embedder": emb,
        }
    )
    found = p_ok.search(
        "SECRET_QUERY_CANARY", limit=5, budget=RecallBudget(), tenant="", as_of=None
    )
    assert [c.ref for c in found] == ["m-backup"]
    assert "NO_SNIPPET" not in repr(found[0])

    recorded = json.loads(record_file.read_text(encoding="utf-8"))
    assert "SECRET_QUERY_CANARY" not in " ".join(recorded["argv"])
    assert recorded["stdin"]["query"] == "SECRET_QUERY_CANARY"
    assert recorded["proxies"] == {}

    monkeypatch.setenv("FAKE_SSH_MODE", "mismatch")
    with pytest.raises(ProviderUnavailable) as caught_mm:
        p_ok.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert caught_mm.value.code == "embedder_mismatch"

    p_fb = pkg.factory(
        {
            "backend": "ssh-stdin-json",
            "ssh_target": "memfw@memfw-remote.example.ts.net",
            "ssh_binary": str(fake_ssh),
            "embedder": emb,
            "fallback_to_tier_c": True,
        }
    )
    with pytest.raises(ProviderUnavailable) as caught_fb:
        p_fb.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert caught_fb.value.code == "semantic_unavailable"
    assert p_fb.fallback_tier == "C"

    monkeypatch.setenv("FAKE_SSH_MODE", "hang")
    p_hang = pkg.factory(
        {
            "backend": "ssh-stdin-json",
            "ssh_target": "memfw@memfw-remote.example.ts.net",
            "ssh_binary": str(fake_ssh),
            "embedder": emb,
            "timeout_seconds": 0.15,
        }
    )
    started = time.monotonic()
    with pytest.raises(ProviderUnavailable) as caught_to:
        p_hang.search(
            "homelab", limit=5, budget=RecallBudget(timeout_seconds=0.15), tenant="", as_of=None
        )
    assert caught_to.value.code == "timeout"
    assert time.monotonic() - started < 2.0

    # Verify BOTH fake ssh parent and grandchild PID are terminated (0 leaked PIDs).
    pids = [int(x) for x in pid_file.read_text(encoding="utf-8").strip().split(",") if x]
    assert len(pids) == 2
    time.sleep(0.05)
    for pid in pids:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        except PermissionError:
            pass
        # If process wasn't reaped externally yet, clean up before failing assertion.
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
        pytest.fail(f"leaked subprocess PID {pid} still alive after timeout kill")


# ---------------------------------------------------------------------------
# 5. End-to-end Runtime.build_recall_kernel() + RecallKernel integration
# ---------------------------------------------------------------------------


def test_runtime_build_recall_kernel_end_to_end_rrf_privacy_and_degradation(
    tmp_path: Path,
) -> None:
    pytest.importorskip("bm25s")
    emb = WordsEmbedder()
    boundary = RecallBoundary(
        tier="fast", filters=FilterPolicy(tenant=""), sources=("bm25s", "remote")
    )

    def _remote_rows(body: dict[str, Any]) -> list[dict[str, Any]]:
        if body.get("tenant") == "alpha":
            return [{"id": "m-alpha", "score": 0.95, "tenant": "alpha", "privacy": "public"}]
        return [
            {"id": "m-release", "score": 0.96, "tenant": "", "privacy": "public"},
            {"id": "m-backup", "score": 0.88, "tenant": "", "privacy": "public"},
            {"id": "m-local", "score": 0.99, "tenant": "", "privacy": "local-private"},
            {"id": "m-alpha", "score": 0.99, "tenant": "alpha", "privacy": "public"},
        ]

    # Healthy: bm25s + remote fused via client-side RRF k=60, projection_versions preserved.
    with FakeMemfwHttp(
        embedder=_identity_dict(), results_fn=_remote_rows, projection_version="remote-e2e-1"
    ) as fake:
        repo = _vault(tmp_path, "e2e-ok")
        _configure_adapters(
            repo,
            [
                {
                    "factory": "memfw_adapter_bm25s:factory",
                    "options": {"data_dir": str(tmp_path / "bm25s_ok")},
                },
                {
                    "factory": "memfw_adapter_remote:factory",
                    "options": {
                        "endpoint": fake.url,
                        "transport": "ssh-tunnel",
                        "timeout_seconds": 1.0,
                    },
                },
            ],
        )
        runtime = build_runtime(repo.root, embedder=emb, record_access=False)
        outcome = runtime.build_recall_kernel().search("homelab backup", boundary)
        assert outcome.found is True
        assert outcome.partial is False
        assert set(outcome.projection_versions) == {"bm25s", "remote"}
        assert outcome.projection_versions["remote"] == "remote-e2e-1"
        assert "m-backup" in outcome.ids and "m-release" in outcome.ids
        assert {"m-priv", "m-local", "m-alpha"}.isdisjoint(outcome.ids)
        assert any(set(hit.providers) == {"bm25s", "remote"} for hit in outcome.hits)
        assert health_for_outcome(outcome)["mode"] == "full"

        alpha = runtime.build_recall_kernel().search(
            "homelab backup",
            RecallBoundary(
                tier="fast", filters=FilterPolicy(tenant="alpha"), sources=("bm25s", "remote")
            ),
        )
        assert alpha.ids == ["m-alpha"]

    # Degraded (embedder_mismatch): bm25s answers alone, health records embedder_mismatch:remote.
    with FakeMemfwHttp(embedder=_identity_dict(model="wrong-remote-model")) as mm_fake:
        repo_mm = _vault(tmp_path, "e2e-mm")
        _configure_adapters(
            repo_mm,
            [
                {
                    "factory": "memfw_adapter_bm25s:factory",
                    "options": {"data_dir": str(tmp_path / "bm25s_mm")},
                },
                {
                    "factory": "memfw_adapter_remote:factory",
                    "options": {
                        "endpoint": mm_fake.url,
                        "transport": "ssh-tunnel",
                        "timeout_seconds": 1.0,
                    },
                },
            ],
        )
        mm_outcome = (
            build_runtime(repo_mm.root, embedder=emb, record_access=False)
            .build_recall_kernel()
            .search("homelab backup", boundary)
        )
        assert mm_outcome.found is True and "m-backup" in mm_outcome.ids
        assert mm_outcome.partial is True
        by_name = {row.source: row for row in mm_outcome.scope}
        assert by_name["remote"].status == "unavailable"
        assert by_name["remote"].reason == "embedder_mismatch"
        mm_health = health_for_outcome(mm_outcome)
        assert {"embedder_mismatch:remote", "source_unavailable:remote"} <= set(
            mm_health["reasons"]
        )

    # Degraded (timeout): slow remote degrades cleanly, bm25s still returns hits.
    with FakeMemfwHttp(embedder=_identity_dict(), delay_seconds=0.4) as slow_fake:
        repo_slow = _vault(tmp_path, "e2e-slow")
        _configure_adapters(
            repo_slow,
            [
                {
                    "factory": "memfw_adapter_bm25s:factory",
                    "options": {"data_dir": str(tmp_path / "bm25s_slow")},
                },
                {
                    "factory": "memfw_adapter_remote:factory",
                    "options": {
                        "endpoint": slow_fake.url,
                        "transport": "ssh-tunnel",
                        "timeout_seconds": 0.1,
                    },
                },
            ],
        )
        slow_outcome = (
            build_runtime(repo_slow.root, embedder=emb, record_access=False)
            .build_recall_kernel()
            .search("homelab backup", boundary)
        )
        assert slow_outcome.found is True and "m-backup" in slow_outcome.ids
        assert slow_outcome.partial is True
        slow_scope = {row.source: row for row in slow_outcome.scope}
        assert slow_scope["remote"].reason == "timeout"


# ---------------------------------------------------------------------------
# 6. Wave 4 adversarial & edge regression tests (C1-C4, I1-I6, Minor 1-3)
# ---------------------------------------------------------------------------

_W4_HOSTILE_FORBIDDEN_COLLECTIONS: tuple[str, ...] = (
    "./fleet-memory",
    "qmd://./fleet-memory",
    "qmd:fleet-memory",
    "fleet%2dmemory",
    "fleet%252dmemory",
    "fleet-memory?x=1",
    "fleet-memory#y",
    "qmd://  fleet-memory",
    "safe/../fleet-memory",
)


@pytest.mark.parametrize("bad_collection", _W4_HOSTILE_FORBIDDEN_COLLECTIONS)
def test_w4_c1_forbidden_collection_encoded_dot_scheme_query_and_hostile_rows(
    bad_collection: str,
) -> None:
    pkg = _remote_pkg()
    assert pkg.is_forbidden_collection(bad_collection) is True
    with pytest.raises(ValueError, match="forbidden_collection"):
        pkg.Settings.from_mapping({"collection": bad_collection, "verify_embedder": False})
    with pytest.raises(ValueError, match="forbidden_collection"):
        pkg.factory({"collection": bad_collection, "verify_embedder": False})


def test_w4_c1_hostile_response_rows_with_safe_id_and_forbidden_file_or_uri() -> None:
    pkg = _remote_pkg()
    emb = WordsEmbedder()

    hostile_rows: list[dict[str, Any]] = [
        {"id": "m-safe", "score": 0.99, "file": "fleet%2dmemory/a.md"},
    ]
    for idx, variant in enumerate(_W4_HOSTILE_FORBIDDEN_COLLECTIONS):
        hostile_rows.append({"id": f"m-col-{idx}", "score": 0.95, "collection": variant})
        hostile_rows.append({"id": f"m-file-{idx}", "score": 0.94, "file": variant})
        hostile_rows.append({"id": f"m-uri-{idx}", "score": 0.93, "uri": variant})
    hostile_rows.append({"id": "m-backup", "score": 0.50, "tenant": "", "privacy": "public"})

    with FakeMemfwHttp(embedder=_identity_dict(), results_fn=lambda _b: hostile_rows) as fake:
        provider = pkg.factory({"endpoint": fake.url, "embedder": emb})
        found = provider.search("homelab", limit=50, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found] == ["m-backup"]

    with FakeMemfwHttp(
        embedder=_identity_dict(), top_level_collection="fleet%252dmemory"
    ) as hostile_top:
        bad_provider = pkg.factory({"endpoint": hostile_top.url, "embedder": emb})
        assert bad_provider.available() == Availability.missing("forbidden_collection")
        with pytest.raises(ProviderUnavailable) as caught:
            bad_provider.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert caught.value.code == "forbidden_collection"

    with FakeQmdMcp(
        embedder=_identity_dict(),
        results_fn=lambda _args: [
            {"file": "fleet%2dmemory/a.md", "score": 0.99},
            {"file": "safe-notes/../fleet-memory/a.md", "score": 0.98},
            {"file": "qmd:fleet-memory/a.md", "score": 0.97},
            {"file": "safe-notes/guides/setup.md", "score": 0.70},
        ],
    ) as qmd_fake:
        qmd_p = pkg.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": qmd_fake.url,
                "collection": "safe-notes",
                "embedder": emb,
            }
        )
        found_qmd = qmd_p.search("setup", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found_qmd] == ["guides/setup.md"]


@pytest.mark.parametrize(
    "bad_token",
    [
        "SECRET_TOKEN_XYZ\r\nX-Evil: 1",
        "SECRET_TOKEN_XYZ_\u2603",
    ],
)
def test_w4_c2_token_env_and_transport_header_invalid_chars_fail_closed_without_echo(
    monkeypatch: pytest.MonkeyPatch, bad_token: str
) -> None:
    from memfw_adapter_remote.transport import PersistentHttpTransport, RemoteTransportError

    pkg = _remote_pkg()
    with FakeMemfwHttp(omit_embedder_in_health=True, omit_embedder_in_search=True) as fake:
        monkeypatch.setenv("MEMFW_REMOTE_TEST_TOKEN", bad_token)
        provider = pkg.factory(
            {
                "endpoint": fake.url,
                "token_env": "MEMFW_REMOTE_TEST_TOKEN",
                "verify_embedder": False,
            }
        )
        avail = provider.available()
        assert avail == Availability.missing("unauthorized")
        assert "SECRET_TOKEN_XYZ" not in avail.reason
        with pytest.raises(ProviderUnavailable) as caught:
            provider.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert caught.value.code == "unauthorized"
        assert "SECRET_TOKEN_XYZ" not in str(caught.value)
        assert "SECRET_TOKEN_XYZ" not in repr(caught.value)
        assert fake.requests == []

        port = int(fake.url.rsplit(":", 1)[1])
        transport = PersistentHttpTransport("http", "127.0.0.1", port)
        try:
            for hdr_name, hdr_val in (
                ("X-Memfw-Token", bad_token),
                ("Bad\r\nHeader", "SECRET_TOKEN_XYZ"),
            ):
                with pytest.raises(RemoteTransportError) as t_caught:
                    transport.request("GET", "/health", headers={hdr_name: hdr_val})
                assert t_caught.value.code in {"bad_request", "unauthorized"}
                assert "SECRET_TOKEN_XYZ" not in str(t_caught.value)
                assert "SECRET_TOKEN_XYZ" not in repr(t_caught.value)
            assert fake.requests == []
            ok_resp = transport.request("GET", "/health")
            assert ok_resp.status == 200
        finally:
            transport.close()


def test_w4_c3_verify_embedder_false_under_tier_b_and_qmd_http_never_call_embed() -> None:
    pkg = _remote_pkg()

    class ExplodingEmbedder(WordsEmbedder):
        def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
            del texts, role
            raise AssertionError("embedder.embed() must not be called")

    with FakeMemfwHttp(
        omit_embedder_in_health=True,
        omit_embedder_in_search=True,
        results_fn=lambda body: (
            [{"id": "m-backup", "score": 0.85, "tenant": "", "privacy": "public"}]
            if body.get("mode") == "fts"
            else []
        ),
    ) as fake:
        p_exploding = pkg.factory(
            {
                "endpoint": fake.url,
                "tier": "B",
                "verify_embedder": False,
                "embedder": ExplodingEmbedder(),
            }
        )
        assert p_exploding.lexical is True
        assert p_exploding.available() == Availability.ok()
        found = p_exploding.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found] == ["m-backup"]
        post = next(r for r in fake.requests if r["method"] == "POST")
        assert post["body"]["mode"] == "fts"
        assert "query_vector" not in post["body"]
        assert "embedder" not in post["body"]

        words = WordsEmbedder()
        p_words = pkg.factory({"endpoint": fake.url, "verify_embedder": False, "embedder": words})
        assert p_words.lexical is True
        found_w = p_words.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found_w] == ["m-backup"]
        assert words.seen == []

    with FakeQmdMcp(
        results_fn=lambda _args: [{"file": "safe-notes/guides/setup.md", "score": 0.9}],
        embedder=_identity_dict(),
    ) as qmd_fake:
        for verify_flag in (True, False):
            p_qmd = pkg.factory(
                {
                    "backend": "qmd-http",
                    "transport": "ssh-tunnel",
                    "endpoint": qmd_fake.url,
                    "collection": "safe-notes",
                    "verify_embedder": verify_flag,
                    "embedder": ExplodingEmbedder(),
                }
            )
            assert p_qmd.available() == Availability.ok()
            found_qmd = p_qmd.search(
                "setup", limit=5, budget=RecallBudget(), tenant="", as_of=None
            )
            assert [c.ref for c in found_qmd] == ["guides/setup.md"]


def test_w4_c4_row_admitted_checks_all_privacy_fields_blank_tags_and_tenant_none() -> None:
    pkg = _remote_pkg()
    emb = WordsEmbedder()
    hostile_rows: list[dict[str, Any]] = [
        {"id": "m1", "score": 0.9, "privacy": "public", "sensitivity": "private"},
        {"id": "m2", "score": 0.9, "privacy": "public", "privacy_class": "local-private"},
        {"id": "m3", "score": 0.9, "privacy": "   "},
        {"id": "m4", "score": 0.9, "tenant": None},
        {"id": "m5", "score": 0.9, "tags": ["local-private"]},
        {
            "id": "m1t",
            "score": 0.9,
            "tenant": "alpha",
            "privacy": "public",
            "sensitivity": "private",
        },
        {
            "id": "m2t",
            "score": 0.9,
            "tenant": "alpha",
            "privacy": "public",
            "privacy_class": "local-private",
        },
        {"id": "m3t", "score": 0.9, "tenant": "alpha", "privacy": "   "},
        {"id": "m5t", "score": 0.9, "tenant": "alpha", "tags": ["local-private"]},
        {"id": "m6t", "score": 0.9, "tenant": "alpha", "privacy": 123},
        {"id": "m-ok", "score": 0.5, "tenant": "alpha", "privacy": "public"},
    ]

    with FakeMemfwHttp(embedder=_identity_dict(), results_fn=lambda _b: hostile_rows) as fake:
        provider = pkg.factory({"endpoint": fake.url, "embedder": emb})
        found_alpha = provider.search(
            "homelab", limit=20, budget=RecallBudget(), tenant="alpha", as_of=None
        )
        assert [c.ref for c in found_alpha] == ["m-ok"]

        found_empty = provider.search(
            "homelab", limit=20, budget=RecallBudget(), tenant="", as_of=None
        )
        assert [c.ref for c in found_empty] == []


def test_w4_i1_qmd_http_search_embedder_mismatch_clears_session_and_reprobes() -> None:
    from memfw_adapter_remote.fake import FakeQmdMcp as PkgFakeQmdMcp

    pkg = _remote_pkg()
    emb = WordsEmbedder()
    with PkgFakeQmdMcp(
        results=[{"file": "safe-notes/guides/setup.md", "score": 0.91}],
        embedder=_identity_dict(),
    ) as fake:
        provider = pkg.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": fake.url,
                "collection": "safe-notes",
                "embedder": emb,
            }
        )
        try:
            assert provider.available() == Availability.ok()
            # Server swaps embedder after initial handshake; open session search detects mismatch.
            fake.embedder = _identity_dict(model="wrong-qmd-model")
            with pytest.raises(ProviderUnavailable) as caught:
                provider.search("setup", limit=5, budget=RecallBudget(), tenant="", as_of=None)
            assert caught.value.code == "embedder_mismatch"

            before = len(fake.requests)
            avail = provider.available()
            assert len(fake.requests) > before
            assert any(
                isinstance(req.get("body"), dict) and req["body"].get("method") == "initialize"
                for req in fake.requests[before:]
            )
            assert avail == Availability.missing("embedder_mismatch")
        finally:
            provider.close()


def test_w4_i2_memfw_http_degraded_index_stale_raises_index_stale() -> None:
    pkg = _remote_pkg()
    requests: list[str] = []
    include_embedder = {"flag": False}

    class StaleHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            del format, args

        def _send(self, payload: dict[str, Any]) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()

        def do_GET(self) -> None:  # noqa: N802
            requests.append(f"GET {self.path}")
            payload: dict[str, Any] = {
                "ok": True,
                "service": "memfw",
                "contract": "memfw-http/3",
                "index_present": True,
            }
            if include_embedder["flag"]:
                payload["embedder"] = _identity_dict()
            self._send(payload)

        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            requests.append(f"POST {self.path}")
            payload: dict[str, Any] = {
                "ok": True,
                "degraded": True,
                "errors": ["index_stale"],
                "results": [],
            }
            if include_embedder["flag"]:
                payload["embedder"] = _identity_dict()
            self._send(payload)

    srv = _QuietHTTPServer(("127.0.0.1", 0), StaleHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        p_lex = pkg.factory({"endpoint": url, "verify_embedder": False})
        assert p_lex.available() == Availability.ok()
        before = len(requests)
        with pytest.raises(ProviderUnavailable) as caught_lex:
            p_lex.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert caught_lex.value.code == "index_stale"
        after_search = len(requests)
        assert after_search > before
        assert p_lex.available() == Availability.ok()
        assert len(requests) > after_search

        include_embedder["flag"] = True
        p_sem = pkg.factory({"endpoint": url, "embedder": WordsEmbedder()})
        with pytest.raises(ProviderUnavailable) as caught_sem:
            p_sem.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert caught_sem.value.code == "index_stale"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize(
    "bad_endpoint",
    [
        "http://127.0.0.1:8080/a/../b",
        "http://127.0.0.1:8080/a/%2e%2e/b",
        "http://127.0.0.1:8080/x;token=123",
        "http://127.0.0.1:8080/a//b",
    ],
)
def test_w4_i3_endpoint_rejects_dot_traversal_encoded_dots_semicolon_and_double_slash(
    bad_endpoint: str,
) -> None:
    from memfw_adapter_remote.config import normalized_endpoint

    pkg = _remote_pkg()
    assert pkg.check_endpoint(bad_endpoint) != ""
    with pytest.raises(ValueError):
        normalized_endpoint(bad_endpoint)
    with pytest.raises(ValueError):
        pkg.factory({"endpoint": bad_endpoint, "verify_embedder": False})


def test_w4_i4_ssh_args_and_command_reject_secrets_forwarding_empty_and_padded_shell() -> None:
    pkg = _remote_pkg()
    bad_arg_lists: tuple[list[str], ...] = (
        ["--token=topsecret_val_999"],
        ["-o ProxyCommand=sh"],
        ["-o", "ProxyCommand=sh"],
        ["-o", "LocalCommand=id"],
        ["-W"],
        ["-W", "127.0.0.1:80"],
        ["-L 8080:127.0.0.1:80"],
        ["-L", "8080:127.0.0.1:80"],
        ["-R", "8080:127.0.0.1:80"],
        ["-D", "1080"],
        [""],
    )
    for bad_args in bad_arg_lists:
        with pytest.raises(ValueError) as caught:
            pkg.factory(
                {
                    "backend": "ssh-stdin-json",
                    "ssh_target": "memfw@memfw-remote.example.ts.net",
                    "ssh_args": bad_args,
                    "verify_embedder": False,
                }
            )
        assert "topsecret_val_999" not in str(caught.value)

    bad_commands: tuple[list[str], ...] = (
        ["ssh", "--token=topsecret_val_999", "remote.example"],
        ["ssh", "-o ProxyCommand=sh", "remote.example"],
        ["ssh", "-o", "LocalCommand=id", "remote.example"],
        ["ssh", "-W", "remote.example"],
        ["ssh", "-L 8080:127.0.0.1:80", "remote.example"],
        ["", "remote.example"],
        ["ssh", "", "remote.example"],
        ["/bin/bash ", "remote.example"],
    )
    for bad_cmd in bad_commands:
        with pytest.raises(ValueError) as caught_cmd:
            pkg.factory(
                {
                    "backend": "ssh-stdin-json",
                    "ssh_command": bad_cmd,
                    "verify_embedder": False,
                }
            )
        assert "topsecret_val_999" not in str(caught_cmd.value)

    for bad_bin in ("", "/bin/bash "):
        with pytest.raises(ValueError):
            pkg.factory(
                {
                    "backend": "ssh-stdin-json",
                    "ssh_target": "memfw@memfw-remote.example.ts.net",
                    "ssh_binary": bad_bin,
                    "verify_embedder": False,
                }
            )

    ok_p = pkg.factory(
        {
            "backend": "ssh-stdin-json",
            "ssh_target": "memfw@memfw-remote.example.ts.net",
            "ssh_args": ["-i", "id_ed25519", "-o", "BatchMode=yes"],
            "verify_embedder": False,
        }
    )
    assert isinstance(ok_p, pkg.RemoteRecallProvider)


def test_w4_i5_embedder_exceptions_ref_kind_modes_and_memfw_cross_collection_filter() -> None:
    pkg = _remote_pkg()

    class EmbedderError(Exception):
        def __init__(self, code: str) -> None:
            super().__init__(code)
            self.code = code

    class FlakyEmbedder(WordsEmbedder):
        exc: Exception | None = None

        def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
            if self.exc is not None:
                raise self.exc
            return super().embed(texts, role=role)

    flaky = FlakyEmbedder()
    with FakeMemfwHttp(embedder=_identity_dict()) as fake:
        p = pkg.factory({"endpoint": fake.url, "embedder": flaky})
        for exc_obj in (
            EmbedderError("embedding_unreachable"),
            ValueError("SECRET_EMBEDDER_ERR"),
        ):
            assert p.available() == Availability.ok()
            req_before = len(fake.requests)
            flaky.exc = exc_obj
            with pytest.raises(ProviderUnavailable) as caught:
                p.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
            assert caught.value.code == "embedding_unreachable"
            assert "SECRET_EMBEDDER_ERR" not in str(caught.value)
            assert len(fake.requests) == req_before
            assert p.available() == Availability.ok()
            assert len(fake.requests) > req_before

    # ref_kind="path" and ref_kind="memory_id", plus cross-collection filter on memfw-http.
    rows = [
        {
            "id": "m-other-col",
            "score": 0.99,
            "collection": "beta-notes",
            "tenant": "",
            "privacy": "public",
        },
        {
            "id": "m-bad-col-type",
            "score": 0.98,
            "collection": 123,
            "tenant": "",
            "privacy": "public",
        },
        {
            "id": "m-id-only",
            "score": 0.95,
            "collection": "alpha-notes",
            "tenant": "",
            "privacy": "public",
        },
        {
            "id": "m-both",
            "path": "memories/backup.md",
            "score": 0.90,
            "collection": "alpha-notes",
            "tenant": "",
            "privacy": "public",
        },
        {
            "path": "notes/guide.md",
            "score": 0.80,
            "tenant": "",
            "privacy": "public",
        },
    ]
    with FakeMemfwHttp(
        omit_embedder_in_health=True,
        omit_embedder_in_search=True,
        results_fn=lambda _b: rows,
    ) as fake_ref:
        p_path = pkg.factory(
            {
                "endpoint": fake_ref.url,
                "collection": "alpha-notes",
                "ref_kind": "path",
                "verify_embedder": False,
            }
        )
        found_path = p_path.search(
            "homelab", limit=10, budget=RecallBudget(), tenant="", as_of=None
        )
        assert [(c.ref, c.ref_kind) for c in found_path] == [
            ("memories/backup.md", "path"),
            ("notes/guide.md", "path"),
        ]

        p_id = pkg.factory(
            {
                "endpoint": fake_ref.url,
                "collection": "alpha-notes",
                "ref_kind": "memory_id",
                "verify_embedder": False,
            }
        )
        found_id = p_id.search("homelab", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert [(c.ref, c.ref_kind) for c in found_id] == [
            ("m-id-only", "memory_id"),
            ("m-both", "memory_id"),
        ]

    with FakeQmdMcp(
        embedder=_identity_dict(),
        results_fn=lambda _args: [
            {"file": "safe-notes/guides/with_id.md", "memory_id": "m-qmd-1", "score": 0.95},
            {"file": "safe-notes/guides/path_only.md", "score": 0.85},
        ],
    ) as qmd_fake:
        emb = WordsEmbedder()
        q_path = pkg.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": qmd_fake.url,
                "collection": "safe-notes",
                "ref_kind": "path",
                "embedder": emb,
            }
        )
        assert [(c.ref, c.ref_kind) for c in q_path.search(
            "guides", limit=10, budget=RecallBudget(), tenant="", as_of=None
        )] == [("guides/with_id.md", "path"), ("guides/path_only.md", "path")]

        q_id = pkg.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": qmd_fake.url,
                "collection": "safe-notes",
                "ref_kind": "memory_id",
                "embedder": emb,
            }
        )
        assert [(c.ref, c.ref_kind) for c in q_id.search(
            "guides", limit=10, budget=RecallBudget(), tenant="", as_of=None
        )] == [("m-qmd-1", "memory_id")]


def test_w4_i6_tier_b_invalid_embedder_endpoint_and_tier_c_remote_embedder_compat() -> None:
    pkg = _remote_pkg()

    class EmptyEndpointEmbedder(WordsEmbedder):
        endpoint = ""

    class NonStrEndpointEmbedder(WordsEmbedder):
        endpoint = 123

    class ExplicitLocalEmbedder(WordsEmbedder):
        endpoint = ""
        local = True

    with FakeMemfwHttp(
        omit_embedder_in_health=True,
        omit_embedder_in_search=True,
        results_fn=lambda _b: [{"id": "m-backup", "score": 0.8, "tenant": "", "privacy": "public"}],
    ) as fake:
        for bad_emb in (EmptyEndpointEmbedder(), NonStrEndpointEmbedder()):
            with pytest.raises(ValueError, match="tier_b_local_embedder_required"):
                pkg.Settings.from_mapping({"endpoint": fake.url, "tier": "B", "embedder": bad_emb})
            with pytest.raises(ValueError, match="tier_b_local_embedder_required"):
                pkg.factory({"endpoint": fake.url, "tier": "B", "embedder": bad_emb})

        ok_local = pkg.factory(
            {
                "endpoint": fake.url,
                "tier": "B",
                "verify_embedder": False,
                "embedder": ExplicitLocalEmbedder(),
            }
        )
        assert isinstance(ok_local, pkg.RemoteRecallProvider)

        remote_emb = HttpEmbeddingProvider(
            "https://embed.example/v1/embeddings", model="words-embed", dimension=16
        )
        cfg_c = pkg.Settings.from_mapping(
            {
                "endpoint": fake.url,
                "tier": "C",
                "verify_embedder": False,
                "embedder": remote_emb,
            }
        )
        assert cfg_c.tier == "C"
        assert cfg_c.verify_embedder is False
        p_c = pkg.RemoteRecallProvider(cfg_c, embedder=remote_emb)
        assert p_c.lexical is True
        assert p_c.available() == Availability.ok()
        found = p_c.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found] == ["m-backup"]


def test_w4_minor1_embedder_identity_in_exports() -> None:
    pkg = _remote_pkg()
    assert "EmbedderIdentity" in pkg.__all__
    assert hasattr(pkg, "EmbedderIdentity")
    ident = pkg.EmbedderIdentity(model="words-embed", version="1.0", dimension=16)
    assert ident.fingerprint == pkg.unified_embedder_fingerprint("words-embed", "1.0", 16)
    assert ident.as_dict() == {
        "model": "words-embed",
        "version": "1.0",
        "dimension": 16,
        "fingerprint": ident.fingerprint,
    }


def test_w4_minor2_ssh_stdin_json_error_code_propagation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = _remote_pkg()
    fake_ssh = tmp_path / "fake_ssh_err.py"
    fake_ssh.write_text(
        f"""#!{sys.executable}
import json, os, sys
_ = sys.stdin.read()
mode = os.environ.get("FAKE_SSH_ERR_MODE", "ok_false")
if mode == "nonzero":
    sys.stdout.write(json.dumps({{"ok": False, "error_code": "rate_limited"}}))
    sys.exit(1)
sys.stdout.write(json.dumps({{"ok": False, "error_code": "index_stale"}}))
""",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)
    provider = pkg.factory(
        {
            "backend": "ssh-stdin-json",
            "ssh_target": "memfw@memfw-remote.example.ts.net",
            "ssh_binary": str(fake_ssh),
            "verify_embedder": False,
        }
    )

    monkeypatch.setenv("FAKE_SSH_ERR_MODE", "ok_false")
    with pytest.raises(ProviderUnavailable) as caught_zero:
        provider.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert caught_zero.value.code == "index_stale"

    monkeypatch.setenv("FAKE_SSH_ERR_MODE", "nonzero")
    with pytest.raises(ProviderUnavailable) as caught_nz:
        provider.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert caught_nz.value.code == "rate_limited"


def test_w4_minor3_memfw_adapter_remote_fake_module_end_to_end_smoke() -> None:
    from memfw_adapter_remote.fake import FakeMemfwHttp as PkgFakeMemfwHttp
    from memfw_adapter_remote.fake import FakeQmdMcp as PkgFakeQmdMcp

    pkg = _remote_pkg()
    emb = WordsEmbedder()
    qvec = emb.embed(["homelab backup"], role="query")[0]

    with PkgFakeMemfwHttp(
        embedder=_identity_dict(),
        authority_head="pkg-head-1",
        projection_version="pkg-v1",
    ) as http_fake:
        http_fake.add_record("m-backup", qvec, privacy="public")
        http_fake.add_record("m-priv", qvec, privacy="local-private")
        http_fake.add_record("m-alpha", qvec, tenant="alpha", privacy="public")
        p_http = pkg.factory(
            {
                "endpoint": http_fake.url,
                "embedder": emb,
                "expected_authority_head": "pkg-head-1",
            }
        )
        assert p_http.available() == Availability.ok()
        found_http = p_http.search(
            "homelab backup", limit=5, budget=RecallBudget(), tenant="", as_of=None
        )
        assert [c.ref for c in found_http] == ["m-backup"]
        assert p_http.projection_version == "pkg-v1"
        assert http_fake.connections_opened == 1

    with PkgFakeQmdMcp(
        results=[
            {"file": "safe-notes/guides/setup.md", "score": 0.91, "snippet": "NO_LEAK"},
            {"file": "fleet-memory/bad.md", "score": 0.99},
        ],
        embedder=_identity_dict(),
        event_stream=True,
    ) as qmd_fake:
        p_qmd = pkg.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": qmd_fake.url,
                "collection": "safe-notes",
                "embedder": emb,
            }
        )
        assert p_qmd.available() == Availability.ok()
        found_qmd = p_qmd.search("setup", limit=5, budget=RecallBudget(), tenant="", as_of=None)
        assert [(c.ref, c.ref_kind) for c in found_qmd] == [("guides/setup.md", "path")]
        assert len(qmd_fake.tool_calls()) == 1
        assert "NO_LEAK" not in repr(found_qmd[0])


def test_w4_r2_c1_row_admitted_fails_closed_on_malformed_or_string_tags() -> None:
    pkg = _remote_pkg()
    emb = WordsEmbedder()
    hostile_rows: list[dict[str, Any]] = [
        {
            "id": "m-str-priv",
            "score": 0.99,
            "tenant": "",
            "privacy": "public",
            "tags": "private",
        },
        {
            "id": "m-str-local",
            "score": 0.98,
            "tenant": "",
            "privacy": "public",
            "tags": "local-private",
        },
        {
            "id": "m-int-elem",
            "score": 0.97,
            "tenant": "",
            "privacy": "public",
            "tags": ["ok", 123],
        },
        {
            "id": "m-int-tags",
            "score": 0.96,
            "tenant": "",
            "privacy": "public",
            "tags": 123,
        },
        {
            "id": "m-none-tags",
            "score": 0.95,
            "tenant": "",
            "privacy": "public",
            "tags": None,
        },
        {
            "id": "m-dict-tags",
            "score": 0.94,
            "tenant": "",
            "privacy": "public",
            "tags": {"local-private": True},
        },
        {
            "id": "m-sens-secret",
            "score": 0.93,
            "tenant": "",
            "privacy": "public",
            "tags": ["sensitivity:secret"],
        },
        {
            "id": "m-clean",
            "score": 0.70,
            "tenant": "",
            "privacy": "public",
            "tags": ["homelab", "infra"],
        },
    ]

    with FakeMemfwHttp(embedder=_identity_dict(), results_fn=lambda _b: hostile_rows) as fake:
        cfg = pkg.Settings.from_mapping({"endpoint": fake.url, "embedder": emb})
        provider = pkg.RemoteRecallProvider(cfg, embedder=emb)
        try:
            found = provider.search(
                "homelab", limit=20, budget=RecallBudget(), tenant="", as_of=None
            )
            assert [c.ref for c in found] == ["m-clean"]
        finally:
            provider.close()


def test_w4_r2_i1_forbidden_collection_semicolon_and_pre_dotdot_segments() -> None:
    pkg = _remote_pkg()
    assert pkg.is_forbidden_collection("fleet-memory;v=1") is True
    assert pkg.is_forbidden_collection("fleet-memory/../safe") is True
    assert pkg.is_forbidden_collection("fleet-memory/..") is True
    assert pkg.is_forbidden_collection("qmd://fleet-memory;x=1/doc.md") is True
    assert pkg.is_forbidden_collection("safe/fleet-memory/../other") is False
    assert pkg.is_forbidden_collection("memfw-memory") is False

    for bad_col in ("fleet-memory;v=1", "fleet-memory/../safe", "fleet-memory/.."):
        with pytest.raises(ValueError, match="^forbidden_collection$"):
            pkg.Settings.from_mapping({"collection": bad_col, "verify_embedder": False})

    hostile_rows: list[dict[str, Any]] = [
        {
            "id": "m-safe",
            "score": 0.99,
            "tenant": "",
            "privacy": "public",
            "collection": "fleet-memory;v=1",
        },
        {
            "id": "m-safe",
            "score": 0.98,
            "tenant": "",
            "privacy": "public",
            "file": "fleet-memory/../safe/x.md",
        },
        {
            "id": "m-safe",
            "score": 0.97,
            "tenant": "",
            "privacy": "public",
            "file": "fleet-memory;v=1/x.md",
        },
        {"id": "m-good", "score": 0.60, "tenant": "", "privacy": "public"},
    ]

    with FakeMemfwHttp(
        omit_embedder_in_health=True,
        omit_embedder_in_search=True,
        results_fn=lambda _b: hostile_rows,
    ) as fake:
        provider = pkg.factory({"endpoint": fake.url, "collection": "", "verify_embedder": False})
        try:
            found = provider.search(
                "homelab", limit=20, budget=RecallBudget(), tenant="", as_of=None
            )
            assert [c.ref for c in found] == ["m-good"]
        finally:
            provider.close()


def test_w4_r2_i2_ssh_o_space_separated_setenv_and_forwarding_aliases() -> None:
    pkg = _remote_pkg()
    bad_arg_lists: tuple[list[str], ...] = (
        ["-o", "SetEnv token=topsecret_val_999"],
        ["-o SetEnv token=topsecret_val_999"],
        ["-oSetEnv token=topsecret_val_999"],
        ["-o", "LocalForward=8080 127.0.0.1:80"],
        ["-o", "RemoteForward=9000 127.0.0.1:90"],
        ["-o", "DynamicForward=1080"],
        ["-o", "RemoteCommand=id"],
    )

    for bad_args in bad_arg_lists:
        with pytest.raises(ValueError) as caught_args:
            pkg.Settings.from_mapping(
                {
                    "backend": "ssh-stdin-json",
                    "ssh_target": "memfw@memfw-remote.example.ts.net",
                    "ssh_args": bad_args,
                    "verify_embedder": False,
                }
            )
        assert str(caught_args.value) in {"inline_secret_forbidden", "forbidden_ssh_option"}
        assert "topsecret_val_999" not in str(caught_args.value)
        assert "topsecret_val_999" not in repr(caught_args.value)

        with pytest.raises(ValueError) as caught_cmd:
            pkg.Settings.from_mapping(
                {
                    "backend": "ssh-stdin-json",
                    "ssh_command": ["ssh", *bad_args, "remote.example"],
                    "verify_embedder": False,
                }
            )
        assert str(caught_cmd.value) in {"inline_secret_forbidden", "forbidden_ssh_option"}
        assert "topsecret_val_999" not in str(caught_cmd.value)
        assert "topsecret_val_999" not in repr(caught_cmd.value)


def test_w4_r2_i3_no_dim_embedder_parity_across_settings_and_provider() -> None:
    pkg = _remote_pkg()

    class NoDimLocalEmbedder:
        model = "tiny-embed"

        def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
            del role
            return [[0.1] for _ in texts]

    class RemoteNoDimEmbedder:
        endpoint = "https://embed.example/v1/embeddings"
        model = "tiny-embed"

        def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
            del role
            return [[0.1] for _ in texts]

    local_emb = NoDimLocalEmbedder()
    remote_emb = RemoteNoDimEmbedder()

    with FakeMemfwHttp(omit_embedder_in_health=True, omit_embedder_in_search=True) as fake:
        cfg_b = pkg.Settings.from_mapping(
            {
                "endpoint": fake.url,
                "tier": "B",
                "verify_embedder": False,
                "embedder": local_emb,
            }
        )
        assert cfg_b.embedder_identity is None
        p_b = pkg.factory(
            {
                "endpoint": fake.url,
                "tier": "B",
                "verify_embedder": False,
                "embedder": local_emb,
            }
        )
        try:
            assert p_b.lexical is True
            assert p_b.local_identity is None
            assert p_b.available() == Availability.ok()
        finally:
            p_b.close()

        cfg_c = pkg.Settings.from_mapping(
            {
                "endpoint": fake.url,
                "tier": "C",
                "verify_embedder": False,
                "embedder": remote_emb,
            }
        )
        assert cfg_c.embedder_identity is None
        p_c = pkg.factory(
            {
                "endpoint": fake.url,
                "tier": "C",
                "verify_embedder": False,
                "embedder": remote_emb,
            }
        )
        try:
            assert p_c.lexical is True
            assert p_c.local_identity is None
            assert p_c.available() == Availability.ok()
        finally:
            p_c.close()

        with pytest.raises(ValueError, match="^tier_b_local_embedder_required$"):
            pkg.Settings.from_mapping(
                {
                    "endpoint": fake.url,
                    "tier": "B",
                    "verify_embedder": False,
                    "embedder": remote_emb,
                }
            )

        cfg_b_clean = pkg.Settings.from_mapping(
            {"endpoint": fake.url, "tier": "B", "verify_embedder": False}
        )
        with pytest.raises(ValueError, match="^tier_b_local_embedder_required$"):
            pkg.RemoteRecallProvider(cfg_b_clean, embedder=remote_emb)


def test_w4_r2_minors_subprocess_index_stale_c1_header_and_triple_encoded_url(
    tmp_path: Path,
) -> None:
    from memfw_adapter_remote.config import normalized_endpoint
    from memfw_adapter_remote.transport import PersistentHttpTransport, RemoteTransportError

    pkg = _remote_pkg()
    fake_ssh = tmp_path / "fake_ssh_index_stale.py"
    fake_ssh.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "_ = sys.stdin.read()\n"
        "sys.stdout.write(json.dumps({'ok': False, 'error_code': 'index_stale'}))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)
    provider = pkg.factory(
        {
            "backend": "ssh-stdin-json",
            "ssh_target": "memfw@memfw-remote.example.ts.net",
            "ssh_binary": str(fake_ssh),
            "verify_embedder": False,
        }
    )
    with pytest.raises(ProviderUnavailable) as caught_stale:
        provider.search("homelab", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert caught_stale.value.code == "index_stale"

    triple_encoded = "http://127.0.0.1:8080/a/%25252e%25252e/b"
    assert pkg.check_endpoint(triple_encoded) != ""
    with pytest.raises(ValueError, match="^bad_url$"):
        normalized_endpoint(triple_encoded)

    with FakeMemfwHttp(omit_embedder_in_health=True, omit_embedder_in_search=True) as fake:
        port = int(fake.url.rsplit(":", 1)[1])
        transport = PersistentHttpTransport("http", "127.0.0.1", port)
        try:
            with pytest.raises(RemoteTransportError) as t_caught:
                transport.request(
                    "GET",
                    "/health",
                    headers={"X-Memfw-Token": "SECRET_C1_VAL\x85evil"},
                )
            assert t_caught.value.code == "unauthorized"
            assert "SECRET_C1_VAL" not in str(t_caught.value)
            assert "SECRET_C1_VAL" not in repr(t_caught.value)
            assert fake.requests == []
        finally:
            transport.close()


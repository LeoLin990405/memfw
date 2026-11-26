"""Shared fixtures for the 0.6.0 recall-line acceptance suite.

This suite is **black box**.  It never imports a private module and never
reads a private file: it only calls the public API that the ref under test
ships (``memfw``, ``memfw.ports.types``, ``memfw.recall``,
``memfw_adapter_qdrant``, ``memfw_adapter_remote``, ``memfw.mcp.server``).

Everything here is synthetic: no real vault, note tree, conversation store or
private evaluation set is read, and no network beyond a loopback HTTP server
this suite starts itself is touched.

Two helpers live here because more than one test file needs them:

* :func:`synthetic_vault` -- a throwaway vault directory with one memory;
* :func:`fake_http_server` -- a stdlib loopback HTTP server whose responses
  a test scripts, used to exercise the Qdrant and remote adapters.

Each test file may also define its own local helpers; this module is owned by
the suite owner and must not be edited by test-file writers.
"""

from __future__ import annotations

import http.server
import ipaddress
import json
import socket
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

#: A fixed instant used everywhere instead of ``datetime.now()`` so that the
#: assertions do not depend on the wall clock.
NOW_ISO = "2026-01-01T00:00:00+00:00"

#: The privacy classes the contract knows about.
PRIVACY_CLASSES = ("public", "shared", "local-private", "unknown")


def write_memory(vault: Path, name: str, **frontmatter: Any) -> Path:
    """Write one synthetic memory file into ``vault`` and return its path.

    The file is a plain YAML frontmatter document -- no real memory format is
    required by anything in this suite, only a file that exists on disk.
    """
    lines = ["---"]
    for key, value in frontmatter.items():
        lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    lines.append("---")
    lines.append("")
    lines.append(f"合成记忆 {name}。")
    lines.append("")
    path = vault / "memories" / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


@pytest.fixture
def synthetic_vault(tmp_path: Path) -> Path:
    """A throwaway vault directory holding one public memory."""
    vault = tmp_path / "vault"
    (vault / "memories").mkdir(parents=True, exist_ok=True)
    write_memory(vault, "alpha", privacy="public", title="合成记忆 alpha")
    return vault


class _Handler(http.server.BaseHTTPRequestHandler):
    """Answers every request from the scripted route table."""

    routes: dict[tuple[str, str], Callable[[Any], tuple[int, Any]]] = {}

    def _dispatch(self) -> None:
        key = (self.command, self.path.split("?", 1)[0])
        handler = self.routes.get(key)
        if handler is None:
            body = json.dumps({"error": "not scripted"}).encode("utf-8")
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        length = int(self.headers.get("Content-Length") or 0)
        payload: Any = None
        if length:
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except ValueError:
                payload = raw.decode("utf-8", "replace")
        status, answer = handler(payload)
        body = answer if isinstance(answer, bytes) else json.dumps(answer).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _dispatch
    do_POST = _dispatch
    do_PUT = _dispatch

    def log_message(self, *args: Any) -> None:  # pragma: no cover - quiet
        """Keep the test output clean."""


class FakeHTTP:
    """A loopback HTTP server whose responses the test scripts."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], Callable[[Any], tuple[int, Any]]] = {}
        self.requests: list[tuple[str, str, Any]] = []
        handler = type("_ScriptedHandler", (_Handler,), {"routes": self.routes})
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> FakeHTTP:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    # -- scripting ---------------------------------------------------------
    def route(
        self,
        method: str,
        path: str,
        status: int = 200,
        answer: Any = None,
    ) -> FakeHTTP:
        """Answer ``method path`` with ``status`` and ``answer``.

        ``answer`` may be a mapping (sent as JSON), a ``bytes`` object (sent
        verbatim) or a callable taking the request body and returning
        ``(status, answer)``.
        """
        if callable(answer):
            handler = answer
        else:
            payload = answer
            handler = lambda _body: (status, payload)  # noqa: E731
        self.routes[(method.upper(), path)] = handler
        return self

    def record(self, method: str, path: str) -> None:
        """Record every request the adapter makes (for assertions)."""
        original = self.routes.get((method.upper(), path))

        def wrapper(body: Any) -> tuple[int, Any]:
            self.requests.append((method.upper(), path, body))
            if original is None:
                return 404, {"error": "not scripted"}
            return original(body)

        self.routes[(method.upper(), path)] = wrapper


@pytest.fixture
def fake_http() -> Iterator[FakeHTTP]:
    """A running loopback HTTP server; routes are scripted by the test."""
    server = FakeHTTP().start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def mcp_server() -> Any:
    """The ``memfw.mcp.server`` module of the ref under test.

    The MCP runtime (``fastmcp`` / ``mcp``) is deliberately **not** installed
    in this environment, and the suite must not depend on it: the contract's
    switch resolution, tool registry, clearance parsing and argument guards
    are all reachable as plain Python.
    """
    import memfw.mcp.server as module

    return module


# ---------------------------------------------------------------------------
# The loopback-only network guard
# ---------------------------------------------------------------------------
#
# The repository's own ``tests/conftest.py`` installs an autouse
# ``disable_network`` fixture that blocks *every* socket.  Two of the items in
# this suite have to talk to loopback fakes -- the Qdrant and remote adapters
# speak HTTP to a local service, and the contracts require the fakes to bind
# ``127.0.0.1:0`` and forbid touching any real host -- so the blanket block is
# replaced by a **narrower** one: loopback destinations are allowed, every
# other destination still raises.
#
# The repository's conftest is **not** modified.  This fixture is deliberately
# **not** autouse: the other four test files keep running under the
# repository's full block, and only the two that need a loopback server ask
# for it with ``pytest.mark.usefixtures("loopback_network")``.

#: Host names that count as loopback.
_LOOPBACK_NAMES = frozenset({"localhost"})


def _is_loopback_host(host: Any) -> bool:
    """Is this host a loopback address?"""
    if not isinstance(host, str) or not host:
        return False
    if host.lower() in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _is_loopback_destination(address: Any) -> bool:
    """Is this socket destination loopback?

    Accepts the shapes ``socket.connect`` accepts: a ``(host, port)`` pair, a
    pre-built address object, or an ``AF_UNIX`` path (which is never loopback
    for our purposes and is therefore refused).
    """
    if isinstance(address, tuple) and len(address) >= 2:
        return _is_loopback_host(address[0])
    if isinstance(address, (str, bytes)):
        return False
    if hasattr(address, "host"):
        try:
            return _is_loopback_host(address.host)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            return False
    return False


@pytest.fixture
def loopback_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow loopback sockets only, for the duration of one test.

    The repository's ``disable_network`` fixture is requested first so that its
    blanket block is guaranteed to be installed before the originals are
    captured -- the originals are taken from the ``_socket`` module, which the
    repository's patch does not touch (it patches the Python-level ``socket``
    module attributes).
    """
    try:
        request.getfixturevalue("disable_network")
    except pytest.FixtureLookupError:  # pragma: no cover - older refs
        pass

    import _socket

    real_connect = _socket.socket.connect
    real_connect_ex = _socket.socket.connect_ex
    real_getaddrinfo = _socket.getaddrinfo

    def guarded_connect(self: Any, address: Any) -> Any:
        if not _is_loopback_destination(address):
            raise AssertionError("acceptance tests may only open loopback sockets")
        return real_connect(self, address)

    def guarded_connect_ex(self: Any, address: Any) -> Any:
        if not _is_loopback_destination(address):
            raise AssertionError("acceptance tests may only open loopback sockets")
        return real_connect_ex(self, address)

    def guarded_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        # Resolving an external name would leak a DNS query; only loopback
        # names may be resolved at all.
        if not _is_loopback_host(host):
            raise AssertionError("acceptance tests may only resolve loopback names")
        return real_getaddrinfo(host, port, *args, **kwargs)

    def guarded_create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        if not _is_loopback_destination(address):
            raise AssertionError("acceptance tests may only open loopback sockets")
        timeout = args[0] if args else kwargs.get("timeout", socket._GLOBAL_DEFAULT_TIMEOUT)
        source_address = args[1] if len(args) > 1 else kwargs.get("source_address")
        error: OSError | None = None
        for family, socktype, proto, _canonname, sockaddr in real_getaddrinfo(
            address[0], address[1], 0, socket.SOCK_STREAM
        ):
            sock = socket.socket(family, socktype, proto)
            try:
                if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                    sock.settimeout(timeout)
                if source_address:
                    sock.bind(source_address)
                sock.connect(sockaddr)
                return sock
            except OSError as exc:
                error = exc
                sock.close()
        if error is not None:
            raise error
        raise OSError("getaddrinfo returns an empty list")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)

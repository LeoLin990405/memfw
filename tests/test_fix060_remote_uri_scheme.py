"""0.6.0 fix F1: a forbidden collection written as the URI scheme must drop the row.

Spec ``remote-recall`` scenario "forbidden collection via uri": when a row's
``uri`` points into a forbidden collection the row is not returned, as for
``collection``, ``file`` and ``path``.  The path spelling (``fleet-memory/a.md``)
was already dropped; the scheme spelling (``fleet-memory://a.md``) was not.

All data here is synthetic.  The end-to-end cases use a loopback-only fake
memfw-http/3 server; no other socket is allowed.
"""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from memfw.ports import RecallBudget

_CONNECT = socket.socket.connect
_CONNECT_EX = socket.socket.connect_ex
_CREATE = socket.create_connection
_GETADDRINFO = socket.getaddrinfo
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})

ROUTING_FIELDS = ("uri", "file", "path")

# The collection name sits in the scheme position (possibly behind a wrapper).
SCHEME_SPELLINGS = (
    "fleet-memory://a.md",
    "fleet-memory://notes/a.md",
    "fleet-memory-legacy://a.md",
    "FLEET-MEMORY://a.md",
    "Fleet-Memory-Legacy://x/a.md",
    "fleet-memory:a.md",
    "fleet-memory:/a.md",
    "fleet-memory:///a.md",
    "fleet-memory:",
    "fleet-memory://",
    "fleet-memory://a.md?x=1",
    "fleet-memory://a.md#frag",
    " fleet-memory://a.md ",
    "fleet-memory:\\a.md",
    "fleet%2Dmemory://a.md",
    "%66leet-memory://a.md",
    "fleet-memory%3A%2F%2Fa.md",
    "fleet%252Dmemory://a.md",
    "fleet-memory%253A%252F%252Fa.md",
    "qmd://fleet-memory://a.md",
    "qmd:fleet-memory://a.md",
    "qmd:fleet-memory:a.md",
    "memfw:fleet-memory://a.md",
    "https:fleet-memory:a.md",
    # A scheme followed by a path into the forbidden collection.
    "file:///fleet-memory/a.md",
    "file:fleet-memory/a.md",
    "memfw://fleet-memory/a.md",
    # A chain of more than 16 scheme tokens fails closed.
    "a:" * 17 + "safe-notes/a.md",
)

# Must stay admitted: exact-name matching only, no new refusal of unknown schemes.
KEPT_SPELLINGS = (
    "safe-notes/a.md",
    "qmd://safe-notes/a.md",
    "memfw://safe-notes/a.md",
    "https://example.test/safe-notes/a.md",
    "safe-notes:a.md",
    "notes/fleet-memory.md",
    "https://example.test/notes/fleet-memory.md",
    "fleet-memory-other://a.md",
    "myfleet-memory://a.md",
    "fleet-memory+x://a.md",
    "C:/notes/a.md",
    "C:\\notes\\a.md",
    "docs/a:b.md",
    "notes/fleet-memory:a.md",
    "mailto:fleet-memory@example.test",
)


@pytest.fixture(autouse=True)
def _loopback_only(disable_network: None, monkeypatch: pytest.MonkeyPatch) -> None:
    del disable_network

    def _host(address: Any) -> str:
        return str(address[0]) if isinstance(address, tuple) and address else str(address)

    def _guard(real: Any, idx: int) -> Any:
        def _call(*args: Any, **kwargs: Any) -> Any:
            if _host(args[idx]) not in _LOOPBACK:
                raise AssertionError("Tests must not open network sockets")
            return real(*args, **kwargs)

        return _call

    monkeypatch.setattr(socket.socket, "connect", _guard(_CONNECT, 1))
    monkeypatch.setattr(socket.socket, "connect_ex", _guard(_CONNECT_EX, 1))
    monkeypatch.setattr(socket, "create_connection", _guard(_CREATE, 0))
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, *a, **k: _guard(_GETADDRINFO, 0)(host, *a, **k)
    )


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        del request, client_address


class _FakeMemfwHttp:
    """Loopback fake memfw-http/3 server (fts mode, no embedder)."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                del format, args

            def _send(self, payload: dict[str, Any]) -> None:
                data = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("MemFW-Contract", "memfw-http/3")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                self._send(
                    {
                        "ok": True,
                        "service": "memfw",
                        "contract": "memfw-http/3",
                        "index_present": True,
                        "contracts": ["memfw-http/2", "memfw-http/3"],
                        "modes": ["fts", "semantic"],
                        "endpoints": ["/health", "/search"],
                    }
                )

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                if length > 0:
                    self.rfile.read(length)
                self._send(
                    {
                        "ok": True,
                        "contract": "memfw-http/3",
                        "mode": "fts",
                        "degraded": False,
                        "errors": [],
                        "results": list(parent.rows),
                    }
                )

        self._server = _QuietServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> _FakeMemfwHttp:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def _row(field: str, value: str, row_id: str = "m1") -> dict[str, Any]:
    return {"id": row_id, "score": 0.9, "privacy": "public", field: value}


@pytest.mark.parametrize("field", ROUTING_FIELDS)
@pytest.mark.parametrize("value", SCHEME_SPELLINGS)
def test_scheme_spelled_forbidden_collection_is_forbidden(field: str, value: str) -> None:
    from memfw_adapter_remote.provider import _row_forbidden

    assert _row_forbidden(_row(field, value)) is True, f"{field}={value!r}"


@pytest.mark.parametrize("field", ROUTING_FIELDS)
@pytest.mark.parametrize("value", KEPT_SPELLINGS)
def test_other_schemes_and_lookalike_names_are_not_newly_refused(field: str, value: str) -> None:
    from memfw_adapter_remote.provider import _row_forbidden

    assert _row_forbidden(_row(field, value)) is False, f"{field}={value!r}"


def test_path_spelling_still_forbidden() -> None:
    from memfw_adapter_remote.provider import _row_forbidden

    for field in ROUTING_FIELDS:
        assert _row_forbidden(_row(field, "fleet-memory/a.md")) is True
        assert _row_forbidden(_row(field, "qmd://fleet-memory/a.md")) is True


@pytest.mark.parametrize("field", ROUTING_FIELDS)
@pytest.mark.parametrize(
    "value",
    (
        "fleet-memory://a.md",
        "FLEET-MEMORY://a.md",
        "fleet-memory-legacy://a.md",
        "fleet%2Dmemory://a.md",
        "qmd://fleet-memory://a.md",
    ),
)
def test_end_to_end_memfw_http_drops_scheme_row_keeps_safe_row(field: str, value: str) -> None:
    import memfw_adapter_remote

    rows = [
        _row(field, value, row_id="m-bad"),
        _row(field, "safe-collection/a.md", row_id="m-ok"),
        _row(field, "fleet-memory-other://a.md", row_id="m-lookalike"),
    ]
    with _FakeMemfwHttp(rows) as srv:
        provider = memfw_adapter_remote.factory(
            {"endpoint": srv.url, "collection": "safe-collection", "verify_embedder": False}
        )
        found = provider.search(
            "hello",
            limit=10,
            budget=RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
    assert [c.ref for c in found] == ["m-ok", "m-lookalike"]

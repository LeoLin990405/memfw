"""TDD regression tests for remote recall HTTP 400 -> bad_request reason code (rev=31 D1)."""

from __future__ import annotations

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from memfw.ports import Availability, ProviderUnavailable, RecallBudget

_CONNECT = socket.socket.connect
_CONNECT_EX = socket.socket.connect_ex
_CREATE = socket.create_connection
_GETADDRINFO = socket.getaddrinfo
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})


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


class _FixedStatusHttp:
    def __init__(self, status: int, *, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self.extra_headers = headers or {}
        self.requests: list[tuple[str, str]] = []
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                del format, args

            def _reply(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                if length > 0:
                    self.rfile.read(length)
                parent.requests.append((self.command, self.path))
                body = b'{"error": "status_override"}'
                self.send_response(parent.status)
                for key, val in parent.extra_headers.items():
                    self.send_header(key, val)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                self._reply()

            def do_POST(self) -> None:
                self._reply()

        self._server = _QuietServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        host_text = host.decode("ascii") if isinstance(host, bytes) else host
        return f"http://{host_text}:{port}"

    def __enter__(self) -> _FixedStatusHttp:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def test_http_400_maps_to_bad_request_end_to_end() -> None:
    import memfw_adapter_remote

    with _FixedStatusHttp(400) as srv:
        provider = memfw_adapter_remote.factory(
            {"endpoint": srv.url, "verify_embedder": False, "timeout_seconds": 1.5}
        )
        avail = provider.available()
        assert avail == Availability.missing("bad_request")
        assert avail.reason == "bad_request"
        with pytest.raises(ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == "bad_request"


def test_transport_status_error_unit_mapping() -> None:
    from memfw_adapter_remote.transport import _status_error

    err_400 = _status_error(400)
    assert err_400.code == "bad_request"
    assert err_400.status == 400

    assert _status_error(401).code == "unauthorized"
    assert _status_error(403).code == "unauthorized"
    assert _status_error(404).code == "http_404"
    assert _status_error(429).code == "rate_limited"
    for code in (500, 502, 503):
        assert _status_error(code).code == "upstream_error"


@pytest.mark.parametrize(
    "status,expected",
    [
        (400, "bad_request"),
        (401, "unauthorized"),
        (403, "unauthorized"),
        (429, "rate_limited"),
        (503, "upstream_error"),
        (302, "redirect_refused"),
    ],
)
def test_other_http_status_reason_codes_unchanged(status: int, expected: str) -> None:
    import memfw_adapter_remote

    extra = {"Location": "http://127.0.0.1:9/other"} if status == 302 else {}
    with _FixedStatusHttp(status, headers=extra) as srv:
        provider = memfw_adapter_remote.factory(
            {"endpoint": srv.url, "verify_embedder": False, "timeout_seconds": 1.5}
        )
        assert provider.available().reason == expected
        with pytest.raises(ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == expected

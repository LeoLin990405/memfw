from __future__ import annotations

import socket
import threading

import pytest

from eval.tool import rerank as rerank_mod
from eval.tool.rerank import _AttemptSocket


class _FakeSocket:
    def __init__(self) -> None:
        self.shutdown_calls: list[int] = []
        self.close_calls = 0

    def shutdown(self, how: int) -> None:
        self.shutdown_calls.append(how)

    def close(self) -> None:
        self.close_calls += 1


def test_cancel_closes_registered_socket() -> None:
    attempt = _AttemptSocket()
    sock = _FakeSocket()

    attempt.register(sock)  # type: ignore[arg-type]
    attempt.cancel()

    assert sock.close_calls == 1
    assert sock.shutdown_calls == [socket.SHUT_RDWR]


def test_socket_registered_after_cancel_is_closed_immediately() -> None:
    attempt = _AttemptSocket()
    sock = _FakeSocket()

    attempt.cancel()
    attempt.register(sock)  # type: ignore[arg-type]

    assert sock.close_calls == 1
    assert sock.shutdown_calls == [socket.SHUT_RDWR]


def test_open_timeout_closes_the_registered_attempt_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    sock = _FakeSocket()
    release_worker = threading.Event()

    def blocked_open_once(
        _request: object,
        _timeout: float,
        *,
        attempt: _AttemptSocket | None = None,
    ) -> bytes:
        assert attempt is not None
        attempt.register(sock)  # type: ignore[arg-type]
        release_worker.wait(timeout=1)
        return b"{}"

    monkeypatch.setattr(rerank_mod, "_open_once", blocked_open_once)
    request = rerank_mod.urllib.request.Request("http://127.0.0.1:1/")
    try:
        with pytest.raises(TimeoutError, match="^reranker_error$"):
            rerank_mod._open(request, timeout=0.01)
        assert sock.close_calls == 1
        assert sock.shutdown_calls == [socket.SHUT_RDWR]
    finally:
        release_worker.set()

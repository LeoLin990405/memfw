"""Fixtures for the ``rerank-default-llamacpp`` acceptance suite (0.8.0, A2.10).

Normative documents (the only ones the assertions are derived from):

* OpenSpec change ``rerank-default-llamacpp`` -- ``specs/rerank/spec.md``
  (requirement "Default rerank backend", three scenarios);
* ``contracts/rerank-http-v1.md`` §1.3–§1.6, §2, §7.1–§7.2, §7.10;
* ``contracts/rerank-v1.md`` (v1.1);
* ``openspec-draft/CONVENTIONS.md`` §6.1 (tester checklist).

Discipline: black box (no implementation source read), synthetic data only
(every note, query and candidate is made up in ``tmp_path``), loopback only
(fake ``/v1/rerank`` and ``/rerank`` services on ``127.0.0.1`` with an
ephemeral port), nothing downloaded, nothing installed.

A missing public entry makes a test **fail with a readable reason**; nothing in
this suite skips.
"""

from __future__ import annotations

import ipaddress
import socket
import sys
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from _rrdefault_helpers import PROXY_VARS, FakeRerankService  # noqa: E402

#: Real socket primitives, captured at import (collection) time -- before the
#: repository-wide ``disable_network`` fixture replaces them for each test.
_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex
_REAL_CREATE_CONNECTION = socket.create_connection
_REAL_GETADDRINFO = socket.getaddrinfo


def _is_loopback(host: Any) -> bool:
    text = str(host)
    return text.startswith("127.") or text in {"::1", "0:0:0:0:0:0:0:1", "localhost"}


def _is_numeric(host: Any) -> bool:
    try:
        ipaddress.ip_address(str(host))
    except ValueError:
        return False
    return True


def _host_of(address: Any) -> Any:
    return address[0] if isinstance(address, tuple) else address


@pytest.fixture(autouse=True)
def _rrdefault_loopback_only(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Allow loopback, refuse every other address before a socket connects.

    The repository guard denies every socket (the fake service would be
    unreachable); this nested autouse fixture runs after it and narrows the
    rule to "loopback only".  Remote names are never resolved.
    """

    def connect(self: Any, address: Any) -> Any:
        if self.family in (socket.AF_INET, socket.AF_INET6) and not _is_loopback(_host_of(address)):
            raise AssertionError(f"测试不得连接非回环地址：{_host_of(address)!r}")
        return _REAL_CONNECT(self, address)

    def connect_ex(self: Any, address: Any) -> Any:
        if self.family in (socket.AF_INET, socket.AF_INET6) and not _is_loopback(_host_of(address)):
            raise AssertionError(f"测试不得连接非回环地址：{_host_of(address)!r}")
        return _REAL_CONNECT_EX(self, address)

    def create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        if not _is_loopback(_host_of(address)):
            raise AssertionError(f"测试不得连接非回环地址：{_host_of(address)!r}")
        return _REAL_CREATE_CONNECTION(address, *args, **kwargs)

    def getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host is not None and not _is_loopback(host) and not _is_numeric(host):
            raise AssertionError(f"测试不得解析远程主机名：{host!r}")
        return _REAL_GETADDRINFO(host, port, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    yield


@pytest.fixture(autouse=True)
def _rrdefault_clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No proxy, no forced fallback, no remote allowance."""
    for name in PROXY_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.delenv("MEMFW_EMBEDDING_ALLOW_REMOTE", raising=False)
    monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
    urllib.request._proxy = None  # type: ignore[attr-defined]  # noqa: SLF001
    yield
    urllib.request._proxy = None  # type: ignore[attr-defined]  # noqa: SLF001


@pytest.fixture
def jina_service() -> Iterator[FakeRerankService]:
    """A fake llama.cpp ``/v1/rerank`` (Jina/QMD dialect) on 127.0.0.1."""
    service = FakeRerankService(dialect="jina").start()
    try:
        yield service
    finally:
        service.stop()


@pytest.fixture
def tei_service() -> Iterator[FakeRerankService]:
    """A fake TEI ``/rerank`` on 127.0.0.1."""
    service = FakeRerankService(dialect="tei").start()
    try:
        yield service
    finally:
        service.stop()

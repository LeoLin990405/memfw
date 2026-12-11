"""TDD regression tests for 0.6.0 remote recall collection & privacy isolation (rev=32)."""

from __future__ import annotations

import hashlib
import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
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


class _WordsEmbedder:
    """Tiny deterministic local embedder (stdlib-only, no network)."""

    local = True
    model_name = "iso-test-model"
    model_version = "1"
    dimension = 4

    def embed(self, texts: list[str], *, role: str = "query") -> list[list[float]]:
        del role
        out: list[list[float]] = []
        for text in texts:
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            out.append([digest[i] / 255.0 for i in range(4)])
        return out


def _identity_dict() -> dict[str, Any]:
    from memfw_adapter_remote import unified_embedder_fingerprint

    return {
        "model": "iso-test-model",
        "version": "1",
        "dimension": 4,
        "fingerprint": unified_embedder_fingerprint("iso-test-model", "1", 4),
    }


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        del request, client_address


class _CustomMemfwHttp:
    """Loopback fake memfw-http/3 server allowing explicit null/non-string top-level fields."""

    def __init__(
        self,
        *,
        rows: list[dict[str, Any]] | None = None,
        health_extra: dict[str, Any] | None = None,
        search_extra: dict[str, Any] | None = None,
    ) -> None:
        self.rows = rows if rows is not None else []
        self.health_extra = health_extra or {}
        self.search_extra = search_extra or {}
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
                payload: dict[str, Any] = {
                    "ok": True,
                    "service": "memfw",
                    "contract": "memfw-http/3",
                    "index_present": True,
                    "embedder": _identity_dict(),
                }
                payload.update(parent.health_extra)
                self._send(payload)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                if length > 0:
                    self.rfile.read(length)
                payload: dict[str, Any] = {
                    "contract": "memfw-http/3",
                    "mode": "semantic",
                    "degraded": False,
                    "errors": [],
                    "embedder": _identity_dict(),
                    "results": list(parent.rows),
                }
                payload.update(parent.search_extra)
                self._send(payload)

        self._server = _QuietServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        host_text = host.decode("ascii") if isinstance(host, bytes) else host
        return f"http://{host_text}:{port}"

    def __enter__(self) -> _CustomMemfwHttp:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


class _CustomQmdMcp:
    """Loopback fake QMD MCP HTTP server allowing explicit top-level collection overrides."""

    def __init__(
        self,
        *,
        rows: list[dict[str, Any]] | None = None,
        init_extra: dict[str, Any] | None = None,
        result_extra: dict[str, Any] | None = None,
        sc_extra: dict[str, Any] | None = None,
    ) -> None:
        self.rows = rows if rows is not None else []
        self.init_extra = init_extra or {}
        self.result_extra = result_extra or {}
        self.sc_extra = sc_extra or {}
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                del format, args

            def _send(self, status: int, payload: Any, *, session: str | None = None) -> None:
                data = b"" if payload is None else json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                if session is not None:
                    self.send_header("Mcp-Session-Id", session)
                self.send_header("Connection", "close")
                self.end_headers()
                if data:
                    self.wfile.write(data)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                req = json.loads(raw.decode("utf-8"))
                method = req.get("method")
                req_id = req.get("id")
                if method == "initialize":
                    emb = _identity_dict()
                    init_res: dict[str, Any] = {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "serverInfo": {"name": "qmd", "version": "2.5.3", "embedder": emb},
                        "embedder": emb,
                    }
                    init_res.update(parent.init_extra)
                    self._send(
                        200,
                        {"jsonrpc": "2.0", "id": req_id, "result": init_res},
                        session="sess-iso-1",
                    )
                    return
                if method == "notifications/initialized":
                    self._send(202, None)
                    return
                sc: dict[str, Any] = {
                    "results": list(parent.rows),
                    "embedder": _identity_dict(),
                }
                sc.update(parent.sc_extra)
                res: dict[str, Any] = {
                    "content": [{"type": "text", "text": "ok"}],
                    "structuredContent": sc,
                }
                res.update(parent.result_extra)
                self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": res})

        self._server = _QuietServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        host_text = host.decode("ascii") if isinstance(host, bytes) else host
        return f"http://{host_text}:{port}/mcp"

    def __enter__(self) -> _CustomQmdMcp:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def _write_fake_ssh(
    tmp_path: Path,
    payload: dict[str, Any],
    name: str = "fake_ssh.py",
) -> str:
    script = tmp_path / name
    script.write_text(
        f"""#!{sys.executable}
import sys
_ = sys.stdin.read()
sys.stdout.write({json.dumps(payload)!r})
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return str(script)


@pytest.mark.load_sensitive  # fake ssh subprocess timing: known flaky since v0.8.1 (2026-12-09)
@pytest.mark.parametrize("bad_col", [None, "", "   ", 123, "other"])
def test_cross_collection_null_blank_non_string_and_mismatch_dropped_all_backends(
    tmp_path: Path,
    bad_col: Any,
) -> None:
    import memfw_adapter_remote

    emb = _WordsEmbedder()
    http_rows = [
        {"id": "m-bad", "score": 0.99, "collection": bad_col, "privacy": "public", "tenant": ""},
        {"id": "m-match", "score": 0.70, "collection": "notes", "privacy": "public", "tenant": ""},
        {"id": "m-missing", "score": 0.60, "privacy": "public", "tenant": ""},
    ]
    with _CustomMemfwHttp(rows=http_rows) as srv:
        p = memfw_adapter_remote.factory(
            {"endpoint": srv.url, "collection": "notes", "embedder": emb}
        )
        found = p.search("hello", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found] == ["m-match", "m-missing"]

    ssh_bin = _write_fake_ssh(
        tmp_path,
        {"ok": True, "embedder": _identity_dict(), "results": http_rows},
        name="ssh_col.py",
    )
    p_ssh = memfw_adapter_remote.factory(
        {
            "backend": "ssh-stdin-json",
            "ssh_target": "memfw@memfw-remote.example.ts.net",
            "ssh_binary": ssh_bin,
            "collection": "notes",
            "timeout_seconds": 5.0,
            "embedder": emb,
        }
    )
    found_ssh = p_ssh.search(
        "hello", limit=10, budget=RecallBudget(timeout_seconds=5.0), tenant="", as_of=None
    )
    assert [c.ref for c in found_ssh] == ["m-match", "m-missing"]

    qmd_rows = [
        {"file": "notes/bad.md", "score": 0.99, "collection": bad_col, "privacy": "public"},
        {"file": "notes/good.md", "score": 0.70, "collection": "notes", "privacy": "public"},
    ]
    with _CustomQmdMcp(rows=qmd_rows) as qmd:
        p_qmd = memfw_adapter_remote.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": qmd.url,
                "collection": "notes",
                "embedder": emb,
            }
        )
        try:
            found_qmd = p_qmd.search(
                "hello", limit=10, budget=RecallBudget(), tenant="", as_of=None
            )
            assert [c.ref for c in found_qmd] == ["good.md"]
        finally:
            p_qmd.close()


@pytest.mark.load_sensitive  # fake ssh subprocess timing: known flaky since v0.8.1 (2026-12-09)
@pytest.mark.parametrize(
    "bad_tag",
    [
        "privacy:none",
        "privacy:null",
        "privacy:",
        "privacy:   ",
        "PRIVACY:NONE",
        "  privacy:NULL  ",
        "privacy:restricted",
        "sensitivity:none",
        "sensitivity:null",
        "sensitivity:",
        "sensitivity:private",
        "sensitivity:public",
    ],
)
def test_privacy_and_sensitivity_non_admitted_tags_dropped_all_backends(
    tmp_path: Path,
    bad_tag: str,
) -> None:
    import memfw_adapter_remote

    emb = _WordsEmbedder()
    rows = [
        {"id": "m-bad-tag", "score": 0.95, "tags": [bad_tag], "tenant": ""},
        {"id": "m-ok-public", "score": 0.80, "tags": ["privacy:public"], "tenant": ""},
        {"id": "m-ok-fleet", "score": 0.75, "tags": ["privacy:fleet"], "tenant": ""},
    ]
    with _CustomMemfwHttp(rows=rows) as srv:
        p = memfw_adapter_remote.factory(
            {"endpoint": srv.url, "collection": "notes", "embedder": emb}
        )
        found = p.search("hello", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found] == ["m-ok-public", "m-ok-fleet"]

        p_pub = memfw_adapter_remote.factory(
            {
                "endpoint": srv.url,
                "collection": "notes",
                "clearance": "public",
                "embedder": emb,
            }
        )
        found_pub = p_pub.search("hello", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found_pub] == ["m-ok-public"]

    ssh_bin = _write_fake_ssh(
        tmp_path,
        {"ok": True, "embedder": _identity_dict(), "results": rows},
        name="ssh_tags.py",
    )
    p_ssh = memfw_adapter_remote.factory(
        {
            "backend": "ssh-stdin-json",
            "ssh_target": "memfw@memfw-remote.example.ts.net",
            "ssh_binary": ssh_bin,
            "timeout_seconds": 5.0,
            "embedder": emb,
        }
    )
    found_ssh = p_ssh.search(
        "hello", limit=10, budget=RecallBudget(timeout_seconds=5.0), tenant="", as_of=None
    )
    assert [c.ref for c in found_ssh] == ["m-ok-public", "m-ok-fleet"]

    qmd_rows = [
        {"file": "notes/bad.md", "score": 0.95, "tags": [bad_tag]},
        {"file": "notes/ok.md", "score": 0.80, "tags": ["privacy:public"]},
    ]
    with _CustomQmdMcp(rows=qmd_rows) as qmd:
        p_qmd = memfw_adapter_remote.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": qmd.url,
                "collection": "notes",
                "embedder": emb,
            }
        )
        try:
            found_qmd = p_qmd.search(
                "hello", limit=10, budget=RecallBudget(), tenant="", as_of=None
            )
            assert [c.ref for c in found_qmd] == ["ok.md"]
        finally:
            p_qmd.close()


@pytest.mark.load_sensitive  # fake ssh subprocess timing: known flaky since v0.8.1 (2026-12-09)
@pytest.mark.parametrize(
    "field",
    ["privacy", "privacy_class", "sensitivity", "collection", "file", "path", "uri"],
)
@pytest.mark.parametrize("bad_val", [None, "", "   ", 123, False])
def test_row_null_empty_non_string_fields_fail_closed(
    tmp_path: Path,
    field: str,
    bad_val: Any,
) -> None:
    import memfw_adapter_remote

    emb = _WordsEmbedder()
    bad_row: dict[str, Any] = {
        "id": "m-bad",
        "score": 0.99,
        "privacy": "public",
        "tenant": "",
        field: bad_val,
    }
    good_row: dict[str, Any] = {
        "id": "m-ok",
        "score": 0.50,
        "privacy": "public",
        "tenant": "",
    }
    rows = [bad_row, good_row]
    with _CustomMemfwHttp(rows=rows) as srv:
        p = memfw_adapter_remote.factory(
            {"endpoint": srv.url, "collection": "notes", "embedder": emb}
        )
        found = p.search("hello", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found] == ["m-ok"]

    ssh_bin = _write_fake_ssh(
        tmp_path,
        {"ok": True, "embedder": _identity_dict(), "results": rows},
        name="ssh_fields.py",
    )
    p_ssh = memfw_adapter_remote.factory(
        {
            "backend": "ssh-stdin-json",
            "ssh_target": "memfw@memfw-remote.example.ts.net",
            "ssh_binary": ssh_bin,
            "collection": "notes",
            "timeout_seconds": 5.0,
            "embedder": emb,
        }
    )
    found_ssh = p_ssh.search(
        "hello", limit=10, budget=RecallBudget(timeout_seconds=5.0), tenant="", as_of=None
    )
    assert [c.ref for c in found_ssh] == ["m-ok"]

    qmd_bad: dict[str, Any] = {
        "memory_id": "m-qmd-bad",
        "file": "notes/bad.md",
        "score": 0.99,
        "privacy": "public",
        field: bad_val,
    }
    qmd_good: dict[str, Any] = {
        "memory_id": "m-qmd-ok",
        "file": "notes/ok.md",
        "score": 0.50,
        "privacy": "public",
    }
    with _CustomQmdMcp(rows=[qmd_bad, qmd_good]) as qmd:
        p_qmd = memfw_adapter_remote.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": qmd.url,
                "collection": "notes",
                "embedder": emb,
            }
        )
        try:
            found_qmd = p_qmd.search(
                "hello", limit=10, budget=RecallBudget(), tenant="", as_of=None
            )
            assert [c.ref for c in found_qmd] == ["m-qmd-ok"]
        finally:
            p_qmd.close()


@pytest.mark.parametrize(
    "bad_uri",
    [
        "qmd://fleet-memory/a.md",
        "qmd://fleet-memory-legacy/a.md",
        "fleet-memory/a.md",
        "fleet%2dmemory/a.md",
        "memfw://fleet-memory/a.md",
        "memfw://fleet-memory:8080/a.md",
        "file:///fleet-memory/a.md",
        "https://host.ts.net/fleet-memory/a.md",
        "https://host.ts.net/fleet%2dmemory/a.md",
        "memfw:fleet-memory/a.md",
        "http://[bad",
    ],
)
def test_forbidden_collection_or_malformed_via_uri_dropped(bad_uri: str) -> None:
    import memfw_adapter_remote

    emb = _WordsEmbedder()
    rows = [
        {"id": "m-bad-uri", "score": 0.99, "uri": bad_uri, "privacy": "public", "tenant": ""},
        {
            "id": "m-ok-scheme",
            "score": 0.60,
            "uri": "https://host.ts.net/safe-notes/a.md",
            "privacy": "public",
            "tenant": "",
        },
        {
            "id": "m-ok-qmd",
            "score": 0.55,
            "uri": "qmd://safe-notes/a.md",
            "privacy": "public",
            "tenant": "",
        },
        {
            "id": "m-ok-rel",
            "score": 0.50,
            "uri": "safe-notes/a.md",
            "privacy": "public",
            "tenant": "",
        },
    ]
    with _CustomMemfwHttp(rows=rows) as srv:
        p = memfw_adapter_remote.factory(
            {"endpoint": srv.url, "collection": "safe-notes", "embedder": emb}
        )
        found = p.search("hello", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found] == ["m-ok-scheme", "m-ok-qmd", "m-ok-rel"]


@pytest.mark.load_sensitive  # fake ssh subprocess timing: known flaky since v0.8.1 (2026-12-09)
@pytest.mark.parametrize("bad_top_col", [None, "", "   ", 123, False])
def test_response_level_null_empty_or_non_string_collection_fails_closed(
    tmp_path: Path,
    bad_top_col: Any,
) -> None:
    import memfw_adapter_remote

    emb = _WordsEmbedder()
    valid_row = [{"id": "m-ok", "score": 0.9, "privacy": "public", "tenant": ""}]

    with _CustomMemfwHttp(
        rows=valid_row,
        health_extra={"collection": bad_top_col},
        search_extra={"collection": bad_top_col},
    ) as srv:
        p = memfw_adapter_remote.factory(
            {"endpoint": srv.url, "collection": "notes", "embedder": emb}
        )
        assert p.available() == Availability.missing("bad_response")
        with pytest.raises(ProviderUnavailable) as excinfo:
            p.search("hello", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert excinfo.value.code == "bad_response"

    ssh_bin = _write_fake_ssh(
        tmp_path,
        {
            "ok": True,
            "collection": bad_top_col,
            "embedder": _identity_dict(),
            "results": valid_row,
        },
        name="ssh_topcol.py",
    )
    p_ssh = memfw_adapter_remote.factory(
        {
            "backend": "ssh-stdin-json",
            "ssh_target": "memfw@memfw-remote.example.ts.net",
            "ssh_binary": ssh_bin,
            "collection": "notes",
            "timeout_seconds": 5.0,
            "embedder": emb,
        }
    )
    with pytest.raises(ProviderUnavailable) as exc_ssh:
        p_ssh.search(
            "hello", limit=10, budget=RecallBudget(timeout_seconds=5.0), tenant="", as_of=None
        )
    assert exc_ssh.value.code == "bad_response"

    qmd_valid = [{"file": "notes/ok.md", "score": 0.9, "privacy": "public"}]
    for loc in ("init_extra", "result_extra", "sc_extra"):
        with _CustomQmdMcp(rows=qmd_valid, **{loc: {"collection": bad_top_col}}) as qmd:
            p_qmd = memfw_adapter_remote.factory(
                {
                    "backend": "qmd-http",
                    "transport": "ssh-tunnel",
                    "endpoint": qmd.url,
                    "collection": "notes",
                    "embedder": emb,
                }
            )
            try:
                if loc == "init_extra":
                    assert p_qmd.available() == Availability.missing("bad_response")
                with pytest.raises(ProviderUnavailable) as exc_qmd:
                    p_qmd.search("hello", limit=10, budget=RecallBudget(), tenant="", as_of=None)
                assert exc_qmd.value.code == "bad_response"
            finally:
                p_qmd.close()


def test_missing_top_level_collection_keeps_existing_behaviour() -> None:
    import memfw_adapter_remote

    emb = _WordsEmbedder()
    valid_row = [{"id": "m-ok", "score": 0.9, "privacy": "public", "tenant": ""}]
    with _CustomMemfwHttp(rows=valid_row) as srv:
        p = memfw_adapter_remote.factory(
            {"endpoint": srv.url, "collection": "notes", "embedder": emb}
        )
        assert p.available() == Availability.ok()
        found = p.search("hello", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found] == ["m-ok"]


def test_unconfigured_collection_still_drops_null_blank_row_collection() -> None:
    import memfw_adapter_remote

    emb = _WordsEmbedder()
    rows = [
        {"id": "m-null", "score": 0.9, "collection": None, "privacy": "public", "tenant": ""},
        {"id": "m-empty", "score": 0.85, "collection": "", "privacy": "public", "tenant": ""},
        {"id": "m-space", "score": 0.80, "collection": "  ", "privacy": "public", "tenant": ""},
        {"id": "m-int", "score": 0.75, "collection": 42, "privacy": "public", "tenant": ""},
        {"id": "m-ok", "score": 0.50, "privacy": "public", "tenant": ""},
    ]
    with _CustomMemfwHttp(rows=rows) as srv:
        p = memfw_adapter_remote.factory({"endpoint": srv.url, "embedder": emb})
        found = p.search("hello", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found] == ["m-ok"]


def test_top_level_forbidden_collection_still_reports_forbidden_collection() -> None:
    import memfw_adapter_remote

    emb = _WordsEmbedder()
    valid_row = [{"id": "m-ok", "score": 0.9, "privacy": "public", "tenant": ""}]
    with _CustomMemfwHttp(
        rows=valid_row,
        health_extra={"collection": "fleet-memory"},
        search_extra={"collection": "fleet-memory"},
    ) as srv:
        p = memfw_adapter_remote.factory(
            {"endpoint": srv.url, "collection": "notes", "embedder": emb}
        )
        assert p.available() == Availability.missing("forbidden_collection")
        with pytest.raises(ProviderUnavailable) as excinfo:
            p.search("hello", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert excinfo.value.code == "forbidden_collection"


@pytest.mark.parametrize(
    "bad_uri",
    [
        "//host.ts.net/fleet-memory/a.md",
        "//fleet-memory:8080/a.md",
        "//user@fleet-memory/a.md",
        "://fleet-memory/a.md",
        "https://host.ts.net/fleet-memory\x00/a.md",
        "https://host.ts.net/fleet-memory%00/a.md",
        "https://[::1]:bad/safe/a.md",
        "memfw://fleet-memory./a.md",
        "https://user@fleet-memory@host.ts.net/a.md",
        "qmd:https://host.ts.net/fleet-memory/a.md",
        "fleet-\nmemory/a.md",
    ],
)
def test_protocol_relative_malformed_control_and_edge_uris_dropped(bad_uri: str) -> None:
    import memfw_adapter_remote

    emb = _WordsEmbedder()
    rows = [
        {"id": "m-bad-uri", "score": 0.99, "uri": bad_uri, "privacy": "public", "tenant": ""},
        {
            "id": "m-ok-proto-rel",
            "score": 0.60,
            "uri": "//host.ts.net/safe-notes/a.md",
            "privacy": "public",
            "tenant": "",
        },
        {
            "id": "m-ok-port",
            "score": 0.55,
            "uri": "https://host.ts.net:8443/safe-notes/a.md",
            "privacy": "public",
            "tenant": "",
        },
    ]
    with _CustomMemfwHttp(rows=rows) as srv:
        p = memfw_adapter_remote.factory(
            {"endpoint": srv.url, "collection": "safe-notes", "embedder": emb}
        )
        found = p.search("hello", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found] == ["m-ok-proto-rel", "m-ok-port"]


@pytest.mark.load_sensitive  # fake ssh subprocess timing: known flaky since v0.8.1 (2026-12-09)
def test_response_level_collection_mismatch_fails_closed_all_backends(tmp_path: Path) -> None:
    import memfw_adapter_remote

    emb = _WordsEmbedder()
    valid_row = [{"id": "m-leak", "score": 0.9, "privacy": "public", "tenant": ""}]

    with _CustomMemfwHttp(
        rows=valid_row,
        health_extra={"collection": "other-col"},
        search_extra={"collection": "other-col"},
    ) as srv_bad:
        p = memfw_adapter_remote.factory(
            {"endpoint": srv_bad.url, "collection": "notes", "embedder": emb}
        )
        assert p.available() == Availability.missing("bad_response")
        with pytest.raises(ProviderUnavailable) as excinfo:
            p.search("hello", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert excinfo.value.code == "bad_response"

    with _CustomMemfwHttp(
        rows=valid_row,
        health_extra={"collection": "notes"},
        search_extra={"collection": "notes"},
    ) as srv_ok:
        p_ok = memfw_adapter_remote.factory(
            {"endpoint": srv_ok.url, "collection": "notes", "embedder": emb}
        )
        assert p_ok.available() == Availability.ok()
        found_ok = p_ok.search("hello", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found_ok] == ["m-leak"]

    ssh_bin = _write_fake_ssh(
        tmp_path,
        {
            "ok": True,
            "collection": "other-col",
            "embedder": _identity_dict(),
            "results": valid_row,
        },
        name="ssh_mismatch_topcol.py",
    )
    p_ssh = memfw_adapter_remote.factory(
        {
            "backend": "ssh-stdin-json",
            "ssh_target": "memfw@memfw-remote.example.ts.net",
            "ssh_binary": ssh_bin,
            "collection": "notes",
            "timeout_seconds": 5.0,
            "embedder": emb,
        }
    )
    with pytest.raises(ProviderUnavailable) as exc_ssh:
        p_ssh.search(
            "hello", limit=10, budget=RecallBudget(timeout_seconds=5.0), tenant="", as_of=None
        )
    assert exc_ssh.value.code == "bad_response"

    qmd_valid = [{"file": "notes/ok.md", "score": 0.9, "privacy": "public"}]
    for loc in ("init_extra", "result_extra", "sc_extra"):
        with _CustomQmdMcp(rows=qmd_valid, **{loc: {"collection": "other-col"}}) as qmd:
            p_qmd = memfw_adapter_remote.factory(
                {
                    "backend": "qmd-http",
                    "transport": "ssh-tunnel",
                    "endpoint": qmd.url,
                    "collection": "notes",
                    "embedder": emb,
                }
            )
            try:
                if loc == "init_extra":
                    assert p_qmd.available() == Availability.missing("bad_response")
                with pytest.raises(ProviderUnavailable) as exc_qmd:
                    p_qmd.search("hello", limit=10, budget=RecallBudget(), tenant="", as_of=None)
                assert exc_qmd.value.code == "bad_response"
            finally:
                p_qmd.close()


@pytest.mark.load_sensitive  # fake ssh subprocess timing: known flaky since v0.8.1 (2026-12-09)
def test_explicit_null_metadata_fields_do_not_bypass_via_fallback(tmp_path: Path) -> None:
    import memfw_adapter_remote

    emb = _WordsEmbedder()
    valid_row = [{"id": "m-ok", "score": 0.9, "privacy": "public", "tenant": ""}]

    with _CustomQmdMcp(
        rows=[{"file": "notes/ok.md", "score": 0.9, "privacy": "public"}],
        init_extra={"authority_head": None},
    ) as qmd_auth:
        p_auth = memfw_adapter_remote.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": qmd_auth.url,
                "collection": "notes",
                "expected_authority_head": "head-expected",
                "embedder": emb,
            }
        )
        try:
            assert p_auth.available() == Availability.missing("authority_stale")
        finally:
            p_auth.close()

    with _CustomQmdMcp(
        rows=[{"file": "notes/ok.md", "score": 0.9, "privacy": "public"}],
        init_extra={"embedder": None},
    ) as qmd_emb:
        p_emb_search_first = memfw_adapter_remote.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": qmd_emb.url,
                "collection": "notes",
                "embedder": emb,
            }
        )
        try:
            with pytest.raises(ProviderUnavailable) as exc_qmd_search:
                p_emb_search_first.search(
                    "hello", limit=10, budget=RecallBudget(), tenant="", as_of=None
                )
            assert exc_qmd_search.value.code == "embedder_mismatch"
            assert p_emb_search_first.available() == Availability.missing("embedder_mismatch")
        finally:
            p_emb_search_first.close()

    ssh_bin = _write_fake_ssh(
        tmp_path,
        {
            "ok": True,
            "embedder": None,
            "model": _identity_dict(),
            "results": valid_row,
        },
        name="ssh_null_embedder.py",
    )
    p_ssh = memfw_adapter_remote.factory(
        {
            "backend": "ssh-stdin-json",
            "ssh_target": "memfw@memfw-remote.example.ts.net",
            "ssh_binary": ssh_bin,
            "collection": "notes",
            "timeout_seconds": 5.0,
            "embedder": emb,
        }
    )
    with pytest.raises(ProviderUnavailable) as exc_ssh:
        p_ssh.search(
            "hello", limit=10, budget=RecallBudget(timeout_seconds=5.0), tenant="", as_of=None
        )
    assert exc_ssh.value.code == "embedder_mismatch"


@pytest.mark.parametrize(
    "bad_uri",
    [
        "memfw:://fleet-memory/a.md",
        "qmd:://fleet-memory/a.md",
        "qmd:memfw:fleet-memory/a.md",
        "memfw:file:fleet-memory/a.md",
        "memfw:https:fleet-memory/a.md",
        "qmd: //fleet-memory:8080/a.md",
        "memfw: //host.ts.net/fleet-memory/a.md",
        "a:b:c:d:https://host.ts.net/fleet-memory/a.md",
        "https://user:fleet-memory@host.ts.net/safe/a.md",
        ("a:" * 20) + "safe/a.md",
    ],
)
def test_nested_scheme_userinfo_password_and_deep_uris_dropped(bad_uri: str) -> None:
    import memfw_adapter_remote

    emb = _WordsEmbedder()
    rows = [
        {"id": "m-bad-uri", "score": 0.99, "uri": bad_uri, "privacy": "public", "tenant": ""},
        {
            "id": "m-ok-colon-doc",
            "score": 0.60,
            "uri": "https://host.ts.net:8443/safe-notes/doc:v1.md",
            "privacy": "public",
            "tenant": "",
        },
        {
            "id": "m-ok-qmd-rel",
            "score": 0.55,
            "uri": "qmd:safe-notes/a.md",
            "privacy": "public",
            "tenant": "",
        },
        {
            "id": "m-ok-rel-colon",
            "score": 0.50,
            "uri": "safe-notes/doc:v1.md",
            "privacy": "public",
            "tenant": "",
        },
    ]
    with _CustomMemfwHttp(rows=rows) as srv:
        p = memfw_adapter_remote.factory(
            {"endpoint": srv.url, "collection": "safe-notes", "embedder": emb}
        )
        found = p.search("hello", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found] == ["m-ok-colon-doc", "m-ok-qmd-rel", "m-ok-rel-colon"]


@pytest.mark.parametrize("field", ["path", "file", "collection", "uri"])
@pytest.mark.parametrize("ctrl_val", ["fleet-\nmemory/a.md", "notes/a.md\x00", "notes/a.md%00"])
def test_control_chars_in_routing_fields_dropped(field: str, ctrl_val: str) -> None:
    import memfw_adapter_remote

    emb = _WordsEmbedder()
    rows = [
        {"id": "m-bad-ctrl", "score": 0.99, field: ctrl_val, "privacy": "public", "tenant": ""},
        {"id": "m-ok", "score": 0.50, "privacy": "public", "tenant": ""},
    ]
    with _CustomMemfwHttp(rows=rows) as srv:
        p = memfw_adapter_remote.factory({"endpoint": srv.url, "embedder": emb})
        found = p.search("hello", limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in found] == ["m-ok"]

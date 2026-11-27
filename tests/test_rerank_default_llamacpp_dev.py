"""A2.10 developer tests: enabled rerank without ``backend`` defaults to llama.cpp.

Loopback fake service and synthetic notes only; no model, no real service.
"""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.notes.index import NoteHit
from memfw.notes.retrieval import DEFAULT_RERANK_MODEL, HttpRerankerProvider

_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex
_REAL_CREATE_CONNECTION = socket.create_connection
_REAL_GETADDRINFO = socket.getaddrinfo

runner = CliRunner()


@pytest.fixture(autouse=True)
def _allow_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket.socket, "connect", _REAL_CONNECT)
    monkeypatch.setattr(socket.socket, "connect_ex", _REAL_CONNECT_EX)
    monkeypatch.setattr(socket, "create_connection", _REAL_CREATE_CONNECTION)
    monkeypatch.setattr(socket, "getaddrinfo", _REAL_GETADDRINFO)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("all_proxy", raising=False)


class _Service(ThreadingHTTPServer):
    calls: list[tuple[str, dict[str, Any]]]


class _Handler(BaseHTTPRequestHandler):
    server: _Service

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length) or b"{}")
        self.server.calls.append((self.path, payload))
        if "documents" in payload:  # Jina/QMD/llama.cpp wire format
            count = len(payload["documents"])
            body: object = {
                "results": [
                    {"index": index, "relevance_score": float(index)} for index in range(count)
                ]
            }
        else:  # TEI wire format
            count = len(payload.get("texts", []))
            body = [{"index": index, "score": float(index)} for index in range(count)]
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@contextmanager
def _service() -> Iterator[_Service]:
    server = _Service(("127.0.0.1", 0), _Handler)
    server.calls = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _url(server: _Service, path: str = "/v1/rerank") -> str:
    host, port = server.server_address[:2]
    return f"http://{host}:{port}{path}"


def _hits() -> list[NoteHit]:
    return [
        NoteHit("synthetic-a.md", "A", "Part", "alpha document", 0.2, 1, "fts"),
        NoteHit("synthetic-b.md", "B", "Part", "beta document", 0.1, 2, "fts"),
    ]


def _assert_jina(call: tuple[str, dict[str, Any]], *, model: str) -> None:
    path, payload = call
    assert path == "/v1/rerank", path
    assert set(payload) == {"model", "query", "documents", "top_n"}, payload
    assert payload["model"] == model
    assert payload["top_n"] == len(payload["documents"])


def _assert_tei(call: tuple[str, dict[str, Any]]) -> None:
    _path, payload = call
    assert set(payload) == {"query", "texts"}, payload


# --- library -----------------------------------------------------------------


def test_provider_without_backend_is_llamacpp_jina_at_v1_rerank() -> None:
    with _service() as server:
        provider = HttpRerankerProvider(_url(server), model="synthetic-reranker", retries=0)
        assert provider.backend == "llama.cpp"
        assert provider.api_format == "jina"
        ranked = provider.rerank("synthetic query", _hits(), top_k=2)
    assert [hit.path for hit in ranked] == ["synthetic-b.md", "synthetic-a.md"]
    assert len(server.calls) == 1
    _assert_jina(server.calls[0], model="synthetic-reranker")


def test_provider_backend_none_is_the_default() -> None:
    provider = HttpRerankerProvider("http://127.0.0.1:1/v1/rerank", model="m", backend=None)
    assert (provider.backend, provider.api_format) == ("llama.cpp", "jina")


def test_provider_explicit_backend_tei_uses_tei_wire() -> None:
    with _service() as server:
        provider = HttpRerankerProvider(
            _url(server, "/rerank"), model="synthetic-reranker", backend="tei", retries=0
        )
        assert (provider.backend, provider.api_format) == ("tei", "tei")
        ranked = provider.rerank("synthetic query", _hits(), top_k=2)
    assert [hit.path for hit in ranked] == ["synthetic-b.md", "synthetic-a.md"]
    assert server.calls[0][0] == "/rerank"
    _assert_tei(server.calls[0])


def test_provider_explicit_backend_llamacpp() -> None:
    provider = HttpRerankerProvider("http://127.0.0.1:1/v1/rerank", model="m", backend="llama.cpp")
    assert (provider.backend, provider.api_format) == ("llama.cpp", "jina")


@pytest.mark.parametrize(
    "value", ["", " ", "\t", "TEI", " tei", "llamacpp", "jina", "qmd", 1, True]
)
def test_provider_rejects_bad_backend(value: object) -> None:
    with pytest.raises(ValueError):
        HttpRerankerProvider(
            "http://127.0.0.1:1/v1/rerank",
            model="m",
            backend=value,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    ("backend", "api_format", "expected"),
    [
        ("tei", "tei", "tei"),
        ("llama.cpp", "jina", "jina"),
        (None, "tei", "tei"),
        (None, "jina", "jina"),
    ],
)
def test_provider_consistent_backend_and_format(
    backend: str | None, api_format: str, expected: str
) -> None:
    provider = HttpRerankerProvider(
        "http://127.0.0.1:1/v1/rerank",
        model="m",
        backend=backend,
        api_format=api_format,  # type: ignore[arg-type]
    )
    assert provider.api_format == expected


@pytest.mark.parametrize(("backend", "api_format"), [("tei", "jina"), ("llama.cpp", "tei")])
def test_provider_conflicting_backend_and_format_rejected(backend: str, api_format: str) -> None:
    with pytest.raises(ValueError):
        HttpRerankerProvider(
            "http://127.0.0.1:1/v1/rerank",
            model="m",
            backend=backend,
            api_format=api_format,  # type: ignore[arg-type]
        )


def test_mapping_adapter_default_and_tei() -> None:
    from memfw.retrieval.rerank import HttpReranker, rerank_for_tier

    rows = [{"id": "a", "text": "alpha document"}, {"id": "b", "text": "beta document"}]
    with _service() as server:
        default = HttpReranker(_url(server), model="synthetic-reranker", retries=0)
        assert default.provider.api_format == "jina"
        ordered = rerank_for_tier("balanced", "synthetic query", rows, default)
        tei = HttpReranker(_url(server, "/rerank"), model="m", backend="tei", retries=0)
        assert tei.provider.api_format == "tei"
        rerank_for_tier("balanced", "synthetic query", rows, tei)
    assert [row["id"] for row in ordered] == ["b", "a"]
    _assert_jina(server.calls[0], model="synthetic-reranker")
    _assert_tei(server.calls[1])


# --- CLI ---------------------------------------------------------------------


def _index(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "a.md").write_text("# Alpha\n\nsynthetic corpus alpha.\n", encoding="utf-8")
    (vault / "b.md").write_text("# Beta\n\nsynthetic corpus beta.\n", encoding="utf-8")
    db = tmp_path / "notes.sqlite"
    result = runner.invoke(app, ["notes", "index", "--root", str(vault), "--db", str(db)])
    assert result.exit_code == 0, result.stdout
    return db


def _search(db: Path, *extra: str) -> dict[str, Any]:
    args = ["notes", "search", "corpus", "--db", str(db), "--mode", "fts", *extra]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    payload.pop("trace_id", None)
    return payload


def test_cli_enabled_without_backend_sends_llamacpp_request(tmp_path: Path) -> None:
    db = _index(tmp_path)
    with _service() as server:
        payload = _search(db, "--rerank-endpoint", _url(server), "--rerank-candidates", "2")
    assert payload["errors"] == [], payload
    assert len(server.calls) == 1
    _assert_jina(server.calls[0], model=DEFAULT_RERANK_MODEL)


def test_cli_explicit_backend_tei_sends_tei_request(tmp_path: Path) -> None:
    db = _index(tmp_path)
    with _service() as server:
        payload = _search(
            db,
            "--rerank-endpoint",
            _url(server, "/rerank"),
            "--rerank-backend",
            "tei",
            "--rerank-candidates",
            "2",
        )
    assert payload["errors"] == [], payload
    assert len(server.calls) == 1
    _assert_tei(server.calls[0])


def test_cli_legacy_format_flag_still_selects_tei(tmp_path: Path) -> None:
    db = _index(tmp_path)
    with _service() as server:
        _search(
            db,
            "--rerank-endpoint",
            _url(server, "/rerank"),
            "--rerank-format",
            "tei",
            "--rerank-candidates",
            "2",
        )
    _assert_tei(server.calls[0])


def test_cli_conflicting_backend_and_format_rejected(tmp_path: Path) -> None:
    db = _index(tmp_path)
    result = runner.invoke(
        app,
        [
            "notes",
            "search",
            "corpus",
            "--db",
            str(db),
            "--rerank-endpoint",
            "http://127.0.0.1:1/v1/rerank",
            "--rerank-backend",
            "tei",
            "--rerank-format",
            "jina",
        ],
    )
    assert result.exit_code == 2, result.output
    assert "No such option" not in result.output, result.output


@pytest.mark.parametrize("value", ["", " ", "TEI", "jina", "bogus"])
def test_cli_rejects_bad_backend_value(tmp_path: Path, value: str) -> None:
    db = _index(tmp_path)
    result = runner.invoke(
        app,
        [
            "notes",
            "search",
            "corpus",
            "--db",
            str(db),
            "--rerank-endpoint",
            "http://127.0.0.1:1/v1/rerank",
            "--rerank-backend",
            value,
        ],
    )
    assert result.exit_code == 2, result.output
    assert "No such option" not in result.output, result.output


def test_cli_disabled_makes_no_request_and_output_unchanged(tmp_path: Path) -> None:
    db = _index(tmp_path)
    with _service() as server:
        plain = _search(db)
        with_backend = _search(db, "--rerank-backend", "llama.cpp", "--rerank-candidates", "2")
    assert server.calls == []
    assert plain == with_backend
    assert plain["errors"] == []
    assert [hit["path"] for hit in plain["results"]]


# --- MCP ---------------------------------------------------------------------


def _mcp_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *extra: str
) -> HttpRerankerProvider | None:
    from memfw.notes import mcp as notes_mcp

    captured: list[object] = []
    monkeypatch.setattr(notes_mcp, "serve", captured.append)
    notes_mcp.main(["--root", str(tmp_path), "--db", str(tmp_path / "s.sqlite"), *extra])
    assert len(captured) == 1
    return captured[0].reranker  # type: ignore[attr-defined,no-any-return]


def test_mcp_enabled_without_backend_is_llamacpp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    provider = _mcp_provider(
        monkeypatch, tmp_path, "--rerank-endpoint", "http://127.0.0.1:8099/v1/rerank"
    )
    assert provider is not None
    assert (provider.backend, provider.api_format) == ("llama.cpp", "jina")


def test_mcp_explicit_backend_tei(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    provider = _mcp_provider(
        monkeypatch,
        tmp_path,
        "--rerank-endpoint",
        "http://127.0.0.1:8099/rerank",
        "--rerank-backend",
        "tei",
    )
    assert provider is not None
    assert (provider.backend, provider.api_format) == ("tei", "tei")


def test_mcp_disabled_has_no_reranker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert _mcp_provider(monkeypatch, tmp_path, "--rerank-backend", "tei") is None


@pytest.mark.parametrize(
    "extra",
    [
        ("--rerank-backend", "bogus"),
        ("--rerank-backend", ""),
        ("--rerank-backend", "tei", "--rerank-format", "jina"),
    ],
)
def test_mcp_rejects_bad_backend(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: tuple[str, ...],
) -> None:
    from memfw.notes import mcp as notes_mcp

    monkeypatch.setattr(notes_mcp, "serve", lambda gateway: None)
    with pytest.raises(SystemExit):
        notes_mcp.main(
            [
                "--root",
                str(tmp_path),
                "--db",
                str(tmp_path / "s.sqlite"),
                "--rerank-endpoint",
                "http://127.0.0.1:8099/v1/rerank",
                *extra,
            ]
        )
    assert "unrecognized arguments" not in capsys.readouterr().err

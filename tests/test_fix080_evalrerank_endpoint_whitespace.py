"""EVT-4/5: an eval rerank ``endpoint`` is whitespace-sensitive and used verbatim.

Contracts: ``contracts/eval-tool-v1.md`` section 2 (``rerank_backend`` row) and
``contracts/rerank-http-v1.md`` section 1 item 6. ``urlsplit`` drops leading
spaces and every ``\\t``/``\\r``/``\\n``, and urllib's ``Request`` strips the URL,
so a padded endpoint used to validate as one string and be requested as another.
The only server is a ``ThreadingHTTPServer`` on 127.0.0.1 (``stub`` fixture).
All data is synthetic.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import re
import socket
import threading
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from eval.banks.split import split_of
from eval.tool import rerank as rerank_mod
from eval.tool.__main__ import main as tool_main
from eval.tool.arms import validate_arm
from eval.tool.rerank import HttpRerank, rerank_hits, validate_rerank_config

_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")

# Captured at import time, before conftest's autouse guard patches them.
_CONNECT = socket.socket.connect
_CONNECT_EX = socket.socket.connect_ex
_CREATE = socket.create_connection
_GETADDRINFO = socket.getaddrinfo
_LOOPBACK = {"127.0.0.1", "localhost"}

_GOOD_ENDPOINT = "http://127.0.0.1:8099/v1/rerank"
_BASE_ARM = {
    "memory": True,
    "bm25s": False,
    "qdrant": False,
    "multihop": False,
    "fusion": "fill",
    "weights": {},
}


# --------------------------------------------------------------------------- loopback stub


def _valid_answer(body: Any) -> bytes:
    """A contract-valid answer for whichever wire format arrived."""

    if isinstance(body, dict) and "documents" in body:
        n = len(body["documents"])
        rows = [{"index": i, "relevance_score": float(n - i)} for i in range(n)]
        return json.dumps({"model": "synthetic", "results": rows}).encode()
    n = len(body["texts"]) if isinstance(body, dict) and "texts" in body else 0
    return json.dumps([{"index": i, "score": float(n - i)} for i in range(n)]).encode()


class Stub:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.reply: Callable[[Any], tuple[int, bytes]] = lambda body: (200, _valid_answer(body))
        self.port = 0
        self._lock = threading.Lock()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"


def _handler(state: Stub) -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                body: Any = json.loads(raw)
            except ValueError:
                body = None
            with state._lock:
                state.requests.append(
                    {"path": self.path, "host": self.headers.get("Host"), "body": body}
                )
            status, payload = state.reply(body)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: Any) -> None:
            del args

    return Handler


@pytest.fixture
def loopback_only(disable_network: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Narrow the suite's no-network guard to 127.0.0.1 / localhost."""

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


@pytest.fixture
def stub(loopback_only: None, monkeypatch: pytest.MonkeyPatch) -> Any:
    for name in _PROXY_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    state = Stub()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler(state))
    server.daemon_threads = True
    state.port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


# --------------------------------------------------------------------------- synthetic bank + CLI


def _dev_ids(count: int) -> list[str]:
    found = [f"ordinary-{n:04d}" for n in range(10000) if split_of(f"ordinary-{n:04d}") == "dev"]
    return found[:count]


def _write_bank(root: Path) -> Path:
    vault = root / "vault"
    vault.mkdir(parents=True)
    for i in range(3):
        (vault / f"fx-d{i}.md").write_text(
            f"---\nid: mem:fx-d{i}\nstatus: current\n---\n# Card {i}\n"
            f"Synthetic amber fern card number {i}.\n",
            encoding="utf-8",
        )
    rows = [
        {
            "id": qid,
            "category": "ordinary",
            "intent": "lookup",
            "query": "which amber fern card",
            "gt_memory": [f"mem:fx-d{j}"],
            "gt_notes": [],
            "gt_conversations": [],
            "gt_old": [],
            "tags": ["ordinary"],
        }
        for j, qid in enumerate(_dev_ids(2))
    ]
    raw = "\n".join(json.dumps(row, sort_keys=True) for row in rows).encode() + b"\n"
    (root / "questions.jsonl").write_bytes(raw)
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "bank_version": "synthetic-v1",
                "questions_sha256": hashlib.sha256(raw).hexdigest(),
                "schema": "eval-bank-v1",
                "seed": 1,
            }
        ),
        encoding="utf-8",
    )
    (root / "aliases.json").write_text(json.dumps({"items": []}), encoding="utf-8")
    return root


def _cli(tmp_path: Path, bank: Path, arms: list[dict[str, Any]], tag: str) -> tuple[int, Path]:
    arms_path = tmp_path / f"arms-{tag}.json"
    arms_path.write_text(json.dumps(arms), encoding="utf-8")
    out = tmp_path / f"out-{tag}"
    code = tool_main(
        [
            "run",
            "--bank",
            str(bank),
            "--arms",
            str(arms_path),
            "--backend",
            "lexical",
            "--out",
            str(out),
        ]
    )
    return code, out


# --------------------------------------------------------------------------- arm shapes


def _cfg(endpoint: str = _GOOD_ENDPOINT, **extra: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "endpoint": endpoint,
        "backend": "llama.cpp",
        "model": "synthetic-reranker",
        "timeout_seconds": 2,
        "candidates": 4,
    }
    cfg.update(extra)
    return cfg


def _normalised(endpoint: str) -> dict[str, Any]:
    return {**_cfg(endpoint), "timeout_seconds": 2.0, "batch_size": 20, "retries": 0}


def _arm(cfg: Any) -> dict[str, Any]:
    return {"name": "rr", **_BASE_ARM, "rerank": True, "rerank_backend": cfg}


_CODE = "rerank_config_invalid:endpoint"
_PAD = [" ", "\t", "\n", "\r", "\u00a0", "\u3000", "\r\n", "  "]
_PADDED = (
    [pytest.param(pad + _GOOD_ENDPOINT, id=f"lead-{ord(pad[0]):x}-{len(pad)}") for pad in _PAD]
    + [pytest.param(_GOOD_ENDPOINT + pad, id=f"trail-{ord(pad[0]):x}-{len(pad)}") for pad in _PAD]
    + [pytest.param(f" {_GOOD_ENDPOINT}\t", id="both")]
)
_INTERIOR = [
    pytest.param("http://127.0.0.1:80\n99/v1/rerank", id="port-lf"),
    pytest.param("http://127.0.0.1:8099/v1/re\trank", id="path-tab"),
    pytest.param("http://127.0.0.1:8099/v1/re\rrank", id="path-cr"),
    pytest.param("http://127.0.0.1:8099/v1/re rank", id="path-space"),
    pytest.param("http://127.0.0.1:8099/v1/rerank?tag=a b", id="query-space"),
    pytest.param("http://127.0.0.1:8099/v1/re\x00rank", id="path-nul"),
    pytest.param("http://127.0.0.1:8099/v1/re\x1frank", id="path-us"),
    pytest.param("http://127.0.0.1:8099/v1/re\x7frank", id="path-del"),
    pytest.param("http://127.0.\t0.1:8099/v1/rerank", id="host-tab"),
    pytest.param("ht\ntp://127.0.0.1:8099/v1/rerank", id="scheme-lf"),
]


# --------------------------------------------------------------------------- validation


@pytest.mark.parametrize("endpoint", _PADDED)
def test_padded_endpoint_is_rejected_by_validate_rerank_config(endpoint: str) -> None:
    with pytest.raises(ValueError, match=f"^{re.escape(_CODE)}$"):
        validate_rerank_config(_cfg(endpoint))


@pytest.mark.parametrize("endpoint", _PADDED)
def test_padded_endpoint_is_rejected_by_validate_arm(endpoint: str) -> None:
    with pytest.raises(ValueError, match=f"^{re.escape(_CODE)}$"):
        validate_arm(_arm(_cfg(endpoint)))


@pytest.mark.parametrize("endpoint", _INTERIOR)
def test_interior_whitespace_or_control_is_rejected(endpoint: str) -> None:
    with pytest.raises(ValueError, match=f"^{re.escape(_CODE)}$"):
        validate_rerank_config(_cfg(endpoint))
    with pytest.raises(ValueError, match=f"^{re.escape(_CODE)}$"):
        validate_arm(_arm(_cfg(endpoint)))


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://127.0.0.1:8099/v1/rerank",
        "http://localhost:8099/rerank",
        "http://[::1]:8099/v1/rerank",
        "http://127.0.0.1:8099/deep/rank?tag=7",
    ],
)
def test_clean_endpoints_are_kept_verbatim(endpoint: str) -> None:
    assert validate_rerank_config(_cfg(endpoint))["endpoint"] == endpoint


# --------------------------------------------------------------------------- where requests go


@pytest.mark.parametrize(
    "suffix_or_prefix",
    [("", " "), ("", "\n"), ("", "\t"), (" ", ""), ("\t", ""), ("\n", "")],
    ids=["trail-sp", "trail-lf", "trail-tab", "lead-sp", "lead-tab", "lead-lf"],
)
def test_cli_with_a_padded_endpoint_exits_2_and_sends_nothing(
    tmp_path: Path,
    stub: Stub,
    capsys: pytest.CaptureFixture[str],
    suffix_or_prefix: tuple[str, str],
) -> None:
    lead, trail = suffix_or_prefix
    bank = _write_bank(tmp_path / "bank")
    endpoint = lead + stub.url("/v1/rerank") + trail
    code, out = _cli(tmp_path, bank, [_arm(_cfg(endpoint))], "padded")
    captured = capsys.readouterr()
    assert code == 2
    assert _CODE in captured.err
    assert stub.requests == []
    assert not (out / "manifest.json").exists()


def test_cli_with_interior_lf_in_the_port_sends_nothing(
    tmp_path: Path, stub: Stub, capsys: pytest.CaptureFixture[str]
) -> None:
    bank = _write_bank(tmp_path / "bank")
    port = str(stub.port)
    endpoint = f"http://127.0.0.1:{port[:1]}\n{port[1:]}/v1/rerank"
    code, _out = _cli(tmp_path, bank, [_arm(_cfg(endpoint))], "interior")
    assert code == 2
    assert _CODE in capsys.readouterr().err
    assert stub.requests == []


def test_clean_endpoint_with_path_and_query_is_requested_exactly(stub: Stub) -> None:
    endpoint = stub.url("/deep/rank?tag=7")
    config = validate_rerank_config(_cfg(endpoint))
    assert config["endpoint"] == endpoint
    seen: list[str] = []

    def opener(request: urllib.request.Request, timeout: float) -> bytes:
        seen.append(request.full_url)
        return rerank_mod._open_once(request, timeout)

    client = HttpRerank(config, opener=opener)
    wide = [{"id": f"mem:fx-d{i}", "status": "current"} for i in range(2)]
    texts = {hit["id"]: f"synthetic doc {i}" for i, hit in enumerate(wide)}
    _hits, outcome, _timed_out = rerank_hits(client, "synthetic query", wide, texts, 2)
    assert outcome == "applied"
    assert seen == [endpoint]
    assert [r["path"] for r in stub.requests] == ["/deep/rank?tag=7"]
    assert stub.requests[0]["host"] == f"127.0.0.1:{stub.port}"


def test_cli_clean_endpoint_with_path_and_query_reaches_that_path(
    tmp_path: Path, stub: Stub
) -> None:
    bank = _write_bank(tmp_path / "bank")
    code, _out = _cli(tmp_path, bank, [_arm(_cfg(stub.url("/deep/rank?tag=7")))], "clean")
    assert code == 0
    assert stub.requests
    assert {r["path"] for r in stub.requests} == {"/deep/rank?tag=7"}
    assert {r["host"] for r in stub.requests} == {f"127.0.0.1:{stub.port}"}


@pytest.mark.parametrize(
    "pad",
    [("", " "), (" ", ""), ("", "\n"), ("\t", ""), ("", "\u3000")],
    ids=["trail-sp", "lead-sp", "trail-lf", "lead-tab", "trail-ideo"],
)
def test_http_rerank_refuses_a_padded_endpoint_at_construction(
    stub: Stub, pad: tuple[str, str]
) -> None:
    config = _normalised(pad[0] + stub.url("/v1/rerank") + pad[1])
    try:
        client = HttpRerank(config)
    except ValueError as exc:
        assert str(exc) == _CODE
    else:
        # Show where the request would have gone before failing.
        wide = [{"id": "mem:fx-d0", "status": "current"}]
        rerank_hits(client, "synthetic query", wide, {"mem:fx-d0": "synthetic doc"}, 1)
        pytest.fail(f"constructed; stub saw {[r['path'] for r in stub.requests]}")
    assert stub.requests == []

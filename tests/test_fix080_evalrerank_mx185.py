"""MX18-5 items 1-5 for the eval-tool rerank arm.

Contracts: ``contracts/rerank-http-v1.md`` section 1 items 3-4, section 3.1
items 1, 3 and 5, section 5.1, and ``contracts/eval-tool-v1.md`` section 2
(``rerank`` / ``rerank_backend`` rows). The only server is a
``ThreadingHTTPServer`` on 127.0.0.1 (``stub`` fixture). All data is synthetic.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import re
import socket
import threading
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


def _arm(cfg: Any, *, rerank: Any = True) -> dict[str, Any]:
    return {"name": "rr", **_BASE_ARM, "rerank": rerank, "rerank_backend": cfg}


def _reject(arm: dict[str, Any], code: str) -> None:
    with pytest.raises(ValueError, match=f"^{re.escape(code)}$"):
        validate_arm(arm)


def _path(backend: str) -> str:
    return "/v1/rerank" if backend == "llama.cpp" else "/rerank"


_WIDE = [{"id": f"mem:fx-d{i}", "status": "current"} for i in range(3)]
_TEXTS = {hit["id"]: f"synthetic doc {i}" for i, hit in enumerate(_WIDE)}
_REVERSED = [_WIDE[2], _WIDE[1], _WIDE[0]]


def _ascending(body: Any) -> bytes:
    """Valid answer that ranks the last input first, so "applied" is visible."""

    if isinstance(body, dict) and "documents" in body:
        rows = [{"index": i, "relevance_score": float(i)} for i in range(len(body["documents"]))]
        return json.dumps({"results": rows}).encode()
    return json.dumps([{"index": i, "score": float(i)} for i in range(len(body["texts"]))]).encode()


def _client(stub: Stub, backend: str, **extra: Any) -> HttpRerank:
    cfg = _cfg(stub.url(_path(backend)), backend=backend, **extra)
    return HttpRerank(validate_rerank_config(cfg))


BACKENDS = ["llama.cpp", "tei"]


# ---------------------------------------------- item 5: only 200 is success


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("status", [201, 202, 203, 206])
def test_non_200_2xx_with_a_valid_body_is_reranker_error(
    stub: Stub, backend: str, status: int
) -> None:
    stub.reply = lambda body: (status, _ascending(body))
    hits, outcome, timed_out = rerank_hits(_client(stub, backend, retries=0), "q", _WIDE, _TEXTS, 3)
    assert outcome == "reranker_error"
    assert hits == _WIDE
    assert timed_out is False


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("status", [201, 202, 203, 206])
def test_non_200_2xx_is_retried_like_other_http_errors(
    stub: Stub, backend: str, status: int
) -> None:
    stub.reply = lambda body: (status, _ascending(body))
    _hits, outcome, _t = rerank_hits(_client(stub, backend, retries=2), "q", _WIDE, _TEXTS, 3)
    assert outcome == "reranker_error"
    assert len(stub.requests) == 3


@pytest.mark.parametrize("backend", BACKENDS)
def test_500_reference_retry_count(stub: Stub, backend: str) -> None:
    # Reference for the test above: a plain HTTP error makes retries + 1 attempts.
    stub.reply = lambda body: (500, _ascending(body))
    _hits, outcome, _t = rerank_hits(_client(stub, backend, retries=2), "q", _WIDE, _TEXTS, 3)
    assert outcome == "reranker_error"
    assert len(stub.requests) == 3


@pytest.mark.parametrize("backend", BACKENDS)
def test_204_no_body_is_reranker_error(stub: Stub, backend: str) -> None:
    stub.reply = lambda body: (204, b"")
    hits, outcome, _t = rerank_hits(_client(stub, backend, retries=1), "q", _WIDE, _TEXTS, 3)
    assert outcome == "reranker_error"
    assert hits == _WIDE
    assert len(stub.requests) == 2


@pytest.mark.parametrize("backend", BACKENDS)
def test_200_with_a_valid_body_is_applied(stub: Stub, backend: str) -> None:
    stub.reply = lambda body: (200, _ascending(body))
    hits, outcome, _t = rerank_hits(_client(stub, backend, retries=2), "q", _WIDE, _TEXTS, 3)
    assert outcome == "applied"
    assert hits == _REVERSED
    assert len(stub.requests) == 1


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_201_then_200_retry_is_applied(stub: Stub, backend: str) -> None:
    def reply(body: Any) -> tuple[int, bytes]:
        return (201 if len(stub.requests) == 1 else 200), _ascending(body)

    stub.reply = reply
    hits, outcome, _t = rerank_hits(_client(stub, backend, retries=1), "q", _WIDE, _TEXTS, 3)
    assert outcome == "applied"
    assert hits == _REVERSED
    assert len(stub.requests) == 2


# ---------------------------------------------- item 3: bare non-finite tokens


_NONFINITE = ["NaN", "Infinity", "-Infinity", "1e999", "-1e999"]


def _raw_body(backend: str, token: str) -> bytes:
    if backend == "llama.cpp":
        return (
            '{"results": [{"index": 0, "relevance_score": ' + token + "},"
            ' {"index": 1, "relevance_score": 0.5}, {"index": 2, "relevance_score": 0.1}]}'
        ).encode()
    return (
        '[{"index": 0, "score": ' + token + '}, {"index": 1, "score": 0.5},'
        ' {"index": 2, "score": 0.1}]'
    ).encode()


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("token", _NONFINITE)
def test_bare_non_finite_scores_are_reranker_invalid(stub: Stub, backend: str, token: str) -> None:
    stub.reply = lambda body: (200, _raw_body(backend, token))
    hits, outcome, timed_out = rerank_hits(_client(stub, backend, retries=2), "q", _WIDE, _TEXTS, 3)
    assert outcome == "reranker_invalid"
    assert hits == _WIDE
    assert timed_out is False
    assert len(stub.requests) == 1  # an invalid answer is not retried


# ---------------------------------------------- item 4: booleans are not integers


@pytest.mark.parametrize("key", ["batch_size", "retries", "candidates", "timeout_seconds"])
@pytest.mark.parametrize("value", [True, False])
def test_boolean_config_values_are_invalid(key: str, value: bool) -> None:
    _reject(_arm(_cfg(**{key: value})), f"rerank_config_invalid:{key}")
    with pytest.raises(ValueError, match=f"^rerank_config_invalid:{key}$"):
        validate_rerank_config(_cfg(**{key: value}))


def _bool_index_body(backend: str, flag: bool) -> bytes:
    other = 0 if flag else 1  # True stands for 1, False for 0: int-wise 0..2 all present
    first = {"index": flag}
    second = {"index": other}
    third = {"index": 2}
    key = "relevance_score" if backend == "llama.cpp" else "score"
    rows = [{**first, key: 0.9}, {**second, key: 0.5}, {**third, key: 0.1}]
    return json.dumps({"results": rows} if backend == "llama.cpp" else rows).encode()


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("flag", [True, False])
def test_boolean_response_index_is_reranker_invalid(stub: Stub, backend: str, flag: bool) -> None:
    stub.reply = lambda body: (200, _bool_index_body(backend, flag))
    hits, outcome, _t = rerank_hits(_client(stub, backend), "q", _WIDE, _TEXTS, 3)
    assert outcome == "reranker_invalid"
    assert hits == _WIDE


@pytest.mark.parametrize("value", [True, False])
def test_boolean_weight_is_invalid_weight(value: bool) -> None:
    arm = {"name": "w", **_BASE_ARM, "weights": {"memory": value}, "rerank": False}
    _reject(arm, "invalid_weight")


# ---------------------------------------------- item 2: enabled means candidates > 0


def test_zero_candidates_is_invalid() -> None:
    _reject(_arm(_cfg(candidates=0)), "rerank_config_invalid:candidates")


@pytest.mark.parametrize("omit", [False, True], ids=["rerank-false", "rerank-omitted"])
def test_cli_rerank_off_sends_no_http_request(tmp_path: Path, stub: Stub, omit: bool) -> None:
    bank = _write_bank(tmp_path / "bank")
    arm = {"name": "base", **_BASE_ARM}
    if not omit:
        arm["rerank"] = False
    code, out = _cli(tmp_path, bank, [arm], "off")
    assert code == 0
    assert stub.requests == []
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert all("rerank_backend" not in row for row in manifest["arms"])


def test_cli_rerank_on_does_call_the_stub(tmp_path: Path, stub: Stub) -> None:
    # Positive control for the zero-request test above: same bank, rerank on.
    bank = _write_bank(tmp_path / "bank")
    code, _out = _cli(tmp_path, bank, [_arm(_cfg(stub.url("/v1/rerank")))], "on")
    assert code == 0
    assert stub.requests


# ---------------------------------------------- item 1: null is not "omitted"


def test_rerank_null_is_invalid_arm() -> None:
    arm = {"name": "rr", **_BASE_ARM, "rerank": None}
    _reject(arm, "invalid_arm")
    _reject(_arm(_cfg(), rerank=None), "invalid_arm")


def test_rerank_backend_null_with_rerank_true_is_invalid() -> None:
    _reject(_arm(None), "rerank_config_invalid")


@pytest.mark.parametrize(
    "key",
    ["endpoint", "backend", "model", "timeout_seconds", "candidates", "batch_size", "retries"],
)
def test_json_null_values_are_invalid_per_key(key: str) -> None:
    parsed = json.loads(json.dumps(_arm(_cfg(**{key: None}))))
    assert parsed["rerank_backend"][key] is None
    _reject(parsed, f"rerank_config_invalid:{key}")


def test_opener_none_uses_the_default_opener(stub: Stub) -> None:
    config = validate_rerank_config(_cfg(stub.url("/v1/rerank")))
    client = HttpRerank(config, opener=None)
    assert client._open is rerank_mod._open
    stub.reply = lambda body: (200, _ascending(body))
    hits, outcome, _t = rerank_hits(client, "q", _WIDE, _TEXTS, 3)
    assert outcome == "applied"
    assert hits == _REVERSED
    assert len(stub.requests) == 1

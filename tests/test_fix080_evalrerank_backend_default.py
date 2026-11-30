"""EVT-1: an eval arm's ``rerank_backend`` may omit ``backend``; it then means llama.cpp.

Contracts: ``contracts/eval-tool-v1.md`` section 2 (``rerank_backend`` row) and
``contracts/rerank-http-v1.md`` section 1 items 3-4. The only server is a
``ThreadingHTTPServer`` on 127.0.0.1 started by the ``stub`` fixture. All banks,
queries and documents are synthetic; no model is loaded or downloaded.
"""

from __future__ import annotations

import copy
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


def _without_backend(endpoint: str = _GOOD_ENDPOINT, **extra: Any) -> dict[str, Any]:
    cfg = _cfg(endpoint, **extra)
    del cfg["backend"]
    return cfg


def _arm(cfg: Any) -> dict[str, Any]:
    return {"name": "rr", **_BASE_ARM, "rerank": True, "rerank_backend": cfg}


def _reject(arm: dict[str, Any], code: str) -> None:
    with pytest.raises(ValueError, match=f"^{re.escape(code)}$"):
        validate_arm(arm)


# --------------------------------------------------------------------------- tests


def test_omitted_backend_validates_and_defaults_to_llamacpp() -> None:
    normalised = validate_arm(_arm(_without_backend()))
    assert normalised["rerank_backend"]["backend"] == "llama.cpp"


def test_omitted_backend_validate_rerank_config_defaults_to_llamacpp() -> None:
    assert validate_rerank_config(_without_backend())["backend"] == "llama.cpp"


def test_omitted_and_explicit_llamacpp_normalise_identically() -> None:
    omitted = validate_arm(_arm(_without_backend(batch_size=8, retries=0)))
    explicit = validate_arm(_arm(_cfg(batch_size=8, retries=0)))
    assert omitted == explicit


def test_validation_does_not_mutate_the_input_block() -> None:
    cfg = _without_backend()
    before = copy.deepcopy(cfg)
    validate_rerank_config(cfg)
    assert cfg == before


def test_cli_manifest_is_identical_for_omitted_and_explicit_backend(
    tmp_path: Path, stub: Stub
) -> None:
    bank = _write_bank(tmp_path / "bank")
    endpoint = stub.url("/v1/rerank")
    code_omit, out_omit = _cli(tmp_path, bank, [_arm(_without_backend(endpoint))], "omit")
    code_expl, out_expl = _cli(tmp_path, bank, [_arm(_cfg(endpoint))], "explicit")
    assert (code_omit, code_expl) == (0, 0)
    omitted = json.loads((out_omit / "manifest.json").read_text(encoding="utf-8"))
    explicit = json.loads((out_expl / "manifest.json").read_text(encoding="utf-8"))
    # The lexical backend's manifest carries no timestamps, output paths or git
    # provenance, and both runs share one bank and one stub port, so nothing is
    # volatile: the whole manifest is compared, arms section first for a clear diff.
    assert omitted["arms"] == explicit["arms"]
    assert omitted == explicit
    assert omitted["arms"][0]["rerank_backend"]["backend"] == "llama.cpp"
    assert stub.requests, "the rerank arm must actually call the stub"


def test_omitted_backend_sends_the_jina_wire_format_to_the_configured_path(
    stub: Stub,
) -> None:
    client = HttpRerank(validate_rerank_config(_without_backend(stub.url("/custom/v1/rerank"))))
    wide = [{"id": f"mem:fx-d{i}", "status": "current"} for i in range(3)]
    texts = {hit["id"]: f"synthetic doc {i}" for i, hit in enumerate(wide)}
    _hits, outcome, _timed_out = rerank_hits(client, "synthetic query", wide, texts, 3)
    assert outcome == "applied"
    assert len(stub.requests) == 1
    request = stub.requests[0]
    assert request["path"] == "/custom/v1/rerank"
    assert set(request["body"]) == {"model", "query", "documents", "top_n"}
    assert request["body"]["model"] == "synthetic-reranker"
    assert request["body"]["top_n"] == 3


def test_cli_omitted_backend_sends_the_jina_wire_format(tmp_path: Path, stub: Stub) -> None:
    bank = _write_bank(tmp_path / "bank")
    code, _out = _cli(tmp_path, bank, [_arm(_without_backend(stub.url("/v1/rerank")))], "wire")
    assert code == 0
    assert stub.requests
    for request in stub.requests:
        assert request["path"] == "/v1/rerank"
        assert set(request["body"]) == {"model", "query", "documents", "top_n"}


def test_first_missing_key_order_skips_backend() -> None:
    cfg = _cfg()
    for key in ("candidates", "model", "backend"):
        del cfg[key]
    _reject(_arm(cfg), "rerank_config_missing:model")


@pytest.mark.parametrize(
    ("deleted", "code"),
    [
        (("endpoint", "model", "timeout_seconds", "candidates"), "endpoint"),
        (("model", "timeout_seconds", "candidates"), "model"),
        (("timeout_seconds", "candidates"), "timeout_seconds"),
        (("candidates",), "candidates"),
    ],
)
def test_missing_key_order_is_endpoint_model_timeout_candidates(
    deleted: tuple[str, ...], code: str
) -> None:
    cfg = _without_backend()
    for key in deleted:
        del cfg[key]
    _reject(_arm(cfg), f"rerank_config_missing:{code}")


def test_explicit_tei_still_selects_tei(stub: Stub) -> None:
    normalised = validate_arm(_arm(_cfg(stub.url("/rerank"), backend="tei")))
    assert normalised["rerank_backend"]["backend"] == "tei"
    client = HttpRerank(normalised["rerank_backend"])
    wide = [{"id": f"mem:fx-d{i}", "status": "current"} for i in range(2)]
    texts = {hit["id"]: f"synthetic doc {i}" for i, hit in enumerate(wide)}
    _hits, outcome, _timed_out = rerank_hits(client, "synthetic query", wide, texts, 2)
    assert outcome == "applied"
    assert [set(r["body"]) for r in stub.requests] == [{"query", "texts"}]
    assert stub.requests[0]["path"] == "/rerank"


@pytest.mark.parametrize("value", ["", " llama.cpp", "llama.cpp ", "LLAMA.CPP", "jina", "TEI"])
def test_invalid_backend_strings_are_still_rejected(value: str) -> None:
    _reject(_arm(_cfg(backend=value)), "rerank_config_invalid:backend")


@pytest.mark.parametrize("value", [1, True, None, 0.0, ["llama.cpp"], {"name": "tei"}])
def test_non_string_backend_is_still_rejected(value: Any) -> None:
    # JSON null is an explicit value, not "omitted": it stays rejected.
    _reject(_arm(_cfg(backend=value)), "rerank_config_invalid:backend")


def test_json_null_backend_from_a_parsed_arms_file_is_rejected() -> None:
    parsed = json.loads(json.dumps(_arm(_cfg(backend=None))))
    assert "backend" in parsed["rerank_backend"]
    _reject(parsed, "rerank_config_invalid:backend")

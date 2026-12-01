"""Canon TDD tests for eval-tool-v1 §2 (Leo 2026-11-27 A1r2 rulings).

Observable behaviors:
1. Any illegal ``rerank_backend.endpoint`` (leading/trailing whitespace, non-http/https
   scheme, unallowed non-loopback host, or non-string type) exits 2 with stderr
   ``rerank_config_invalid:endpoint``, empty stdout, no output files, and zero HTTP requests.
2. Arms configuration files must be strict RFC 8259 JSON: any non-standard constant
   (``NaN``, ``Infinity``, ``-Infinity``) anywhere in the file, or malformed JSON syntax,
   rejects the entire file before field-level validation with exit 2 and stderr
   ``config_invalid_json``, empty stdout, no output files, and zero HTTP requests.
3. Valid configurations—including loopback http/https endpoints and JSON string values
   that happen to spell ``"NaN"``/``"Infinity"``/``"-Infinity"``—are unaffected.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from eval.banks.split import split_of
from eval.tool.__main__ import main as tool_main
from eval.tool.rerank import validate_rerank_config

_PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)

# Captured at import time before conftest's autouse no-network guard patches them.
_CONNECT = socket.socket.connect
_CONNECT_EX = socket.socket.connect_ex
_CREATE = socket.create_connection
_GETADDRINFO = socket.getaddrinfo
_LOOPBACK = {"127.0.0.1", "localhost"}

_GOOD_ENDPOINT = "http://127.0.0.1:8099/v1/rerank"
_BASE_ARM: dict[str, Any] = {
    "name": "base",
    "memory": True,
    "bm25s": False,
    "qdrant": False,
    "multihop": False,
    "fusion": "fill",
    "weights": {"memory": 1},
    "rerank": False,
}


# --------------------------------------------------------------------------- loopback stub


class _Stub:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.port = 0
        self._lock = threading.Lock()

    def url(self, path: str = "/v1/rerank", *, host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}{path}"


def _handler(state: _Stub) -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = json.loads(raw)
            with state._lock:
                state.requests.append({"path": self.path, "body": body})
            n = len(body["documents"])
            payload = json.dumps(
                {
                    "model": body.get("model", "synthetic"),
                    "results": [{"index": i, "relevance_score": float(n - i)} for i in range(n)],
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: Any) -> None:
            del args

    return Handler


@pytest.fixture
def loopback_only(disable_network: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def host_of(address: Any) -> str:
        return str(address[0]) if isinstance(address, tuple) and address else str(address)

    def guard(real: Any, address_index: int) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            if host_of(args[address_index]) not in _LOOPBACK:
                raise AssertionError("Tests must not open non-loopback sockets")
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
    state = _Stub()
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
    return [f"ordinary-{n:04d}" for n in range(10000) if split_of(f"ordinary-{n:04d}") == "dev"][
        :count
    ]


def _write_bank(root: Path) -> Path:
    vault = root / "vault"
    vault.mkdir(parents=True)
    for i in range(2):
        (vault / f"a1r2-d{i}.md").write_text(
            f"---\nid: mem:a1r2-d{i}\nstatus: current\n---\n# Card {i}\n"
            f"Synthetic cedar pebble card number {i}.\n",
            encoding="utf-8",
        )
    rows = [
        {
            "id": qid,
            "category": "ordinary",
            "intent": "lookup",
            "query": "which cedar pebble card",
            "gt_memory": [f"mem:a1r2-d{j}"],
            "gt_notes": [],
            "gt_conversations": [],
            "gt_old": [],
            "tags": ["ordinary"],
        }
        for j, qid in enumerate(_dev_ids(2))
    ]
    raw = "\n".join(json.dumps(row, sort_keys=True) for row in rows).encode("utf-8") + b"\n"
    (root / "questions.jsonl").write_bytes(raw)
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "bank_version": "synthetic-a1r2-v1",
                "questions_sha256": hashlib.sha256(raw).hexdigest(),
                "schema": "eval-bank-v1",
                "seed": 1,
            }
        ),
        encoding="utf-8",
    )
    (root / "aliases.json").write_text(json.dumps({"items": []}), encoding="utf-8")
    return root


def _rerank_arm(endpoint: Any = _GOOD_ENDPOINT, **extra_backend: Any) -> dict[str, Any]:
    backend: dict[str, Any] = {
        "endpoint": endpoint,
        "backend": "llama.cpp",
        "model": "synthetic-reranker",
        "timeout_seconds": 2,
        "candidates": 4,
    }
    backend.update(extra_backend)
    return {
        **_BASE_ARM,
        "name": "rr",
        "rerank": True,
        "rerank_backend": backend,
    }


def _run_cli_raw(
    tmp_path: Path, bank: Path, raw_text: str, tag: str
) -> tuple[int, Path]:
    arms_path = tmp_path / f"arms-{tag}.json"
    arms_path.write_text(raw_text, encoding="utf-8")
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


# --------------------------------------------------------------------------- 1. Illegal endpoints


_ILLEGAL_ENDPOINTS = [
    # Leading / trailing whitespace
    pytest.param(" http://127.0.0.1:8099/v1/rerank", id="lead-space"),
    pytest.param("http://127.0.0.1:8099/v1/rerank ", id="trail-space"),
    pytest.param("\thttp://127.0.0.1:8099/v1/rerank", id="lead-tab"),
    pytest.param("http://127.0.0.1:8099/v1/rerank\n", id="trail-lf"),
    pytest.param("http://127.0.0.1:8099/v1/rerank\r", id="trail-cr"),
    pytest.param("\u00a0http://127.0.0.1:8099/v1/rerank", id="lead-nbsp"),
    pytest.param("http://127.0.0.1:8099/v1/rerank\u3000", id="trail-ideo-space"),
    # Scheme not http / https
    pytest.param("ftp://127.0.0.1:8099/v1/rerank", id="scheme-ftp"),
    pytest.param("file:///etc/passwd", id="scheme-file"),
    pytest.param("ws://127.0.0.1:8099/v1/rerank", id="scheme-ws"),
    pytest.param("wss://127.0.0.1:8099/v1/rerank", id="scheme-wss"),
    pytest.param("gopher://127.0.0.1:8099/v1/rerank", id="scheme-gopher"),
    pytest.param("javascript:alert(1)", id="scheme-javascript"),
    pytest.param("127.0.0.1:8099/v1/rerank", id="scheme-missing"),
    pytest.param("//127.0.0.1:8099/v1/rerank", id="scheme-relative"),
    pytest.param("", id="empty-string"),
    # Unallowed non-loopback hosts
    pytest.param("http://10.0.0.5:8099/v1/rerank", id="nonloop-rfc1918-10"),
    pytest.param("http://192.168.1.20:8099/v1/rerank", id="nonloop-rfc1918-192"),
    pytest.param("http://172.16.0.1:8099/v1/rerank", id="nonloop-rfc1918-172"),
    pytest.param("https://api.example.com/v1/rerank", id="nonloop-domain-https"),
    pytest.param("http://example.com:8099/v1/rerank", id="nonloop-domain-http"),
    pytest.param("http://0.0.0.0:8099/v1/rerank", id="nonloop-unspecified-v4"),
    pytest.param("http://[::]:8099/v1/rerank", id="nonloop-unspecified-v6"),
    pytest.param("http://[::2]:8099/v1/rerank", id="nonloop-v6"),
    pytest.param("http://[2001:db8::1]:8099/v1/rerank", id="nonloop-v6-doc"),
    pytest.param("http://127.0.0.1.example.com/v1/rerank", id="nonloop-suffix-ip"),
    pytest.param("http://localhost.example.com/v1/rerank", id="nonloop-suffix-localhost"),
    pytest.param("http://[::ffff:10.0.0.1]:8099/v1/rerank", id="nonloop-v4mapped-v6"),
    pytest.param("http://127.1:8099/v1/rerank", id="nonloop-short-ipv4"),
    pytest.param("http://2130706433:8099/v1/rerank", id="nonloop-decimal-ipv4"),
    # Malformed / smuggling / port-0 / fragment / interior control chars
    pytest.param("http://user@127.0.0.1:8099/v1/rerank", id="userinfo-user"),
    pytest.param("http://@127.0.0.1:8099/v1/rerank", id="userinfo-empty"),
    pytest.param("http://[::1%25lo0]:8099/v1/rerank", id="ipv6-zone-id"),
    pytest.param("http://127.0.0.1:0/v1/rerank", id="port-zero"),
    pytest.param("http://127.0.0.1:65536/v1/rerank", id="port-overflow"),
    pytest.param("http://127.0.0.1:abc/v1/rerank", id="port-alpha"),
    pytest.param("http://127.0.0.1:8099/v1/rerank#frag", id="fragment"),
    pytest.param("http://127.0.0.1:8099/v1/rerank#", id="fragment-empty"),
    pytest.param("http://127.0.0.1:8099/v1/re\trank", id="interior-tab"),
    pytest.param("http://127.0.0.1:8099/v1/re\x00rank", id="interior-nul"),
    # Non-string types
    pytest.param(None, id="type-null"),
    pytest.param(8099, id="type-int"),
    pytest.param(12.5, id="type-float"),
    pytest.param(True, id="type-bool-true"),
    pytest.param(False, id="type-bool-false"),
    pytest.param(["http://127.0.0.1:8099/v1/rerank"], id="type-list"),
    pytest.param({"url": "http://127.0.0.1:8099/v1/rerank"}, id="type-object"),
]


@pytest.mark.parametrize("endpoint", _ILLEGAL_ENDPOINTS)
def test_cli_illegal_endpoint_exits_2_with_reason_code(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    endpoint: Any,
) -> None:
    bank = _write_bank(tmp_path / "bank")
    raw = json.dumps([_rerank_arm(endpoint=endpoint)])
    code, out = _run_cli_raw(tmp_path, bank, raw, "bad-endpoint")
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err.strip() == "rerank_config_invalid:endpoint"
    assert not out.exists()


@pytest.mark.parametrize(
    "lead,trail",
    [(" ", ""), ("", " "), ("\t", ""), ("", "\n")],
    ids=["lead-space", "trail-space", "lead-tab", "trail-lf"],
)
def test_cli_padded_live_stub_endpoint_sends_zero_requests(
    tmp_path: Path,
    stub: _Stub,
    capsys: pytest.CaptureFixture[str],
    lead: str,
    trail: str,
) -> None:
    bank = _write_bank(tmp_path / "bank")
    raw = json.dumps([_rerank_arm(endpoint=lead + stub.url() + trail)])
    code, out = _run_cli_raw(tmp_path, bank, raw, "padded-live")
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err.strip() == "rerank_config_invalid:endpoint"
    assert stub.requests == []
    assert not out.exists()


# ------------------------------------------------------------------ 2. Strict RFC 8259 JSON


_NONSTANDARD_CONSTANTS = ["NaN", "Infinity", "-Infinity"]


@pytest.mark.parametrize("token", _NONSTANDARD_CONSTANTS)
def test_cli_nonstandard_constant_in_weights_rejected_as_config_invalid_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    token: str,
) -> None:
    bank = _write_bank(tmp_path / "bank")
    raw = (
        '[{"name":"base","memory":true,"bm25s":false,"qdrant":false,'
        f'"multihop":false,"fusion":"rrf","weights":{{"memory":{token}}},"rerank":false}}]'
    )
    code, out = _run_cli_raw(tmp_path, bank, raw, f"weight-{token}")
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err.strip() == "config_invalid_json"
    assert not out.exists()


@pytest.mark.parametrize("token", _NONSTANDARD_CONSTANTS)
@pytest.mark.parametrize("field", ["timeout_seconds", "candidates", "endpoint"])
def test_cli_nonstandard_constant_in_rerank_backend_rejected_before_field_validation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    token: str,
    field: str,
) -> None:
    bank = _write_bank(tmp_path / "bank")
    arm = _rerank_arm()
    arm["rerank_backend"][field] = "__SENTINEL__"
    raw = json.dumps([arm]).replace('"__SENTINEL__"', token)
    code, out = _run_cli_raw(tmp_path, bank, raw, f"rr-{field}-{token}")
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err.strip() == "config_invalid_json"
    assert not out.exists()


@pytest.mark.parametrize("token", _NONSTANDARD_CONSTANTS)
def test_cli_nonstandard_constant_in_second_arm_or_extra_field_rejects_whole_file(
    tmp_path: Path,
    stub: _Stub,
    capsys: pytest.CaptureFixture[str],
    token: str,
) -> None:
    bank = _write_bank(tmp_path / "bank")
    first = _rerank_arm(endpoint=stub.url())
    second = {**_BASE_ARM, "name": "second", "extra": "__SENTINEL__"}
    raw = json.dumps([first, second]).replace('"__SENTINEL__"', token)
    code, out = _run_cli_raw(tmp_path, bank, raw, f"extra-{token}")
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err.strip() == "config_invalid_json"
    assert stub.requests == []
    assert not out.exists()


@pytest.mark.parametrize("token", _NONSTANDARD_CONSTANTS)
def test_cli_nonstandard_constant_takes_precedence_over_illegal_endpoint(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    token: str,
) -> None:
    """Strict JSON rejection must happen before any field-level validation."""
    bank = _write_bank(tmp_path / "bank")
    arm = _rerank_arm(endpoint="ftp://example.com/v1/rerank")
    arm["weights"] = {"memory": "__SENTINEL__"}
    raw = json.dumps([arm]).replace('"__SENTINEL__"', token)
    code, out = _run_cli_raw(tmp_path, bank, raw, f"precedence-{token}")
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err.strip() == "config_invalid_json"
    assert not out.exists()


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("NaN", id="top-nan"),
        pytest.param("Infinity", id="top-inf"),
        pytest.param("-Infinity", id="top-neginf"),
        pytest.param("[{", id="truncated"),
        pytest.param("", id="empty"),
        pytest.param("[1,]", id="trailing-comma"),
        pytest.param('[{"nested":{"arr":[1,NaN]}}]', id="nested-nan"),
    ],
)
def test_cli_malformed_or_top_level_nonstandard_json_returns_config_invalid_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    raw: str,
) -> None:
    bank = _write_bank(tmp_path / "bank")
    code, out = _run_cli_raw(tmp_path, bank, raw, "malformed")
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err.strip() == "config_invalid_json"
    assert not out.exists()


def test_cli_invalid_utf8_config_returns_config_invalid_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bank = _write_bank(tmp_path / "bank")
    arms_path = tmp_path / "arms-bad-utf8.json"
    arms_path.write_bytes(b"\xff\xfe[]")
    out = tmp_path / "out-bad-utf8"
    code = tool_main(
        ["run", "--bank", str(bank), "--arms", str(arms_path), "--out", str(out)]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err.strip() == "config_invalid_json"
    assert not out.exists()


def test_cli_nonstandard_constant_rejected_even_when_bank_is_missing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    arms_path = tmp_path / "arms-nan.json"
    arms_path.write_text("[NaN]", encoding="utf-8")
    out = tmp_path / "out-missing-bank"
    code = tool_main(
        [
            "run",
            "--bank",
            str(tmp_path / "no-such-bank"),
            "--arms",
            str(arms_path),
            "--out",
            str(out),
        ]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err.strip() == "config_invalid_json"
    assert not out.exists()


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("null", id="null"),
        pytest.param("42", id="int"),
        pytest.param("true", id="bool"),
        pytest.param("{}", id="empty-object"),
        pytest.param('{"name":"base"}', id="object"),
        pytest.param('"hello"', id="string"),
        pytest.param("[123]", id="list-int"),
        pytest.param("[null]", id="list-null"),
        pytest.param('["x"]', id="list-str"),
    ],
)
def test_cli_valid_json_with_non_arm_list_shape_returns_invalid_arm(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    raw: str,
) -> None:
    bank = _write_bank(tmp_path / "bank")
    code, out = _run_cli_raw(tmp_path, bank, raw, "bad-shape")
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err.strip() == "invalid_arm"
    assert not out.exists()


@pytest.mark.parametrize(
    "literal",
    [pytest.param("1e500", id="float-overflow"), pytest.param("9" * 400, id="int-overflow")],
)
def test_cli_overflow_weight_and_timeout_exit_2_without_traceback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    literal: str,
) -> None:
    bank = _write_bank(tmp_path / "bank")
    raw_weight = (
        '[{"name":"base","memory":true,"bm25s":false,"qdrant":false,'
        f'"multihop":false,"fusion":"rrf","weights":{{"memory":{literal}}},"rerank":false}}]'
    )
    code_w, out_w = _run_cli_raw(tmp_path, bank, raw_weight, "overflow-weight")
    cap_w = capsys.readouterr()
    assert code_w == 2
    assert cap_w.out == ""
    assert cap_w.err.strip() == "invalid_weight"
    assert not out_w.exists()

    arm = _rerank_arm()
    arm["rerank_backend"]["timeout_seconds"] = "__SENTINEL__"
    raw_timeout = json.dumps([arm]).replace('"__SENTINEL__"', literal)
    code_t, out_t = _run_cli_raw(tmp_path, bank, raw_timeout, "overflow-timeout")
    cap_t = capsys.readouterr()
    assert code_t == 2
    assert cap_t.out == ""
    assert cap_t.err.strip() == "rerank_config_invalid:timeout_seconds"
    assert not out_t.exists()


def test_subprocess_cli_exit_2_and_exact_stderr_for_both_codes(tmp_path: Path) -> None:
    bank = _write_bank(tmp_path / "bank")
    env = {k: v for k, v in os.environ.items() if k not in _PROXY_VARS}

    bad_json = tmp_path / "arms-nan.json"
    bad_json.write_text(
        '[{"name":"base","memory":true,"bm25s":false,"qdrant":false,'
        '"multihop":false,"fusion":"fill","weights":{"memory":NaN},"rerank":false}]',
        encoding="utf-8",
    )
    res_json = subprocess.run(
        [
            sys.executable,
            "-m",
            "eval.tool",
            "run",
            "--bank",
            str(bank),
            "--arms",
            str(bad_json),
            "--out",
            str(tmp_path / "out-sub-nan"),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert res_json.returncode == 2
    assert res_json.stdout == ""
    assert res_json.stderr.strip() == "config_invalid_json"
    assert not (tmp_path / "out-sub-nan").exists()

    bad_ep = tmp_path / "arms-ep.json"
    bad_ep.write_text(json.dumps([_rerank_arm(endpoint="http://10.0.0.5:8099/v1/rerank")]), "utf-8")
    res_ep = subprocess.run(
        [
            sys.executable,
            "-m",
            "eval.tool",
            "run",
            "--bank",
            str(bank),
            "--arms",
            str(bad_ep),
            "--out",
            str(tmp_path / "out-sub-ep"),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert res_ep.returncode == 2
    assert res_ep.stdout == ""
    assert res_ep.stderr.strip() == "rerank_config_invalid:endpoint"
    assert not (tmp_path / "out-sub-ep").exists()


# ------------------------------------------------------------------ 3. Valid configs unaffected


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://127.0.0.1:8099/v1/rerank",
        "https://127.0.0.1:8099/v1/rerank",
        "http://127.0.0.1/v1/rerank",
        "https://127.0.0.1/v1/rerank",
        "http://localhost:8099/v1/rerank",
        "https://localhost:8099/rerank",
        "http://[::1]:8099/v1/rerank",
        "http://[::1]/v1/rerank",
    ],
)
def test_valid_loopback_endpoints_remain_accepted(endpoint: str) -> None:
    cfg = validate_rerank_config(_rerank_arm(endpoint=endpoint)["rerank_backend"])
    assert cfg["endpoint"] == endpoint


def test_valid_config_without_rerank_succeeds(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bank = _write_bank(tmp_path / "bank")
    code, out = _run_cli_raw(tmp_path, bank, json.dumps([_BASE_ARM]), "valid-off")
    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    summary = json.loads(captured.out)
    assert summary == json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert (out / "manifest.json").is_file()
    assert (out / "items.jsonl").is_file()


@pytest.mark.parametrize("model_name", ["NaN", "Infinity", "-Infinity"])
def test_valid_config_with_constant_like_json_strings_succeeds(
    tmp_path: Path,
    stub: _Stub,
    capsys: pytest.CaptureFixture[str],
    model_name: str,
) -> None:
    bank = _write_bank(tmp_path / "bank")
    arm = _rerank_arm(endpoint=stub.url(), model=model_name)
    code, out = _run_cli_raw(tmp_path, bank, json.dumps([arm]), f"valid-str-{model_name}")
    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    summary = json.loads(captured.out)
    assert summary["arms"]["rr"]["rerank"]["applied"] == 2
    assert len(stub.requests) == 2
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["arms"][0]["rerank_backend"]["model"] == model_name

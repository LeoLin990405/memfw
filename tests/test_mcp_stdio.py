"""Unit tests for the shared stdlib-only MCP stdio client (``packages/memfw-mcp-stdio``)."""

from __future__ import annotations

import ast
import json
import os
import sys
import textwrap
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = ROOT / "packages" / "memfw-mcp-stdio"
PKG_SRC = PKG_DIR / "src"
if str(PKG_SRC) not in sys.path:
    sys.path.insert(0, str(PKG_SRC))

from memfw_mcp_stdio import (  # noqa: E402
    ERROR_CODES,
    MAX_LINE_BYTES,
    MAX_SERVER_REQUESTS,
    PROTOCOL_VERSION,
    McpStdioClient,
    McpStdioConfig,
    McpStdioError,
    ToolResult,
    create_mcp_client,
    extract_tool_payload,
    parse_stdio_frame,
    scrub_child_env,
)

FAKE_SERVER_SCRIPT = textwrap.dedent(
    """\
    import json
    import os
    import signal
    import subprocess
    import sys
    import time

    LOG_PATH = os.environ.get("TEST_MCP_LOG", "")
    MODE = os.environ.get("TEST_MCP_MODE", "normal")
    GRANDCHILD_PID_PATH = os.environ.get("TEST_MCP_GRANDCHILD_PID", "")
    SECRET_MARKER = "SYNTHETIC_SECRET_TOKEN_DO_NOT_LEAK"
    BODY_MARKER = "SYNTHETIC_DOC_BODY_DO_NOT_LEAK"

    def log_event(event):
        if not LOG_PATH:
            return
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\\n")

    def emit(obj, sse=False):
        raw = json.dumps(obj)
        if sse:
            sys.stdout.write(": keepalive comment\\n")
            sys.stdout.write("event: message\\n")
            sys.stdout.write("id: 1\\n")
            sys.stdout.write("retry: 1000\\n")
            sys.stdout.write("data: " + raw + "\\n\\n")
        else:
            sys.stdout.write(raw + "\\n")
        sys.stdout.flush()

    if MODE == "stderr_secret":
        sys.stderr.write(f"debug stderr {SECRET_MARKER} {BODY_MARKER}\\n")
        sys.stderr.flush()

    if MODE == "spawn_sigterm_immune":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        child_code = (
            "import signal, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "time.sleep(60)"
        )
        grandchild = subprocess.Popen([sys.executable, "-c", child_code])
        if GRANDCHILD_PID_PATH:
            with open(GRANDCHILD_PID_PATH, "w", encoding="utf-8") as fh:
                fh.write(str(grandchild.pid))

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        msg = json.loads(line)
        log_event(msg)
        method = msg.get("method")
        ident = msg.get("id")

        if method == "initialize":
            emit(
                {
                    "jsonrpc": "2.0",
                    "id": ident,
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "serverInfo": {
                            "name": "fake-mcp server!@#",
                            "version": "1.2.3+test$%",
                        },
                    },
                },
                sse=(MODE == "sse"),
            )
            continue

        if method == "notifications/initialized":
            continue

        if method == "tools/call":
            params = msg.get("params") or {}
            tool = params.get("name")
            args = params.get("arguments") or {}

            if tool == "json_text":
                payload_text = json.dumps({"ok": True, "echo": args})
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "result": {"content": [{"type": "text", "text": payload_text}]},
                    },
                    sse=(MODE == "sse"),
                )
            elif tool == "json_list":
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps([1, 2, 3])}]
                        },
                    }
                )
            elif tool == "markdown_text":
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "result": {
                            "content": [{"type": "text", "text": "# Heading\\n\\nPlain body"}]
                        },
                    }
                )
            elif tool == "empty_text":
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "result": {"content": [{"type": "text", "text": ""}]},
                    }
                )
            elif tool == "structured_wrapped":
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "result": {"structuredContent": {"result": {"pages": 4}}},
                    }
                )
            elif tool == "structured_plain":
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "result": {"structuredContent": {"pages": 7, "result": None}},
                    }
                )
            elif tool == "noise_and_ping":
                sys.stdout.write("stray debug line not json\\n")
                sys.stdout.write("[1, 2, 3]\\n")
                sys.stdout.flush()
                emit({"jsonrpc": "2.0", "method": "notifications/progress", "params": {"p": 1}})
                emit({"jsonrpc": "2.0", "id": "srv-ping-1", "method": "ping", "params": {}})
                ping_reply = json.loads(sys.stdin.readline())
                log_event({"server_saw_reply": ping_reply})
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": "srv-unk-1",
                        "method": "unknown/method",
                        "params": {},
                    }
                )
                unk_reply = json.loads(sys.stdin.readline())
                log_event({"server_saw_reply": unk_reply})
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "result": {"content": [{"type": "text", "text": "after-ping"}]},
                    }
                )
            elif tool == "rpc_error_secret":
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "error": {
                            "code": -32000,
                            "message": f"boom {SECRET_MARKER} {BODY_MARKER}",
                        },
                    }
                )
            elif tool == "rpc_error_custom":
                if args.get("non_mapping"):
                    err_body = f"raw {SECRET_MARKER} {BODY_MARKER}"
                else:
                    err_body = {
                        "message": f"boom {SECRET_MARKER} {BODY_MARKER}",
                        "data": {"secret": SECRET_MARKER, "body": BODY_MARKER},
                    }
                    if "code" in args:
                        err_body["code"] = args["code"]
                emit({"jsonrpc": "2.0", "id": ident, "error": err_body})
            elif tool == "tool_error_secret":
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "result": {
                            "isError": True,
                            "content": [
                                {
                                    "type": "text",
                                    "text": f"tool failed {SECRET_MARKER} {BODY_MARKER}",
                                }
                            ],
                        },
                    }
                )
            elif tool == "bad_result":
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "result": {"content": [{"type": "image", "data": "abc"}]},
                    }
                )
            elif tool == "sleep":
                time.sleep(float(args.get("seconds", 5.0)))
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "result": {"content": [{"type": "text", "text": "woke"}]},
                    }
                )
            elif tool == "flood":
                count = int(args.get("count", 40))
                for idx in range(count):
                    emit({"jsonrpc": "2.0", "id": f"flood-{idx}", "method": "ping", "params": {}})
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "result": {"content": [{"type": "text", "text": "never"}]},
                    }
                )
            elif tool == "oversized":
                limit = int(args.get("bytes", 8 * 1024 * 1024 + 64))
                sys.stdout.write("x" * limit + "\\n")
                sys.stdout.flush()
            elif tool == "exit_early":
                sys.exit(0)
            elif tool == "dump_env":
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(dict(os.environ))}]
                        },
                    }
                )
            elif tool == "ignore_eof":
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": ident,
                        "result": {"content": [{"type": "text", "text": "alive"}]},
                    }
                )
                time.sleep(60)
    """
)


def _write_server(tmp_path: Path) -> Path:
    script = tmp_path / "fake_mcp_server.py"
    script.write_text(FAKE_SERVER_SCRIPT, encoding="utf-8")
    return script


def _make_config(
    tmp_path: Path,
    *,
    mode: str = "normal",
    extra_env: dict[str, str] | None = None,
    initialize_timeout: float = 10.0,
    default_timeout: float = 10.0,
    total_timeout: float | None = None,
) -> tuple[McpStdioConfig, Path]:
    script = _write_server(tmp_path)
    log_path = tmp_path / "server-log.jsonl"
    env = {"TEST_MCP_LOG": str(log_path), "TEST_MCP_MODE": mode}
    if extra_env:
        env.update(extra_env)
    cfg = McpStdioConfig(
        command=(sys.executable, "-u", str(script)),
        env=env,
        tmpdir=tmp_path,
        initialize_timeout=initialize_timeout,
        default_timeout=default_timeout,
        total_timeout=total_timeout,
    )
    return cfg, log_path


def _read_log(log_path: Path) -> list[dict[str, Any]]:
    if not log_path.exists():
        return []
    return [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# -- Happy paths & protocol parsing --------------------------------------------


def test_handshake_and_tool_payload_variants(tmp_path: Path) -> None:
    cfg, log_path = _make_config(tmp_path)
    with create_mcp_client(cfg) as client:
        assert client.started is True
        assert client.server_name == "fake-mcpserver"
        assert client.server_version == "1.2.3+test"

        # JSON dict in text
        res_json = client.call_tool("json_text", {"item": "sample"})
        assert res_json == ToolResult(
            payload={"ok": True, "echo": {"item": "sample"}},
            raw_text=json.dumps({"ok": True, "echo": {"item": "sample"}}),
            is_json=True,
        )

        # JSON list in text
        res_list = client.call_tool("json_list")
        assert res_list == ToolResult(payload=[1, 2, 3], raw_text="[1, 2, 3]", is_json=True)

        # Plain Markdown text
        res_md = client.call_tool("markdown_text")
        assert res_md == ToolResult(
            payload="# Heading\n\nPlain body",
            raw_text="# Heading\n\nPlain body",
            is_json=False,
        )

        # Empty text is valid (e.g. empty OCR output)
        res_empty = client.call_tool("empty_text")
        assert res_empty == ToolResult(payload="", raw_text="", is_json=False)

        # structuredContent unwrapping
        res_sw = client.call_tool("structured_wrapped")
        assert res_sw == ToolResult(payload={"pages": 4}, raw_text=None, is_json=True)

        res_sp = client.call_tool("structured_plain")
        assert res_sp == ToolResult(
            payload={"pages": 7, "result": None}, raw_text=None, is_json=True
        )

    assert client.started is False
    events = _read_log(log_path)
    methods = [e.get("method") for e in events if "method" in e]
    assert methods[0] == "initialize"
    assert methods[1] == "notifications/initialized"
    # CRITICAL: tools/list must NEVER be sent automatically during start()
    assert "tools/list" not in methods
    assert events[0]["params"]["protocolVersion"] == PROTOCOL_VERSION


def test_sse_framed_stdout_responses(tmp_path: Path) -> None:
    cfg, _ = _make_config(tmp_path, mode="sse")
    with create_mcp_client(cfg) as client:
        res = client.call_tool("json_text", {"mode": "sse"})
        assert res.is_json is True
        assert res.payload == {"ok": True, "echo": {"mode": "sse"}}


def test_stray_noise_server_ping_and_unknown_request(tmp_path: Path) -> None:
    cfg, log_path = _make_config(tmp_path)
    with create_mcp_client(cfg) as client:
        res = client.call_tool("noise_and_ping")
        assert res == ToolResult(payload="after-ping", raw_text="after-ping", is_json=False)

    replies = [e["server_saw_reply"] for e in _read_log(log_path) if "server_saw_reply" in e]
    assert replies == [
        {"jsonrpc": "2.0", "id": "srv-ping-1", "result": {}},
        {
            "jsonrpc": "2.0",
            "id": "srv-unk-1",
            "error": {"code": -32601, "message": "method not found"},
        },
    ]


def test_parse_stdio_frame_variants() -> None:
    assert parse_stdio_frame(b'{"jsonrpc": "2.0", "id": 1, "result": {}}\n') == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {},
    }
    assert parse_stdio_frame(b'data: {"jsonrpc": "2.0", "id": 2, "result": {}}\n') == {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {},
    }
    assert parse_stdio_frame(b'data:{"ok": true}\n') == {"ok": True}
    for ignored in (
        b"\n",
        b"   \r\n",
        b": comment line\n",
        b"event: message\n",
        b"id: 42\n",
        b"retry: 5000\n",
        b"data: \n",
        b"not json at all\n",
        b"[1, 2, 3]\n",
        b'"just a string"\n',
        b"\xff\xfe\xfd\n",
    ):
        assert parse_stdio_frame(ignored) is None


def test_extract_tool_payload_edge_cases() -> None:
    # Plain numeric text stays plain text (not coerced to int)
    num = extract_tool_payload({"content": [{"type": "text", "text": "2026"}]})
    assert num == ToolResult(payload="2026", raw_text="2026", is_json=False)

    # Multiple plain text items are joined
    multi = extract_tool_payload(
        {"content": [{"type": "text", "text": "line 1"}, {"type": "text", "text": "line 2"}]}
    )
    assert multi == ToolResult(payload="line 1\nline 2", raw_text="line 1\nline 2", is_json=False)

    # SSE-framed JSON inside text content
    sse_text = 'event: message\ndata: {"markdown": "# Hi"}\n'
    sse_res = extract_tool_payload({"content": [{"type": "text", "text": sse_text}]})
    assert sse_res == ToolResult(payload={"markdown": "# Hi"}, raw_text=sse_text, is_json=True)

    # Empty text is valid
    empty_res = extract_tool_payload({"content": [{"type": "text", "text": ""}]})
    assert empty_res == ToolResult(payload="", raw_text="", is_json=False)

    # Invalid inputs raise closed-vocabulary mcp_bad_result
    bad_results: tuple[Any, ...] = (
        None,
        "str",
        [],
        {},
        {"content": []},
        {"content": [{"type": "image"}]},
    )
    for bad in bad_results:
        with pytest.raises(McpStdioError) as exc_info:
            extract_tool_payload(bad, tool="probe_tool")
        assert exc_info.value.code == "mcp_bad_result"
        assert exc_info.value.tool == "probe_tool"
        assert exc_info.value.rpc_code is None

    with pytest.raises(McpStdioError) as err_info:
        extract_tool_payload(
            {"isError": True, "content": [{"type": "text", "text": "SECRET_TEXT"}]},
            tool="probe_tool",
        )
    assert err_info.value.code == "mcp_tool_error"
    assert err_info.value.tool == "probe_tool"
    assert err_info.value.rpc_code is None
    assert str(err_info.value) == "mcp_tool_error"
    assert "SECRET_TEXT" not in str(err_info.value)
    assert "SECRET_TEXT" not in repr(err_info.value)


# -- Error handling & NO leakage -----------------------------------------------


def test_errors_never_leak_server_messages_secrets_or_stderr(tmp_path: Path) -> None:
    secret = "SYNTHETIC_SECRET_TOKEN_DO_NOT_LEAK"
    body = "SYNTHETIC_DOC_BODY_DO_NOT_LEAK"

    cfg, _ = _make_config(tmp_path, mode="stderr_secret")
    with create_mcp_client(cfg) as client:
        with pytest.raises(McpStdioError) as rpc_exc:
            client.call_tool("rpc_error_secret")
        assert rpc_exc.value.code == "mcp_error"
        assert rpc_exc.value.tool == "rpc_error_secret"
        assert rpc_exc.value.rpc_code == -32000
        assert str(rpc_exc.value) == "mcp_error"
        assert secret not in str(rpc_exc.value)
        assert body not in str(rpc_exc.value)
        assert secret not in repr(rpc_exc.value)
        assert body not in repr(rpc_exc.value)

        with pytest.raises(McpStdioError) as tool_exc:
            client.call_tool("tool_error_secret")
        assert tool_exc.value.code == "mcp_tool_error"
        assert tool_exc.value.tool == "tool_error_secret"
        assert tool_exc.value.rpc_code is None
        assert str(tool_exc.value) == "mcp_tool_error"
        assert secret not in str(tool_exc.value)
        assert body not in str(tool_exc.value)
        assert secret not in repr(tool_exc.value)
        assert body not in repr(tool_exc.value)

        with pytest.raises(McpStdioError) as bad_exc:
            client.call_tool("bad_result")
        assert bad_exc.value.code == "mcp_bad_result"
        assert bad_exc.value.tool == "bad_result"
        assert bad_exc.value.rpc_code is None
        assert str(bad_exc.value) == "mcp_bad_result"


def test_rpc_error_codes_and_non_int_codes_ignored(tmp_path: Path) -> None:
    secret = "SYNTHETIC_SECRET_TOKEN_DO_NOT_LEAK"
    body = "SYNTHETIC_DOC_BODY_DO_NOT_LEAK"

    cfg, _ = _make_config(tmp_path)
    with create_mcp_client(cfg) as client:
        for expected_code in (-32602, -32001, 0):
            with pytest.raises(McpStdioError) as exc_info:
                client.call_tool("rpc_error_custom", {"code": expected_code})
            err = exc_info.value
            assert err.code == "mcp_error"
            assert str(err) == "mcp_error"
            assert err.tool == "rpc_error_custom"
            assert err.rpc_code == expected_code
            assert secret not in str(err)
            assert body not in str(err)
            assert secret not in repr(err)
            assert body not in repr(err)

        invalid_cases: tuple[dict[str, Any], ...] = (
            {"code": "bad"},
            {"code": True},
            {"code": False},
            {"code": 1.5},
            {},
            {"non_mapping": True},
        )
        for arguments in invalid_cases:
            with pytest.raises(McpStdioError) as exc_info:
                client.call_tool("rpc_error_custom", arguments)
            err = exc_info.value
            assert err.code == "mcp_error"
            assert str(err) == "mcp_error"
            assert err.tool == "rpc_error_custom"
            assert err.rpc_code is None
            assert secret not in str(err)
            assert body not in str(err)
            assert secret not in repr(err)
            assert body not in repr(err)


def test_error_class_enforces_closed_vocabulary() -> None:
    for code in ERROR_CODES:
        err = McpStdioError(code)
        assert err.code == code
        assert err.tool is None
        assert err.rpc_code is None
        assert str(err) == code

    rich = McpStdioError("mcp_error", tool="ocr_pdf", rpc_code=-32602)
    assert rich.code == "mcp_error"
    assert rich.tool == "ocr_pdf"
    assert rich.rpc_code == -32602
    assert str(rich) == "mcp_error"

    sanitized = McpStdioError(
        "mcp_error",
        tool="",
        rpc_code=True,
    )
    assert sanitized.tool is None
    assert sanitized.rpc_code is None
    assert McpStdioError("mcp_error", rpc_code=False).rpc_code is None
    assert McpStdioError("mcp_error", rpc_code="bad").rpc_code is None  # type: ignore[arg-type]

    with pytest.raises(ValueError) as exc_info:
        McpStdioError("raw server error with SECRET_123")
    assert "SECRET_123" not in str(exc_info.value)


def test_server_early_exit_and_oversized_frame(tmp_path: Path) -> None:
    cfg1, _ = _make_config(tmp_path)
    with create_mcp_client(cfg1) as client:
        with pytest.raises(McpStdioError) as exc_info:
            client.call_tool("exit_early")
        assert exc_info.value.code == "mcp_closed"
        assert exc_info.value.tool == "exit_early"
        assert exc_info.value.rpc_code is None

    cfg2, _ = _make_config(tmp_path)
    with create_mcp_client(cfg2) as client:
        with pytest.raises(McpStdioError) as exc_info:
            client.call_tool("oversized", {"bytes": MAX_LINE_BYTES + 128})
        assert exc_info.value.code == "mcp_message_too_large"
        assert exc_info.value.tool == "oversized"
        assert exc_info.value.rpc_code is None


# -- Timeouts, anti-flood, and process-group cleanup ---------------------------


def test_request_timeout(tmp_path: Path) -> None:
    cfg, _ = _make_config(tmp_path)
    with create_mcp_client(cfg) as client:
        with pytest.raises(McpStdioError) as exc_info:
            client.call_tool("sleep", {"seconds": 5.0}, timeout=0.15)
        assert exc_info.value.code == "mcp_timeout"
        assert exc_info.value.tool == "sleep"
        assert exc_info.value.rpc_code is None


def test_total_timeout_watchdog(tmp_path: Path) -> None:
    cfg, _ = _make_config(tmp_path, total_timeout=0.35, default_timeout=5.0)
    with create_mcp_client(cfg) as client:
        with pytest.raises(McpStdioError) as exc_info:
            client.call_tool("sleep", {"seconds": 5.0})
        assert exc_info.value.code == "mcp_timeout"
        assert exc_info.value.tool == "sleep"
        assert exc_info.value.rpc_code is None


def test_total_timeout_none_allows_sequential_calls_beyond_default_timeout(
    tmp_path: Path,
) -> None:
    cfg, _ = _make_config(tmp_path, total_timeout=None, default_timeout=0.4)
    with create_mcp_client(cfg) as client:
        start = time.monotonic()
        for _ in range(3):
            res = client.call_tool("sleep", {"seconds": 0.18})
            assert res.payload == "woke"
        elapsed = time.monotonic() - start
        assert elapsed > 0.4

        with pytest.raises(McpStdioError) as exc_info:
            client.call_tool("sleep", {"seconds": 2.0}, timeout=0.12)
        assert exc_info.value.code == "mcp_timeout"
        assert exc_info.value.tool == "sleep"
        assert exc_info.value.rpc_code is None


def test_process_group_cleanup_kills_sigterm_immune_grandchild(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    cfg, _ = _make_config(
        tmp_path,
        mode="spawn_sigterm_immune",
        extra_env={"TEST_MCP_GRANDCHILD_PID": str(pid_file)},
    )
    client = create_mcp_client(cfg)
    client.start()
    res = client.call_tool("ignore_eof")
    assert res.payload == "alive"

    # Wait briefly for grandchild PID file if not yet flushed
    deadline = time.monotonic() + 2.0
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert pid_file.exists()
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    # Grandchild is alive before close
    os.kill(grandchild_pid, 0)

    client.close()
    # Close is idempotent
    client.close()

    with pytest.raises(ProcessLookupError):
        os.kill(grandchild_pid, 0)


def test_anti_flood_rejects_excess_server_requests(tmp_path: Path) -> None:
    cfg, _ = _make_config(tmp_path)
    with create_mcp_client(cfg) as client:
        with pytest.raises(McpStdioError) as exc_info:
            client.call_tool("flood", {"count": MAX_SERVER_REQUESTS + 1})
        assert exc_info.value.code == "mcp_flood"
        assert exc_info.value.tool == "flood"
        assert exc_info.value.rpc_code is None


# -- Environment scrubbing -----------------------------------------------------


def test_scrub_child_env_strips_proxies_and_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9999")
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:9999")
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.setenv("OPENAI_API_KEY", "key-dummy-value")
    monkeypatch.setenv("AUTH_TOKEN", "tok-dummy-value")
    monkeypatch.setenv("CLIENT_SECRET", "sec-dummy-value")
    monkeypatch.setenv("DB_PASSWORD", "pw-dummy-value")
    monkeypatch.setenv("PASSWORD_HASH", "pwh-dummy-value")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "dummy-aws")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://example.invalid")
    monkeypatch.setenv("MEMFW_FAKE_OCR_MODE", "scanned-pdf")
    monkeypatch.setenv("UNRELATED_INHERITED", "passes-default-blocked-strict")
    monkeypatch.setenv("PYTHONPATH", "/sample/pythonpath")

    work = tmp_path / "work"
    work.mkdir()
    scrubbed = scrub_child_env(
        extra={
            "SAFE_CUSTOM": "ok",
            "EXTRA_PROXY": "http://127.0.0.1:1111",
            "no_proxy": "example.invalid",
            "MY_API_KEY": "bad",
            "MY_TOKEN": "bad",
            "MY_SECRET": "bad",
            "MY_PASSWORD_VALUE": "bad",
            "PATH": "/evil/path",
            "HOME": "/evil/home",
            "TMPDIR": "/evil/tmp",
            "tmpdir": "/evil/tmp2",
        },
        tmpdir=work,
    )

    assert scrubbed["SAFE_CUSTOM"] == "ok"
    assert scrubbed["TMPDIR"] == str(work)
    assert scrubbed["PYTHONPATH"] == "/sample/pythonpath"
    assert scrubbed["MEMFW_FAKE_OCR_MODE"] == "scanned-pdf"
    assert scrubbed.get("PATH") != "/evil/path"
    assert scrubbed.get("HOME") != "/evil/home"
    for forbidden in (
        "HTTP_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "NO_PROXY",
        "no_proxy",
        "EXTRA_PROXY",
        "OPENAI_API_KEY",
        "MY_API_KEY",
        "AUTH_TOKEN",
        "MY_TOKEN",
        "CLIENT_SECRET",
        "MY_SECRET",
        "DB_PASSWORD",
        "PASSWORD_HASH",
        "MY_PASSWORD_VALUE",
        "AWS_ACCESS_KEY_ID",
        "DEEPSEEK_BASE_URL",
        "tmpdir",
    ):
        assert forbidden not in scrubbed

    strict_scrubbed = scrub_child_env(tmpdir=work, strict_allowlist=True)
    assert "UNRELATED_INHERITED" not in strict_scrubbed
    assert "MEMFW_FAKE_OCR_MODE" not in strict_scrubbed
    assert strict_scrubbed["PYTHONPATH"] == "/sample/pythonpath"


def test_child_process_receives_scrubbed_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("SAMPLE_API_KEY", "dummy-key")
    cfg, _ = _make_config(
        tmp_path,
        extra_env={
            "ALLOWED_FLAG": "yes",
            "EXTRA_SECRET": "dropped",
            "EXTRA_TOKEN": "dropped",
            "DB_PASSWORD_ALT": "dropped",
        },
    )
    with create_mcp_client(cfg) as client:
        res = client.call_tool("dump_env")
        assert res.is_json is True
        child_env = res.payload
        assert isinstance(child_env, dict)
        assert child_env.get("ALLOWED_FLAG") == "yes"
        assert child_env.get("TMPDIR") == str(tmp_path)
        for forbidden in (
            "HTTP_PROXY",
            "SAMPLE_API_KEY",
            "EXTRA_SECRET",
            "EXTRA_TOKEN",
            "DB_PASSWORD_ALT",
        ):
            assert forbidden not in child_env


# -- Config validation & lifecycle guards --------------------------------------


def test_config_validation() -> None:
    for bad_cmd in ((), "", "python", b"python", ("",), ("   ",), ("python", "bad\x00arg")):
        with pytest.raises(McpStdioError) as exc_info:
            McpStdioConfig(command=bad_cmd)  # type: ignore[arg-type]
        assert exc_info.value.code == "bad_mcp_command"

    # Empty or whitespace-only trailing argv arguments are valid POSIX arguments
    cfg_empty_args = McpStdioConfig(command=("python", "--text", "", "--sep", "   \t\n"))
    assert cfg_empty_args.command == ("python", "--text", "", "--sep", "   \t\n")

    for bad_timeout in (0, -1, -0.5, float("nan"), float("inf"), float("-inf"), True, "10"):
        with pytest.raises(McpStdioError) as exc_info:
            McpStdioConfig(command=("python",), initialize_timeout=bad_timeout)  # type: ignore[arg-type]
        assert exc_info.value.code == "invalid_timeout"
        with pytest.raises(McpStdioError) as exc_info:
            McpStdioConfig(command=("python",), default_timeout=bad_timeout)  # type: ignore[arg-type]
        assert exc_info.value.code == "invalid_timeout"
        with pytest.raises(McpStdioError) as exc_info:
            McpStdioConfig(command=("python",), total_timeout=bad_timeout)  # type: ignore[arg-type]
        assert exc_info.value.code == "invalid_timeout"


def test_lifecycle_guards_and_no_io_on_create(tmp_path: Path) -> None:
    missing_bin = tmp_path / "does-not-exist-binary"
    cfg = McpStdioConfig(command=(str(missing_bin),))

    # Factory performs no IO
    client = create_mcp_client(cfg)
    assert isinstance(client, McpStdioClient)
    assert client.started is False

    # call_tool before start fails closed
    with pytest.raises(McpStdioError) as exc_info:
        client.call_tool("anything")
    assert exc_info.value.code == "mcp_not_started"

    # close before start is idempotent
    client.close()
    client.close()

    # start after close fails closed
    with pytest.raises(McpStdioError) as exc_info:
        client.start()
    assert exc_info.value.code == "mcp_closed"

    # start with nonexistent binary raises mcp_start_failed
    client2 = create_mcp_client(cfg)
    with pytest.raises(McpStdioError) as exc_info:
        client2.start()
    assert exc_info.value.code == "mcp_start_failed"

    # invalid per-call timeout
    good_cfg, _ = _make_config(tmp_path)
    with create_mcp_client(good_cfg) as live:
        with pytest.raises(McpStdioError) as exc_info:
            live.call_tool("empty_text", timeout=0.0)
        assert exc_info.value.code == "invalid_timeout"

    # call_tool after close raises mcp_closed
    with pytest.raises(McpStdioError) as exc_info:
        live.call_tool("empty_text")
    assert exc_info.value.code == "mcp_closed"


# -- Packaging & static AST checks ---------------------------------------------


def test_packaging_metadata_symlinks_and_zero_network_imports() -> None:
    pyproject = tomllib.loads((PKG_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["build-system"]["requires"] == ["hatchling==1.33.0"]
    assert pyproject["build-system"]["build-backend"] == "hatchling.build"
    project = pyproject["project"]
    assert project["name"] == "memfw-mcp-stdio"
    assert project["version"] == "0.1.0"
    assert project["requires-python"] == ">=3.11"
    assert project["license"] == "Apache-2.0"
    assert project["license-files"] == ["LICENSE", "NOTICE"]
    assert project["dependencies"] == []
    assert pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == [
        "src/memfw_mcp_stdio"
    ]

    for name in ("LICENSE", "NOTICE"):
        link = PKG_DIR / name
        assert link.is_symlink()
        assert os.readlink(link) == f"../../{name}"
        assert link.resolve() == (ROOT / name).resolve()

    assert (PKG_SRC / "memfw_mcp_stdio" / "py.typed").is_file()

    forbidden_network = {
        "socket",
        "urllib",
        "http",
        "ssl",
        "ftplib",
        "smtplib",
        "poplib",
        "imaplib",
        "xmlrpc",
        "asyncio",
        "httpx",
        "requests",
        "aiohttp",
        "websockets",
    }
    stdlib = sys.stdlib_module_names
    py_files = sorted((PKG_SRC / "memfw_mcp_stdio").glob("*.py"))
    assert len(py_files) >= 4
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in forbidden_network, f"network import {top} in {path.name}"
                    assert top in stdlib, f"non-stdlib import {top} in {path.name}"
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top = node.module.split(".")[0]
                assert top not in forbidden_network, f"network import {top} in {path.name}"
                assert top in stdlib, f"non-stdlib import {top} in {path.name}"

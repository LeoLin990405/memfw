"""Unit and stdio subprocess tests for ``memfw_adapter_notebook_catalog.fake``."""

from __future__ import annotations

import inspect
import io
import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from memfw_adapter_notebook_catalog import fake
from memfw_adapter_notebook_catalog.fake import (
    MAX_PAGE_SIZE,
    PROTOCOL_VERSION,
    RATE_LIMIT_RPC_CODE,
    RATE_LIMIT_RPC_DATA,
    RATE_LIMIT_RPC_MESSAGE,
    READ_TOOL_NAMES,
    WRITE_TOOL_NAMES,
    FakeFixture,
    FakeNotebookMcpServer,
    make_synthetic_fixture,
)


def _adapter_src_dir() -> Path:
    return Path(fake.__file__).resolve().parents[1]


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    src_dir = str(_adapter_src_dir())
    existing = env.get("PYTHONPATH", "")
    parts = [src_dir] + ([existing] if existing else [])
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


class _StdioClient:
    """Minimal NDJSON JSON-RPC 2.0 client over subprocess stdin/stdout."""

    def __init__(self, extra_args: Sequence[str] = ()) -> None:
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "memfw_adapter_notebook_catalog.fake", *extra_args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=_subprocess_env(),
        )
        self._next_id = 0

    def request(self, method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        assert self._proc.stdin is not None
        assert self._proc.stdout is not None
        self._next_id += 1
        req_id = self._next_id
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = dict(params)
        self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()
        raw_line = self._proc.stdout.readline()
        assert raw_line, "fake server closed stdout before replying"
        decoded = json.loads(raw_line)
        assert isinstance(decoded, dict)
        assert decoded.get("id") == req_id
        return decoded

    def notify(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        assert self._proc.stdin is not None
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = dict(params)
        self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()

    def call_tool(self, name: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
        response = self.request(
            "tools/call",
            {"name": name, "arguments": dict(arguments) if arguments is not None else {}},
        )
        assert "result" in response
        result = response["result"]
        assert isinstance(result, dict)
        return result

    def close_with_stderr(self) -> tuple[int, str]:
        if self._proc.stdin is not None and not self._proc.stdin.closed:
            self._proc.stdin.close()
        stderr_text = ""
        if self._proc.stderr is not None:
            stderr_text = self._proc.stderr.read()
            self._proc.stderr.close()
        rc = self._proc.wait(timeout=10)
        if self._proc.stdout is not None:
            self._proc.stdout.close()
        return rc, stderr_text

    def close(self) -> int:
        rc, _ = self.close_with_stderr()
        return rc

    def __enter__(self) -> _StdioClient:
        return self

    def __exit__(self, *args: object) -> None:
        rc = self.close()
        assert rc == 0


def test_in_process_handshake_paging_and_call_log(tmp_path: Path) -> None:
    call_log_file = tmp_path / "calls.jsonl"
    fixture = FakeFixture.from_mapping(
        make_synthetic_fixture(notebook_count=7, notebook_page_size=3, source_page_size=2)
    )
    server = FakeNotebookMcpServer(fixture, call_log_path=call_log_file)

    init_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": PROTOCOL_VERSION},
        }
    )
    assert init_resp is not None
    assert init_resp["result"]["protocolVersion"] == PROTOCOL_VERSION
    assert init_resp["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert init_resp["result"]["serverInfo"]["name"] == "fake-notebook-mcp"

    # Notification produces no reply.
    notif_resp = server.handle_message(
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
    )
    assert notif_resp is None

    # Page through all 7 notebooks across 3 pages (3 + 3 + 1).
    collected_notebooks: list[dict[str, Any]] = []
    page_token: str | None = None
    notebook_pages = 0
    while True:
        args: dict[str, Any] = {"pageSize": 100}
        if page_token is not None:
            args["pageToken"] = page_token
        resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 10 + notebook_pages,
                "method": "tools/call",
                "params": {"name": "list_notebooks", "arguments": args},
            }
        )
        assert resp is not None
        result = resp["result"]
        assert result["isError"] is False
        structured = result["structuredContent"]
        collected_notebooks.extend(structured["notebooks"])
        notebook_pages += 1
        page_token = structured.get("nextPageToken")
        if page_token is None:
            break

    assert notebook_pages == 3
    assert len(collected_notebooks) == 7
    assert all("sources" not in nb for nb in collected_notebooks)

    # Notebook 5 (notebooks/nb-005) has 4 sources -> 2 pages at source_page_size=2.
    collected_sources: list[dict[str, Any]] = []
    src_token: str | None = None
    source_pages = 0
    while True:
        src_args: dict[str, Any] = {"parent": "notebooks/nb-005", "pageSize": 100}
        if src_token is not None:
            src_args["pageToken"] = src_token
        resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 100 + source_pages,
                "method": "tools/call",
                "params": {"name": "list_sources", "arguments": src_args},
            }
        )
        assert resp is not None
        structured = resp["result"]["structuredContent"]
        collected_sources.extend(structured["sources"])
        source_pages += 1
        src_token = structured.get("nextPageToken")
        if src_token is None:
            break

    assert source_pages == 2
    assert len(collected_sources) == 4
    assert server.call_log == [
        "initialize",
        "notifications/initialized",
        "list_notebooks",
        "list_notebooks",
        "list_notebooks",
        "list_sources",
        "list_sources",
    ]

    disk_lines = [
        json.loads(line) for line in call_log_file.read_text(encoding="utf-8").splitlines()
    ]
    assert [entry["method"] for entry in disk_lines] == server.call_log


def test_in_process_serve_stream_ping_get_and_write_rejection() -> None:
    server = FakeNotebookMcpServer(make_synthetic_fixture(notebook_count=2))
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "get_notebook", "arguments": {"name": "notebooks/nb-002"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "get_source",
                "arguments": {"name": "notebooks/nb-002/sources/s-001"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "create_notebook", "arguments": {"displayName": "Forbidden"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "list_sources", "arguments": {"parent": "notebooks/nb-002"}},
        },
    ]
    stdin = io.StringIO("\n".join(json.dumps(item) for item in requests) + "\n")
    stdout = io.StringIO()
    assert server.serve(stdin, stdout) == 0

    replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert len(replies) == 5
    assert replies[0]["result"] == {}
    assert replies[1]["result"]["structuredContent"]["name"] == "notebooks/nb-002"
    assert (
        replies[2]["result"]["structuredContent"]["name"] == "notebooks/nb-002/sources/s-001"
    )
    assert replies[3]["result"]["isError"] is True
    assert replies[3]["result"]["content"][0]["text"] == "write_not_allowed"
    assert len(replies[4]["result"]["structuredContent"]["sources"]) == 1
    assert "create_notebook" in server.call_log


def test_stdio_subprocess_paged_flow_and_call_log(tmp_path: Path) -> None:
    fixture_path = tmp_path / "fixture.json"
    call_log_path = tmp_path / "calls.jsonl"
    fixture_path.write_text(
        json.dumps(
            make_synthetic_fixture(notebook_count=7, notebook_page_size=3, source_page_size=2)
        ),
        encoding="utf-8",
    )

    with _StdioClient(
        ["--fixture", str(fixture_path), "--call-log", str(call_log_path)]
    ) as client:
        init = client.request("initialize", {"protocolVersion": PROTOCOL_VERSION})
        assert init["result"]["protocolVersion"] == PROTOCOL_VERSION
        client.notify("notifications/initialized")

        notebooks: list[dict[str, Any]] = []
        token: str | None = None
        pages = 0
        while True:
            args: dict[str, Any] = {"pageSize": 50}
            if token is not None:
                args["pageToken"] = token
            res = client.call_tool("list_notebooks", args)
            assert res["isError"] is False
            sc = res["structuredContent"]
            notebooks.extend(sc["notebooks"])
            pages += 1
            token = sc.get("nextPageToken")
            if token is None:
                break

        assert pages == 3
        assert len(notebooks) == 7

        # Notebook 4 (notebooks/nb-004) has 3 sources -> 2 pages (2 + 1).
        sources: list[dict[str, Any]] = []
        s_token: str | None = None
        s_pages = 0
        while True:
            s_args: dict[str, Any] = {"parent": "notebooks/nb-004", "pageSize": 50}
            if s_token is not None:
                s_args["pageToken"] = s_token
            res = client.call_tool("list_sources", s_args)
            assert res["isError"] is False
            sc = res["structuredContent"]
            sources.extend(sc["sources"])
            s_pages += 1
            s_token = sc.get("nextPageToken")
            if s_token is None:
                break

        assert s_pages == 2
        assert len(sources) == 3

    entries = [json.loads(line) for line in call_log_path.read_text(encoding="utf-8").splitlines()]
    methods = [entry["method"] for entry in entries]
    assert methods == [
        "initialize",
        "notifications/initialized",
        "list_notebooks",
        "list_notebooks",
        "list_notebooks",
        "list_sources",
        "list_sources",
    ]


def test_tools_list_schemas_and_advertise_write_tools() -> None:
    with _StdioClient() as client:
        listed = client.request("tools/list", {})
        tools = listed["result"]["tools"]
        names = [tool["name"] for tool in tools]
        assert names == list(READ_TOOL_NAMES)

        by_name = {tool["name"]: tool for tool in tools}
        nb_props = by_name["list_notebooks"]["inputSchema"]["properties"]
        assert "filter" in nb_props
        assert nb_props["pageSize"] == {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_PAGE_SIZE,
        }
        assert "pageToken" in nb_props

        src_schema = by_name["list_sources"]["inputSchema"]
        assert src_schema["required"] == ["parent"]
        src_prop_keys = list(src_schema["properties"].keys())
        assert src_prop_keys[0] == "parent"
        assert src_schema["properties"]["pageSize"] == {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_PAGE_SIZE,
        }
        assert "pageToken" in src_schema["properties"]

    with _StdioClient(["--advertise-write-tools"]) as client:
        listed = client.request("tools/list", {})
        names = [tool["name"] for tool in listed["result"]["tools"]]
        assert names == [*READ_TOOL_NAMES, *WRITE_TOOL_NAMES]

        # Calling an advertised write tool still returns isError: True.
        for write_tool in WRITE_TOOL_NAMES:
            res = client.call_tool(write_tool, {"displayName": "Synthetic Write"})
            assert res["isError"] is True
            assert res["content"][0]["text"] == "write_not_allowed"


def test_page_size_validation_and_parent_precedence() -> None:
    server = FakeNotebookMcpServer(
        make_synthetic_fixture(notebook_count=7, notebook_page_size=5, source_page_size=4)
    )

    # Effective page size is min(fixture_page_size, requested pageSize).
    resp_small = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "list_notebooks", "arguments": {"pageSize": 2, "filter": ""}},
        }
    )
    assert resp_small is not None
    assert resp_small["result"]["isError"] is False
    assert len(resp_small["result"]["structuredContent"]["notebooks"]) == 2
    assert resp_small["result"]["structuredContent"]["nextPageToken"] == "2"

    # Requested pageSize=100 is capped by fixture notebook_page_size=5.
    resp_capped = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "list_notebooks", "arguments": {"pageSize": 100}},
        }
    )
    assert resp_capped is not None
    assert resp_capped["result"]["isError"] is False
    assert len(resp_capped["result"]["structuredContent"]["notebooks"]) == 5
    assert resp_capped["result"]["structuredContent"]["nextPageToken"] == "5"

    # list_sources honors parent first (takes precedence over legacy notebook key) and pageSize.
    resp_parent = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "list_sources",
                "arguments": {
                    "parent": "notebooks/nb-005",
                    "notebook": "notebooks/nb-002",
                    "pageSize": 2,
                },
            },
        }
    )
    assert resp_parent is not None
    assert resp_parent["result"]["isError"] is False
    sc = resp_parent["result"]["structuredContent"]
    assert len(sc["sources"]) == 2
    assert sc["sources"][0]["name"].startswith("notebooks/nb-005/sources/")
    assert sc["nextPageToken"] == "2"

    # Legacy notebook key still works when parent is absent.
    resp_legacy = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "list_sources", "arguments": {"notebook": "notebooks/nb-002"}},
        }
    )
    assert resp_legacy is not None
    assert resp_legacy["result"]["isError"] is False
    assert len(resp_legacy["result"]["structuredContent"]["sources"]) == 1

    # Invalid pageSize values (>100, <=0, bool, str, None) return invalid_page_size.
    invalid_sizes: list[Any] = [101, 0, -5, True, False, "10", 2.5, None]
    for idx, bad_size in enumerate(invalid_sizes, start=10):
        nb_err = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {"name": "list_notebooks", "arguments": {"pageSize": bad_size}},
            }
        )
        assert nb_err is not None
        assert nb_err["result"]["isError"] is True
        assert nb_err["result"]["content"][0]["text"] == "invalid_page_size"

        src_err = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": idx + 100,
                "method": "tools/call",
                "params": {
                    "name": "list_sources",
                    "arguments": {"parent": "notebooks/nb-005", "pageSize": bad_size},
                },
            }
        )
        assert src_err is not None
        assert src_err["result"]["isError"] is True
        assert src_err["result"]["content"][0]["text"] == "invalid_page_size"


def test_fail_list_sources_on_and_custom_error_message() -> None:
    custom_msg = "SYNTHETIC_FAILURE_TOKEN_42 synthetic-secret-title"
    with _StdioClient(
        ["--fail-list-sources-on", "2", "--fail-error-message", custom_msg]
    ) as client:
        first = client.call_tool("list_sources", {"parent": "notebooks/nb-001"})
        assert first["isError"] is False

        second = client.call_tool("list_sources", {"parent": "notebooks/nb-002"})
        assert second["isError"] is True
        assert second["content"][0]["text"] == custom_msg

        third = client.call_tool("list_sources", {"parent": "notebooks/nb-003"})
        assert third["isError"] is False


def test_rate_limit_injection_twice_then_succeeds() -> None:
    with _StdioClient(["--rate-limit-list-sources", "2"]) as client:
        first = client.call_tool("list_sources", {"parent": "notebooks/nb-002"})
        assert first["isError"] is True
        assert "RESOURCE_EXHAUSTED" in first["content"][0]["text"]
        assert "429" in first["content"][0]["text"]

        second = client.call_tool("list_sources", {"parent": "notebooks/nb-002"})
        assert second["isError"] is True
        assert "RESOURCE_EXHAUSTED" in second["content"][0]["text"]

        third = client.call_tool("list_sources", {"parent": "notebooks/nb-002"})
        assert third["isError"] is False
        assert len(third["structuredContent"]["sources"]) == 1

    # Also verify targeted call index via --rate-limit-call and --rate-limit-tool.
    with _StdioClient(
        ["--rate-limit-call", "list_sources:2:2", "--rate-limit-tool", "list_notebooks:1"]
    ) as client:
        nb_first = client.call_tool("list_notebooks", {})
        assert nb_first["isError"] is True
        assert "429" in nb_first["content"][0]["text"]

        nb_second = client.call_tool("list_notebooks", {})
        assert nb_second["isError"] is False

        # Logical call 1 to list_sources succeeds immediately.
        src_call_1 = client.call_tool("list_sources", {"parent": "notebooks/nb-001"})
        assert src_call_1["isError"] is False

        # Logical call 2 fails twice with 429, then succeeds on 3rd attempt.
        for _ in range(2):
            rl = client.call_tool("list_sources", {"parent": "notebooks/nb-002"})
            assert rl["isError"] is True
            assert "RESOURCE_EXHAUSTED" in rl["content"][0]["text"]
        ok = client.call_tool("list_sources", {"parent": "notebooks/nb-002"})
        assert ok["isError"] is False
        assert len(ok["structuredContent"]["sources"]) == 1


def test_rate_limit_as_json_rpc_error_mode() -> None:
    expected_rpc_error = {
        "code": RATE_LIMIT_RPC_CODE,
        "message": RATE_LIMIT_RPC_MESSAGE,
        "data": RATE_LIMIT_RPC_DATA,
    }
    with _StdioClient(["--rate-limit-list-sources", "2", "--rate-limit-rpc-error"]) as client:
        for _ in range(2):
            resp = client.request(
                "tools/call",
                {"name": "list_sources", "arguments": {"parent": "notebooks/nb-002"}},
            )
            assert "result" not in resp
            assert resp["error"] == expected_rpc_error

        ok = client.call_tool("list_sources", {"parent": "notebooks/nb-002"})
        assert ok["isError"] is False
        assert len(ok["structuredContent"]["sources"]) == 1

    # Also verify in-process fixture field.
    server = FakeNotebookMcpServer(
        make_synthetic_fixture(
            notebook_count=2,
            rate_limit_calls={"list_notebooks": 1},
            rate_limit_as_rpc_error=True,
        )
    )
    first = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "list_notebooks", "arguments": {}},
        }
    )
    assert first is not None
    assert first["error"] == expected_rpc_error

    second = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "list_notebooks", "arguments": {}},
        }
    )
    assert second is not None
    assert second["result"]["isError"] is False


def test_stderr_text_and_exit_code_simulation() -> None:
    marker = "synthetic-stderr-secret Synthetic Title\n"

    # --stderr-text + non-zero --exit-code writes stderr and exits immediately.
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "memfw_adapter_notebook_catalog.fake",
            "--stderr-text",
            marker,
            "--exit-code",
            "1",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_subprocess_env(),
        timeout=10,
    )
    assert proc.returncode == 1
    assert proc.stderr == marker
    assert proc.stdout == ""

    # --fail-on-startup exits immediately with default exit code 1.
    startup_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "memfw_adapter_notebook_catalog.fake",
            "--fail-on-startup",
            "--stderr-text",
            marker,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_subprocess_env(),
        timeout=10,
    )
    assert startup_proc.returncode == 1
    assert startup_proc.stderr == marker

    # --stderr-text with exit code 0 writes stderr and continues serving stdio normally.
    client_zero = _StdioClient(["--stderr-text", marker, "--exit-code", "0"])
    try:
        ping = client_zero.request("ping", {})
        assert ping["result"] == {}
    finally:
        rc, stderr_out = client_zero.close_with_stderr()
    assert rc == 0
    assert stderr_out == marker

    # Non-zero --exit-code alone serves requests until EOF then returns that exit code.
    client_eof = _StdioClient(["--exit-code", "2"])
    try:
        ping = client_eof.request("ping", {})
        assert ping["result"] == {}
    finally:
        rc, stderr_out = client_eof.close_with_stderr()
    assert rc == 2
    assert stderr_out == ""

    # In-process serve(stdin, stdout, stderr) also honors stderr_text and exit_code.
    in_proc_server = FakeNotebookMcpServer(
        make_synthetic_fixture(notebook_count=1, stderr_text=marker, exit_code=3)
    )
    err_buf = io.StringIO()
    out_buf = io.StringIO()
    assert in_proc_server.serve(io.StringIO(""), out_buf, err_buf) == 3
    assert err_buf.getvalue() == marker
    assert out_buf.getvalue() == ""


@pytest.mark.parametrize(
    "mode",
    ["missing_notebooks", "missing_name", "missing_sources", "loop_token"],
)
def test_bad_schema_modes(mode: str) -> None:
    with _StdioClient(["--bad-schema", mode]) as client:
        if mode == "missing_notebooks":
            res = client.call_tool("list_notebooks", {})
            assert res["isError"] is False
            assert "notebooks" not in res["structuredContent"]
        elif mode == "missing_name":
            res = client.call_tool("list_notebooks", {})
            assert res["isError"] is False
            first_nb = res["structuredContent"]["notebooks"][0]
            assert "name" not in first_nb
        elif mode == "missing_sources":
            res = client.call_tool("list_sources", {"parent": "notebooks/nb-002"})
            assert res["isError"] is False
            assert "sources" not in res["structuredContent"]
        elif mode == "loop_token":
            page1 = client.call_tool("list_notebooks", {})
            tok1 = page1["structuredContent"]["nextPageToken"]
            page2 = client.call_tool("list_notebooks", {"pageToken": tok1})
            tok2 = page2["structuredContent"]["nextPageToken"]
            assert tok1 == tok2


def test_fixture_validation_and_delay_seconds() -> None:
    with pytest.raises(ValueError):
        FakeFixture.from_mapping({"notebook_page_size": 0})
    with pytest.raises(ValueError):
        FakeFixture.from_mapping({"source_page_size": True})
    with pytest.raises(ValueError):
        FakeFixture.from_mapping({"bad_schema_mode": "unknown_mode"})
    with pytest.raises(ValueError):
        FakeFixture.from_mapping({"delay_seconds": -0.1})
    with pytest.raises(ValueError):
        FakeFixture.from_mapping({"delay_seconds": float("nan")})
    with pytest.raises(ValueError):
        FakeFixture.from_mapping({"delay_seconds": float("inf")})
    with pytest.raises(ValueError):
        FakeFixture.from_mapping({"delay_seconds": float("-inf")})
    with pytest.raises(ValueError):
        make_synthetic_fixture(delay_seconds=float("nan"))
    with pytest.raises(ValueError):
        make_synthetic_fixture(delay_seconds=float("inf"))
    with pytest.raises(ValueError):
        FakeFixture.from_mapping({"rate_limit_as_rpc_error": "yes"})
    with pytest.raises(ValueError):
        FakeFixture.from_mapping({"stderr_text": 123})
    with pytest.raises(ValueError):
        FakeFixture.from_mapping({"exit_code": -1})
    with pytest.raises(ValueError):
        FakeFixture.from_mapping({"exit_code": True})

    server = FakeNotebookMcpServer(make_synthetic_fixture(notebook_count=1, delay_seconds=0.02))
    start = time.monotonic()
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "list_notebooks", "arguments": {}},
        }
    )
    elapsed = time.monotonic() - start
    assert resp is not None
    assert resp["result"]["isError"] is False
    assert elapsed >= 0.015


def test_cli_page_size_overrides() -> None:
    with _StdioClient(["--notebook-page-size", "2", "--source-page-size", "1"]) as client:
        page1 = client.call_tool("list_notebooks", {})
        assert len(page1["structuredContent"]["notebooks"]) == 2
        assert page1["structuredContent"]["nextPageToken"] == "2"

        src_page1 = client.call_tool("list_sources", {"parent": "notebooks/nb-004"})
        assert len(src_page1["structuredContent"]["sources"]) == 1
        assert src_page1["structuredContent"]["nextPageToken"] == "1"


def test_sync_smoke_against_fake_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_mod = pytest.importorskip("memfw_adapter_notebook_catalog.sync")

    # Ensure child python -m memfw_adapter_notebook_catalog.fake resolves from source tree.
    monkeypatch.setenv("PYTHONPATH", _subprocess_env()["PYTHONPATH"])

    fixture_path = tmp_path / "fixture.json"
    call_log_path = tmp_path / "call-log.jsonl"
    snapshot_dir = tmp_path / "snapshot"

    fixture_data = make_synthetic_fixture(
        notebook_count=7,
        notebook_page_size=3,
        source_page_size=2,
        advertise_write_tools=True,
    )
    fixture_path.write_text(json.dumps(fixture_data), encoding="utf-8")
    expected_sources = sum(len(nb["sources"]) for nb in fixture_data["notebooks"])

    server_cmd = [
        sys.executable,
        "-m",
        "memfw_adapter_notebook_catalog.fake",
        "--fixture",
        str(fixture_path),
        "--call-log",
        str(call_log_path),
    ]

    run_sync = getattr(sync_mod, "run_sync", None)
    if callable(run_sync):
        params = inspect.signature(run_sync).parameters
        if "snapshot_dir" in params and "server_command" in params:
            outcome = run_sync(snapshot_dir=snapshot_dir, server_command=server_cmd)
            if isinstance(outcome, int):
                assert outcome == 0
        else:
            rc = sync_mod.main(
                ["--snapshot-dir", str(snapshot_dir), "--server-command", *server_cmd]
            )
            assert rc == 0
    else:
        rc = sync_mod.main(
            ["--snapshot-dir", str(snapshot_dir), "--server-command", *server_cmd]
        )
        assert rc == 0

    meta = json.loads((snapshot_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["schema_version"] == 1
    assert meta["notebook_count"] == 7
    assert meta["source_count"] == expected_sources
    assert meta["truncated"] is False

    entries = [json.loads(line) for line in call_log_path.read_text(encoding="utf-8").splitlines()]
    methods = {entry["method"] for entry in entries}
    assert methods <= {
        "initialize",
        "notifications/initialized",
        "tools/list",
        "ping",
        "list_notebooks",
        "list_sources",
    }
    assert not (methods & set(WRITE_TOOL_NAMES))

    nb_calls = [entry for entry in entries if entry["method"] == "list_notebooks"]
    src_calls = [entry for entry in entries if entry["method"] == "list_sources"]
    assert len(nb_calls) >= 3
    assert len(src_calls) >= 7
    for entry in [*nb_calls, *src_calls]:
        page_size = entry["arguments"].get("pageSize")
        assert isinstance(page_size, int) and not isinstance(page_size, bool)
        assert 1 <= page_size <= MAX_PAGE_SIZE
    for entry in src_calls:
        parent = entry["arguments"].get("parent")
        assert isinstance(parent, str) and parent.startswith("notebooks/")

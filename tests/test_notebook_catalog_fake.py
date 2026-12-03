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
    PROTOCOL_VERSION,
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

    def close(self) -> int:
        if self._proc.stdin is not None and not self._proc.stdin.closed:
            self._proc.stdin.close()
        rc = self._proc.wait(timeout=10)
        if self._proc.stdout is not None:
            self._proc.stdout.close()
        if self._proc.stderr is not None:
            self._proc.stderr.close()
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
        args: dict[str, Any] = {} if page_token is None else {"pageToken": page_token}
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
        src_args: dict[str, Any] = {"notebook": "notebooks/nb-005"}
        if src_token is not None:
            src_args["page_token"] = src_token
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
            args = {} if token is None else {"pageToken": token}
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
            s_args: dict[str, Any] = {"notebook": "notebooks/nb-004"}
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


def test_tools_list_with_and_without_advertise_write_tools() -> None:
    with _StdioClient() as client:
        listed = client.request("tools/list", {})
        names = [tool["name"] for tool in listed["result"]["tools"]]
        assert names == list(READ_TOOL_NAMES)

    with _StdioClient(["--advertise-write-tools"]) as client:
        listed = client.request("tools/list", {})
        names = [tool["name"] for tool in listed["result"]["tools"]]
        assert names == [*READ_TOOL_NAMES, *WRITE_TOOL_NAMES]

        # Calling an advertised write tool still returns isError: True.
        for write_tool in WRITE_TOOL_NAMES:
            res = client.call_tool(write_tool, {"displayName": "Synthetic Write"})
            assert res["isError"] is True
            assert res["content"][0]["text"] == "write_not_allowed"


def test_fail_list_sources_on_and_custom_error_message() -> None:
    custom_msg = "SYNTHETIC_FAILURE_TOKEN_42 synthetic-secret-title"
    with _StdioClient(
        ["--fail-list-sources-on", "2", "--fail-error-message", custom_msg]
    ) as client:
        first = client.call_tool("list_sources", {"notebook": "notebooks/nb-001"})
        assert first["isError"] is False

        second = client.call_tool("list_sources", {"notebook": "notebooks/nb-002"})
        assert second["isError"] is True
        assert second["content"][0]["text"] == custom_msg

        third = client.call_tool("list_sources", {"notebook": "notebooks/nb-003"})
        assert third["isError"] is False


def test_rate_limit_injection_twice_then_succeeds() -> None:
    with _StdioClient(["--rate-limit-list-sources", "2"]) as client:
        first = client.call_tool("list_sources", {"notebook": "notebooks/nb-002"})
        assert first["isError"] is True
        assert "RESOURCE_EXHAUSTED" in first["content"][0]["text"]
        assert "429" in first["content"][0]["text"]

        second = client.call_tool("list_sources", {"notebook": "notebooks/nb-002"})
        assert second["isError"] is True
        assert "RESOURCE_EXHAUSTED" in second["content"][0]["text"]

        third = client.call_tool("list_sources", {"notebook": "notebooks/nb-002"})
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
        src_call_1 = client.call_tool("list_sources", {"notebook": "notebooks/nb-001"})
        assert src_call_1["isError"] is False

        # Logical call 2 fails twice with 429, then succeeds on 3rd attempt.
        for _ in range(2):
            rl = client.call_tool("list_sources", {"notebook": "notebooks/nb-002"})
            assert rl["isError"] is True
            assert "RESOURCE_EXHAUSTED" in rl["content"][0]["text"]
        ok = client.call_tool("list_sources", {"notebook": "notebooks/nb-002"})
        assert ok["isError"] is False
        assert len(ok["structuredContent"]["sources"]) == 1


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
            res = client.call_tool("list_sources", {"notebook": "notebooks/nb-002"})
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

        src_page1 = client.call_tool("list_sources", {"notebook": "notebooks/nb-004"})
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
    assert methods <= {"initialize", "notifications/initialized", "list_notebooks", "list_sources"}
    assert not (methods & set(WRITE_TOOL_NAMES))

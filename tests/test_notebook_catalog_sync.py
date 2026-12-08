"""Unit and end-to-end tests for notebook catalog sync (D3 / N1).

Uses a self-contained inline fake MCP stdio server written into ``tmp_path`` so
these tests run standalone without external fixtures or real network access.
All fixtures, titles, tokens, and identifiers are strictly synthetic.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import memfw_adapter_notebook_catalog.snapshot as snapshot_mod
import memfw_adapter_notebook_catalog.sync as sync_mod
import pytest
from memfw_adapter_notebook_catalog.mcp_client import (
    ALLOWED_READ_TOOLS,
    McpStdioClient,
    McpSyncError,
    _is_rate_limit_signal,
)
from memfw_adapter_notebook_catalog.snapshot import (
    LOCK_FILENAME,
    META_FILENAME,
    SCHEMA_VERSION,
    NotebookRecord,
    SnapshotError,
    SnapshotMeta,
    SourceRecord,
    acquire_sync_lock,
    ensure_snapshot_dir,
    load_snapshot,
    parse_iso_utc,
    read_snapshot_meta,
    write_snapshot_atomic,
)
from memfw_adapter_notebook_catalog.sync import (
    EXIT_BAD_ARGS,
    EXIT_ERROR,
    EXIT_NO_SNAPSHOT,
    EXIT_OK,
    EXIT_TEMPFAIL,
    RateLimiter,
    _has_top_level_json_flag,
    format_status,
    main,
    parse_argv,
    run_sync,
)

FAKE_SERVER_SOURCE = """\
import json
import sys
import time
from pathlib import Path

config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
log_path = Path(sys.argv[2])
tool_counts = {}
source_counts_by_nb = {}


def record(entry):
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\\n")


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()


def valid_page_size(args):
    ps = args.get("pageSize")
    return isinstance(ps, int) and not isinstance(ps, bool) and 1 <= ps <= 100


def valid_parent(parent):
    return isinstance(parent, str) and parent.startswith("notebooks/") and len(parent) > 10


for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        record({"method": "initialize"})
        marker = config.get("ready_marker")
        if marker:
            Path(marker).write_text("ready", encoding="utf-8")
        delay = float(config.get("init_delay", 0.0))
        if delay > 0:
            time.sleep(delay)
        send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "synthetic-mcp", "version": "0.1.0"},
                },
            }
        )
        continue

    if method == "notifications/initialized":
        record({"method": "notifications/initialized"})
        continue

    if method == "tools/list":
        record({"method": "tools/list"})
        tools = [
            {"name": "list_notebooks"},
            {"name": "list_sources"},
            {"name": "get_notebook"},
            {"name": "get_source"},
            {"name": "create_notebook"},
            {"name": "create_source"},
            {"name": "update_notebook"},
        ]
        send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}})
        continue

    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        tool_counts[name] = tool_counts.get(name, 0) + 1
        call_no = tool_counts[name]
        record({"method": "tools/call", "tool": name, "arguments": args, "call_no": call_no})

        if config.get("ping_before_first_tool") and call_no == 1 and name == "list_notebooks":
            send({"jsonrpc": "2.0", "id": "srv-ping-1", "method": "ping", "params": {}})

        if name == "list_notebooks":
            if config.get("emit_stderr_secret"):
                sys.stderr.write(config["emit_stderr_secret"] + "\\n")
                sys.stderr.flush()
            if config.get("crash_after_stderr_exit") is not None:
                sys.exit(int(config["crash_after_stderr_exit"]))
            if not valid_page_size(args):
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": "invalid pageSize"},
                    }
                )
                continue
            err = config.get("list_notebooks_error")
            if err:
                if err.get("jsonrpc"):
                    send({"jsonrpc": "2.0", "id": req_id, "error": err["jsonrpc"]})
                else:
                    send({"jsonrpc": "2.0", "id": req_id, "result": err["result"]})
                continue
            bad = config.get("bad_notebooks_result")
            if bad is not None:
                send({"jsonrpc": "2.0", "id": req_id, "result": bad})
                continue
            if config.get("infinite_empty_notebook_pages"):
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "structuredContent": {
                                "notebooks": [],
                                "nextPageToken": f"empty-page-{call_no}",
                            }
                        },
                    }
                )
                continue
            page_token = args.get("pageToken", "")
            pages = config.get("notebook_pages") or {}
            page = pages.get(page_token, {"notebooks": []})
            send({"jsonrpc": "2.0", "id": req_id, "result": {"structuredContent": page}})
            continue

        if name == "list_sources":
            if not valid_page_size(args) or not valid_parent(args.get("parent")):
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": "invalid parent or pageSize"},
                    }
                )
                continue

            fail_on = config.get("fail_list_sources_on")
            if fail_on is not None and call_no == fail_on:
                fail_text = config.get("fail_list_sources_text", "synthetic server error")
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "isError": True,
                            "content": [{"type": "text", "text": fail_text}],
                        },
                    }
                )
                continue

            rl_cfg = config.get("rate_limit_sources")
            if rl_cfg:
                target_nb = rl_cfg.get("notebook")
                nb_name = args.get("parent", "")
                if target_nb is None or nb_name == target_nb:
                    source_counts_by_nb[nb_name] = source_counts_by_nb.get(nb_name, 0) + 1
                    if source_counts_by_nb[nb_name] <= int(rl_cfg.get("times", 0)):
                        mode = rl_cfg.get("mode", "is_error")
                        if mode == "jsonrpc_data_429":
                            send(
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "error": {
                                        "code": -32000,
                                        "message": "upstream busy",
                                        "data": 429,
                                    },
                                }
                            )
                        elif mode == "jsonrpc_resource_exhausted":
                            send(
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "error": {
                                        "code": -32000,
                                        "message": "RESOURCE_EXHAUSTED: slow down",
                                    },
                                }
                            )
                        else:
                            send(
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "result": {
                                        "isError": True,
                                        "content": [
                                            {
                                                "type": "text",
                                                "text": "HTTP 429 RESOURCE_EXHAUSTED",
                                            }
                                        ],
                                    },
                                }
                            )
                        continue

            bad_src = config.get("bad_sources_result")
            if bad_src is not None:
                send({"jsonrpc": "2.0", "id": req_id, "result": bad_src})
                continue

            nb_name = args.get("parent", "")
            page_token = args.get("pageToken", "")
            src_pages = (config.get("source_pages") or {}).get(nb_name, {})
            page = src_pages.get(page_token, {"sources": []})
            send({"jsonrpc": "2.0", "id": req_id, "result": {"structuredContent": page}})
            continue

        send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": "unknown tool"},
            }
        )

if config.get("exit_code") is not None:
    sys.exit(int(config["exit_code"]))
"""


def _write_fake_server(
    tmp_path: Path, config: dict[str, Any], *, tag: str = "default"
) -> tuple[list[str], Path]:
    script = tmp_path / "fake_mcp_server.py"
    if not script.exists():
        script.write_text(FAKE_SERVER_SOURCE, encoding="utf-8")
    cfg_path = tmp_path / f"cfg_{tag}.json"
    log_path = tmp_path / f"log_{tag}.jsonl"
    cfg_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    if log_path.exists():
        log_path.unlink()
    return [sys.executable, str(script), str(cfg_path), str(log_path)], log_path


def _read_call_log(log_path: Path) -> list[dict[str, Any]]:
    if not log_path.exists():
        return []
    return [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _paged_fixture() -> dict[str, Any]:
    """Synthetic account: 3 notebook pages (7 notebooks total), 0-4 sources each."""
    return {
        "ping_before_first_tool": True,
        "notebook_pages": {
            "": {
                "notebooks": [
                    {
                        "name": "notebooks/nb-01",
                        "displayName": "Synthetic Botany Field Guide",
                        "createTime": "2026-01-01T00:00:00Z",
                    },
                    {
                        "name": "notebooks/nb-02",
                        "displayName": "Synthetic Ceramics Glaze Recipes",
                        "createTime": "2026-01-02T00:00:00Z",
                    },
                    {
                        "name": "notebooks/nb-03",
                        "displayName": "Synthetic Maritime Navigation",
                        "createTime": "2026-01-03T00:00:00Z",
                    },
                ],
                "nextPageToken": "nb-p2",
            },
            "nb-p2": {
                "notebooks": [
                    {
                        "name": "notebooks/nb-04",
                        "displayName": "Synthetic Acoustic Luthiery",
                        "createTime": "2026-01-04T00:00:00Z",
                    },
                    {
                        "name": "notebooks/nb-05",
                        "displayName": "Synthetic Alpine Weather Logs",
                        "createTime": "2026-01-05T00:00:00Z",
                    },
                ],
                "nextPageToken": "nb-p3",
            },
            "nb-p3": {
                "notebooks": [
                    {
                        "name": "notebooks/nb-06",
                        "displayName": "Synthetic Typography Grids",
                        "createTime": "2026-01-06T00:00:00Z",
                    },
                    {
                        "name": "notebooks/nb-07",
                        "displayName": "Synthetic Urban Cycling Routes",
                        "createTime": "2026-01-07T00:00:00Z",
                    },
                ],
            },
        },
        "source_pages": {
            "notebooks/nb-01": {"": {"sources": []}},
            "notebooks/nb-02": {
                "": {
                    "sources": [
                        {
                            "name": "notebooks/nb-02/sources/s1",
                            "displayName": "Ash Glaze Note",
                            "mimeType": "text/plain",
                            "state": "ACTIVE",
                            "createTime": "2026-01-02T01:00:00Z",
                        },
                        {
                            "name": "notebooks/nb-02/sources/s2",
                            "displayName": "Kiln Cone Chart",
                            "mimeType": "application/pdf",
                            "state": "ACTIVE",
                            "createTime": "2026-01-02T02:00:00Z",
                        },
                    ],
                    "nextPageToken": "src-p2",
                },
                "src-p2": {
                    "sources": [
                        {
                            "name": "notebooks/nb-02/sources/s3",
                            "displayName": "Celadon Reduction Notes",
                            "mimeType": "text/plain",
                            "state": "ACTIVE",
                            "createTime": "2026-01-02T03:00:00Z",
                        },
                        {
                            "name": "notebooks/nb-02/sources/s4",
                            "displayName": "Clay Shrinkage Table",
                            "mimeType": "text/csv",
                            "state": "ACTIVE",
                            "createTime": "2026-01-02T04:00:00Z",
                        },
                    ]
                },
            },
            "notebooks/nb-03": {
                "": {
                    "sources": [
                        {
                            "name": "notebooks/nb-03/sources/s1",
                            "displayName": "Sextant Sight Reduction",
                            "mimeType": "text/plain",
                            "state": "ACTIVE",
                            "createTime": "2026-01-03T01:00:00Z",
                        }
                    ]
                }
            },
            "notebooks/nb-04": {
                "": {
                    "sources": [
                        {
                            "name": "notebooks/nb-04/sources/s1",
                            "displayName": "Spruce Soundboard Bracing",
                            "mimeType": "text/plain",
                            "state": "ACTIVE",
                            "createTime": "2026-01-04T01:00:00Z",
                        },
                        {
                            "name": "notebooks/nb-04/sources/s2",
                            "displayName": "Bridge Pin Geometry",
                            "mimeType": "text/plain",
                            "state": "ACTIVE",
                            "createTime": "2026-01-04T02:00:00Z",
                        },
                    ]
                }
            },
            "notebooks/nb-05": {
                "": {
                    "sources": [
                        {
                            "name": "notebooks/nb-05/sources/s1",
                            "displayName": "Barometer Pressure Notes",
                            "mimeType": "text/plain",
                            "state": "ACTIVE",
                            "createTime": "2026-01-05T01:00:00Z",
                        },
                        {
                            "name": "notebooks/nb-05/sources/s2",
                            "displayName": "Ridge Wind Shear",
                            "mimeType": "text/plain",
                            "state": "ACTIVE",
                            "createTime": "2026-01-05T02:00:00Z",
                        },
                        {
                            "name": "notebooks/nb-05/sources/s3",
                            "displayName": "Snowpack Layer Guide",
                            "mimeType": "text/plain",
                            "state": "ACTIVE",
                            "createTime": "2026-01-05T03:00:00Z",
                        },
                    ]
                }
            },
            "notebooks/nb-06": {"": {"sources": []}},
            "notebooks/nb-07": {
                "": {
                    "sources": [
                        {
                            "name": "notebooks/nb-07/sources/s1",
                            "displayName": "Riverfront Path Map",
                            "mimeType": "text/plain",
                            "state": "ACTIVE",
                            "createTime": "2026-01-07T01:00:00Z",
                        }
                    ]
                }
            },
        },
    }


def _snapshot_bytes(snapshot_dir: Path) -> tuple[bytes, str, bytes]:
    meta_bytes = (snapshot_dir / META_FILENAME).read_bytes()
    meta = read_snapshot_meta(snapshot_dir)
    data_bytes = (snapshot_dir / meta.data_file).read_bytes()
    return meta_bytes, meta.data_file, data_bytes


def test_paged_sync_wire_contract_and_read_only_call_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snap_dir = tmp_path / "snapshot"
    cmd, log_path = _write_fake_server(tmp_path, _paged_fixture(), tag="paged")

    exit_code = main(["--snapshot-dir", str(snap_dir), "--server-command", *cmd])
    captured = capsys.readouterr()

    assert exit_code == EXIT_OK
    assert captured.err == ""
    summary = json.loads(captured.out)
    assert summary["ok"] is True
    assert summary["schema_version"] == SCHEMA_VERSION
    assert summary["notebook_count"] == 7
    assert summary["source_count"] == 11
    assert summary["truncated"] is False

    loaded = load_snapshot(snap_dir)
    assert len(loaded.notebooks) == 7
    nb2 = next(nb for nb in loaded.notebooks if nb.name == "notebooks/nb-02")
    assert [src.name for src in nb2.sources] == [
        "notebooks/nb-02/sources/s1",
        "notebooks/nb-02/sources/s2",
        "notebooks/nb-02/sources/s3",
        "notebooks/nb-02/sources/s4",
    ]

    entries = _read_call_log(log_path)
    seen_ops = {
        entry["tool"] if entry["method"] == "tools/call" else entry["method"] for entry in entries
    }
    assert seen_ops == {"initialize", "notifications/initialized", "list_notebooks", "list_sources"}

    nb_calls = [e for e in entries if e.get("tool") == "list_notebooks"]
    assert len(nb_calls) == 3
    assert "pageToken" not in nb_calls[0]["arguments"]
    assert nb_calls[1]["arguments"]["pageToken"] == "nb-p2"
    assert nb_calls[2]["arguments"]["pageToken"] == "nb-p3"
    for call in nb_calls:
        ps = call["arguments"]["pageSize"]
        assert isinstance(ps, int) and 1 <= ps <= 100

    src_calls = [e for e in entries if e.get("tool") == "list_sources"]
    assert len(src_calls) == 8
    for call in src_calls:
        args = call["arguments"]
        assert args["parent"].startswith("notebooks/")
        assert "notebook" not in args
        assert isinstance(args["pageSize"], int) and 1 <= args["pageSize"] <= 100
    nb2_src_calls = [c for c in src_calls if c["arguments"]["parent"] == "notebooks/nb-02"]
    assert len(nb2_src_calls) == 2
    assert "pageToken" not in nb2_src_calls[0]["arguments"]
    assert nb2_src_calls[1]["arguments"]["pageToken"] == "src-p2"


def test_optional_filter_forwarded_on_list_notebooks(tmp_path: Path) -> None:
    snap_dir = tmp_path / "snapshot"
    cmd, log_path = _write_fake_server(tmp_path, _paged_fixture(), tag="filter")

    meta = run_sync(snap_dir, cmd, filter="is_shared=false")
    assert meta.notebook_count == 7
    nb_calls = [e for e in _read_call_log(log_path) if e.get("tool") == "list_notebooks"]
    assert nb_calls and all(c["arguments"].get("filter") == "is_shared=false" for c in nb_calls)


def test_write_and_single_item_tools_never_called_and_forbidden_blocked(tmp_path: Path) -> None:
    assert ALLOWED_READ_TOOLS == frozenset({"list_notebooks", "list_sources"})
    snap_dir = tmp_path / "snapshot"
    cmd, log_path = _write_fake_server(tmp_path, _paged_fixture(), tag="readonly")

    run_sync(snap_dir, cmd)
    entries = _read_call_log(log_path)
    called_tools = {entry["tool"] for entry in entries if entry["method"] == "tools/call"}
    assert called_tools <= ALLOWED_READ_TOOLS
    forbidden_tools = (
        "get_notebook",
        "get_source",
        "create_notebook",
        "create_source",
        "update_notebook",
        "delete_source",
    )
    assert not (called_tools & set(forbidden_tools))

    cmd2, log_path2 = _write_fake_server(tmp_path, _paged_fixture(), tag="forbidden_direct")
    with McpStdioClient(cmd2, call_timeout=5.0) as client:
        client.initialize()
        for forbidden in forbidden_tools:
            with pytest.raises(McpSyncError) as exc_info:
                client.call_tool(forbidden, {"name": "notebooks/x"})
            assert exc_info.value.code == "forbidden_tool"
            assert str(exc_info.value) == "forbidden_tool"

    direct_tools = {
        entry["tool"] for entry in _read_call_log(log_path2) if entry["method"] == "tools/call"
    }
    assert direct_tools == set()


def test_mid_sync_failure_keeps_previous_snapshot_and_leaves_no_temp_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snap_dir = tmp_path / "snapshot"
    cmd1, _ = _write_fake_server(tmp_path, _paged_fixture(), tag="s1")
    assert main(["--snapshot-dir", str(snap_dir), "--server-command", *cmd1]) == EXIT_OK
    capsys.readouterr()

    before_meta, before_data_name, before_data = _snapshot_bytes(snap_dir)
    before_files = sorted(p.name for p in snap_dir.iterdir())

    failing_cfg = _paged_fixture()
    failing_cfg["fail_list_sources_on"] = 2
    cmd2, _ = _write_fake_server(tmp_path, failing_cfg, tag="s2_fail")

    exit_code = main(["--snapshot-dir", str(snap_dir), "--server-command", *cmd2])
    captured = capsys.readouterr()

    assert exit_code == EXIT_ERROR
    assert captured.err.strip() == "error: mcp_error"
    after_meta, after_data_name, after_data = _snapshot_bytes(snap_dir)
    assert after_meta == before_meta
    assert after_data_name == before_data_name
    assert after_data == before_data
    after_files = sorted(p.name for p in snap_dir.iterdir())
    assert after_files == before_files
    assert not [p for p in snap_dir.iterdir() if p.name.startswith(".tmp-")]


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize(
    "mutation",
    [
        {"bad_notebooks_result": {"structuredContent": {"items": []}}},
        {
            "bad_notebooks_result": {
                "structuredContent": {"notebooks": [{"displayName": "No Name"}]}
            }
        },
        {"bad_sources_result": {"structuredContent": {"sources": [{"displayName": "No Name"}]}}},
        {
            "notebook_pages": {
                "": {
                    "notebooks": [{"name": "notebooks/nb-loop", "displayName": "Loop"}],
                    "nextPageToken": "tok-1",
                },
                "tok-1": {
                    "notebooks": [{"name": "notebooks/nb-loop-2", "displayName": "Loop 2"}],
                    "nextPageToken": "tok-1",
                },
            }
        },
    ],
)
def test_unknown_response_shape_fails_closed_with_schema_mismatch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    mutation: dict[str, Any],
    as_json: bool,
) -> None:
    snap_dir = tmp_path / "snapshot"
    cmd1, _ = _write_fake_server(tmp_path, _paged_fixture(), tag="base")
    assert main(["--snapshot-dir", str(snap_dir), "--server-command", *cmd1]) == EXIT_OK
    capsys.readouterr()
    before_meta, before_data_name, before_data = _snapshot_bytes(snap_dir)

    bad_cfg = _paged_fixture()
    bad_cfg.update(mutation)
    cmd2, _ = _write_fake_server(tmp_path, bad_cfg, tag="bad_shape")

    argv = ["--snapshot-dir", str(snap_dir), "--server-command", *cmd2]
    if as_json:
        argv.insert(2, "--json")

    exit_code = main(argv)
    captured = capsys.readouterr()

    assert exit_code == EXIT_ERROR
    if as_json:
        assert captured.err == ""
        assert json.loads(captured.out) == {"ok": False, "reason": "schema_mismatch"}
    else:
        assert captured.out == ""
        assert "schema_mismatch" in captured.err
    assert _snapshot_bytes(snap_dir) == (before_meta, before_data_name, before_data)
    assert not [p for p in snap_dir.iterdir() if p.name.startswith(".tmp-")]


def test_json_error_output_for_bad_args_and_lock_busy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_bad = main(["--json", "--snapshot-dir", str(tmp_path)])
    cap_bad = capsys.readouterr()
    assert exit_bad == EXIT_BAD_ARGS
    assert cap_bad.err == ""
    assert json.loads(cap_bad.out) == {"ok": False, "reason": "bad_args"}

    snap_dir = tmp_path / "locked"
    cmd, log_path = _write_fake_server(tmp_path, _paged_fixture(), tag="locked_json")
    with acquire_sync_lock(snap_dir):
        exit_busy = main(["--snapshot-dir", str(snap_dir), "--json", "--server-command", *cmd])
        cap_busy = capsys.readouterr()

    assert exit_busy == EXIT_TEMPFAIL
    assert cap_busy.err == ""
    assert json.loads(cap_busy.out) == {"ok": False, "reason": "lock_busy"}
    assert not log_path.exists()


def test_concurrent_sync_exits_75_while_first_completes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snap_dir = tmp_path / "snapshot"
    marker = tmp_path / "sync1.ready"
    slow_cfg = _paged_fixture()
    slow_cfg["ready_marker"] = str(marker)
    slow_cfg["init_delay"] = 0.4
    cmd1, _ = _write_fake_server(tmp_path, slow_cfg, tag="slow1")
    cmd2, log2 = _write_fake_server(tmp_path, _paged_fixture(), tag="fast2")

    first_result: dict[str, Any] = {}

    def _run_first() -> None:
        first_result["meta"] = run_sync(snap_dir, cmd1)

    worker = threading.Thread(target=_run_first)
    worker.start()

    deadline = time.monotonic() + 5.0
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert marker.exists(), "first sync did not start holding the lock in time"

    exit_code_2 = main(["--snapshot-dir", str(snap_dir), "--server-command", *cmd2])
    captured = capsys.readouterr()

    worker.join(timeout=10.0)
    assert not worker.is_alive()

    assert exit_code_2 == EXIT_TEMPFAIL
    assert captured.err.strip() == "error: lock_busy"
    assert not log2.exists(), "second sync must fail on lock before starting MCP server"
    assert first_result["meta"].notebook_count == 7
    assert load_snapshot(snap_dir).meta.notebook_count == 7


def test_snapshot_file_modes_0700_and_0600_and_rejects_symlink(tmp_path: Path) -> None:
    snap_dir = tmp_path / "private_snap"
    cmd, _ = _write_fake_server(tmp_path, _paged_fixture(), tag="modes")

    old_umask = os.umask(0o000)
    try:
        run_sync(snap_dir, cmd)
    finally:
        os.umask(old_umask)

    assert stat.S_IMODE(os.lstat(snap_dir).st_mode) == 0o700
    files = list(snap_dir.iterdir())
    assert {META_FILENAME, LOCK_FILENAME} <= {p.name for p in files}
    for entry in files:
        assert stat.S_IMODE(os.lstat(entry).st_mode) == 0o600

    link_dir = tmp_path / "link_snap"
    link_dir.symlink_to(snap_dir)
    with pytest.raises(SnapshotError) as exc_info:
        with acquire_sync_lock(link_dir):
            pass
    assert exc_info.value.code == "symlink_forbidden"

    broken_link = tmp_path / "broken_snap"
    broken_link.symlink_to(tmp_path / "nonexistent_target")
    with pytest.raises(SnapshotError) as broken_exc:
        ensure_snapshot_dir(broken_link)
    assert broken_exc.value.code == "symlink_forbidden"


@pytest.mark.parametrize("mode", ["is_error", "jsonrpc_data_429", "jsonrpc_resource_exhausted"])
def test_rate_limit_retries_then_succeeds(tmp_path: Path, mode: str) -> None:
    snap_dir = tmp_path / f"snapshot_{mode}"
    cfg = _paged_fixture()
    cfg["rate_limit_sources"] = {"notebook": "notebooks/nb-03", "times": 2, "mode": mode}
    cmd, log_path = _write_fake_server(tmp_path, cfg, tag=f"rl_ok_{mode}")

    sleeps: list[float] = []
    meta = run_sync(
        snap_dir,
        cmd,
        backoff_base=0.01,
        sleep_fn=sleeps.append,
        jitter_fn=lambda: 1.0,
    )

    assert meta.notebook_count == 7
    assert len(sleeps) == 2
    assert sleeps[0] == pytest.approx(0.01)
    assert sleeps[1] == pytest.approx(0.02)

    entries = _read_call_log(log_path)
    nb3_calls = [
        entry
        for entry in entries
        if entry.get("tool") == "list_sources"
        and (entry.get("arguments") or {}).get("parent") == "notebooks/nb-03"
    ]
    assert len(nb3_calls) == 3


def test_rate_limit_detection_strict_spec_tokens_and_int_429() -> None:
    assert _is_rate_limit_signal({"code": -32000, "message": "err", "data": 429}) is True
    assert _is_rate_limit_signal({"code": -32000, "data": {"nested": [429]}}) is True
    assert _is_rate_limit_signal({"message": "resource_exhausted"}) is True
    assert _is_rate_limit_signal({"message": "RESOURCE_EXHAUSTED"}) is True
    assert _is_rate_limit_signal({"message": "HTTP 429"}) is True
    assert _is_rate_limit_signal({"message": "rate_limit exceeded"}) is False
    assert _is_rate_limit_signal({"message": "rate limit exceeded"}) is False
    assert _is_rate_limit_signal({"code": 500, "data": True}) is False


def test_non_spec_rate_limit_text_not_retried(tmp_path: Path) -> None:
    snap_dir = tmp_path / "snapshot_no_retry"
    cfg = _paged_fixture()
    cfg["fail_list_sources_on"] = 1
    cfg["fail_list_sources_text"] = "synthetic rate_limit without spec token"
    cmd, log_path = _write_fake_server(tmp_path, cfg, tag="rl_non_spec")

    sleeps: list[float] = []
    with pytest.raises(McpSyncError) as exc_info:
        run_sync(snap_dir, cmd, backoff_base=0.01, sleep_fn=sleeps.append)

    assert exc_info.value.code == "mcp_error"
    assert sleeps == []
    src_calls = [e for e in _read_call_log(log_path) if e.get("tool") == "list_sources"]
    assert len(src_calls) == 1


def test_rate_limit_exhausted_after_5_retries_preserves_snapshot(tmp_path: Path) -> None:
    snap_dir = tmp_path / "snapshot"
    cmd1, _ = _write_fake_server(tmp_path, _paged_fixture(), tag="rl_base")
    run_sync(snap_dir, cmd1)
    before = _snapshot_bytes(snap_dir)

    cfg = _paged_fixture()
    cfg["rate_limit_sources"] = {
        "notebook": "notebooks/nb-03",
        "times": 10,
        "mode": "jsonrpc_resource_exhausted",
    }
    cmd2, log_path = _write_fake_server(tmp_path, cfg, tag="rl_fail")

    sleeps: list[float] = []
    with pytest.raises(McpSyncError) as exc_info:
        run_sync(
            snap_dir,
            cmd2,
            backoff_base=0.01,
            sleep_fn=sleeps.append,
            jitter_fn=lambda: 1.0,
        )

    assert exc_info.value.code == "rate_limited"
    assert len(sleeps) == 5
    entries = _read_call_log(log_path)
    nb3_calls = [
        entry
        for entry in entries
        if entry.get("tool") == "list_sources"
        and (entry.get("arguments") or {}).get("parent") == "notebooks/nb-03"
    ]
    assert len(nb3_calls) == 6
    assert _snapshot_bytes(snap_dir) == before


def test_rate_limiter_sliding_window_with_fake_clock() -> None:
    now = [100.0]
    sleeps: list[float] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(3, window_seconds=60.0, clock_fn=fake_clock, sleep_fn=fake_sleep)
    timestamps: list[float] = []
    for _ in range(7):
        limiter.acquire()
        timestamps.append(now[0])
        now[0] += 1.0

    assert sleeps[0] == pytest.approx(57.0)
    for idx, ts in enumerate(timestamps):
        in_window = [t for t in timestamps[: idx + 1] if t > ts - 60.0]
        assert len(in_window) <= 3


def test_max_notebooks_cap_truncates_and_limits_source_fetches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snap_dir = tmp_path / "snapshot"
    notebooks = [
        {
            "name": f"notebooks/nb-{i:02d}",
            "displayName": f"Synthetic Notebook {i:02d}",
            "createTime": f"2026-01-{i:02d}T00:00:00Z",
        }
        for i in range(1, 13)
    ]
    cfg: dict[str, Any] = {
        "notebook_pages": {
            "": {"notebooks": notebooks[0:3], "nextPageToken": "p2"},
            "p2": {"notebooks": notebooks[3:6], "nextPageToken": "p3"},
            "p3": {"notebooks": notebooks[6:9], "nextPageToken": "p4"},
            "p4": {"notebooks": notebooks[9:12]},
        },
        "source_pages": {
            nb["name"]: {
                "": {
                    "sources": [
                        {
                            "name": f"{nb['name']}/sources/s1",
                            "displayName": f"Source for {nb['name']}",
                            "mimeType": "text/plain",
                            "state": "ACTIVE",
                        }
                    ]
                }
            }
            for nb in notebooks
        },
    }
    cmd, log_path = _write_fake_server(tmp_path, cfg, tag="cap")

    exit_code = main(
        [
            "--snapshot-dir",
            str(snap_dir),
            "--max-notebooks",
            "5",
            "--server-command",
            *cmd,
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == EXIT_OK
    summary = json.loads(captured.out)
    assert summary["notebook_count"] == 5
    assert summary["source_count"] == 5
    assert summary["truncated"] is True

    loaded = load_snapshot(snap_dir)
    assert len(loaded.notebooks) == 5
    assert loaded.meta.truncated is True
    entries = _read_call_log(log_path)
    nb_calls = [e for e in entries if e.get("tool") == "list_notebooks"]
    src_calls = [e for e in entries if e.get("tool") == "list_sources"]
    assert len(nb_calls) <= 2
    assert len(src_calls) == 5


def test_max_pages_per_list_cap_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap_dir = tmp_path / "snapshot_pages_cap"
    cmd, _ = _write_fake_server(
        tmp_path, {"infinite_empty_notebook_pages": True}, tag="infinite_pages"
    )
    monkeypatch.setattr(sync_mod, "MAX_PAGES_PER_LIST", 3)

    with pytest.raises(McpSyncError) as exc_info:
        run_sync(snap_dir, cmd)
    assert exc_info.value.code == "schema_mismatch"


def test_status_json_empty_and_after_sync(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snap_dir = tmp_path / "empty_snap"
    snap_dir.mkdir(mode=0o700)

    code_empty = main(["--snapshot-dir", str(snap_dir), "--status", "--json"])
    cap_empty = capsys.readouterr()
    assert code_empty == EXIT_NO_SNAPSHOT
    assert json.loads(cap_empty.out) == {"exists": False}

    cmd, _ = _write_fake_server(tmp_path, _paged_fixture(), tag="status")
    fixed_sync_time = datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC)
    run_sync(snap_dir, cmd, now_fn=lambda: fixed_sync_time)

    code_present, status_data = format_status(
        snap_dir, now_fn=lambda: fixed_sync_time + timedelta(hours=2, minutes=30)
    )
    assert code_present == EXIT_OK
    assert status_data == {
        "exists": True,
        "schema_version": SCHEMA_VERSION,
        "synced_at": "2026-05-01T12:00:00Z",
        "notebook_count": 7,
        "source_count": 11,
        "truncated": False,
        "age_hours": 2.5,
    }

    code_cli = main(["--snapshot-dir", str(snap_dir), "--status", "--json"])
    cap_cli = capsys.readouterr()
    assert code_cli == EXIT_OK
    cli_data = json.loads(cap_cli.out)
    assert cli_data["exists"] is True
    assert cli_data["schema_version"] == SCHEMA_VERSION
    assert cli_data["notebook_count"] == 7
    assert cli_data["source_count"] == 11
    assert cli_data["truncated"] is False
    assert isinstance(cli_data["age_hours"], float)
    assert cli_data["age_hours"] >= 0.0


def test_testing_clock_enabled_and_ignored_without_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snap_dir = tmp_path / "clock_snap"
    cmd, log_path = _write_fake_server(tmp_path, _paged_fixture(), tag="clock")

    monkeypatch.setenv("MEMFW_TESTING", "1")
    code = main(
        [
            "--snapshot-dir",
            str(snap_dir),
            "--now",
            "2026-01-01T00:00:00Z",
            "--server-command",
            *cmd,
        ]
    )
    out = json.loads(capsys.readouterr().out)
    assert code == EXIT_OK
    assert out["synced_at"] == "2026-01-01T00:00:00Z"

    status_code = main(
        [
            "--snapshot-dir",
            str(snap_dir),
            "--status",
            "--json",
            "--now",
            "2026-01-04T00:00:00Z",
        ]
    )
    status_out = json.loads(capsys.readouterr().out)
    assert status_code == EXIT_OK
    assert status_out["synced_at"] == "2026-01-01T00:00:00Z"
    assert status_out["age_hours"] == 72.0

    # Invalid --now when MEMFW_TESTING=1 fails closed with bad_args without starting server.
    cmd_bad, log_bad = _write_fake_server(tmp_path, _paged_fixture(), tag="clock_bad")
    bad_code = main(
        [
            "--snapshot-dir",
            str(snap_dir),
            "--json",
            "--now",
            "2026-01-01",
            "--server-command",
            *cmd_bad,
        ]
    )
    bad_out = json.loads(capsys.readouterr().out)
    assert bad_code == EXIT_BAD_ARGS
    assert bad_out == {"ok": False, "reason": "bad_args"}
    assert not log_bad.exists()

    # Without MEMFW_TESTING=1, --now is ignored and system UTC clock is recorded.
    monkeypatch.delenv("MEMFW_TESTING", raising=False)
    snap_dir2 = tmp_path / "clock_ungated"
    before = datetime.now(UTC)
    ungated_code = main(
        [
            "--snapshot-dir",
            str(snap_dir2),
            "--now",
            "2026-01-01T00:00:00Z",
            "--server-command",
            *cmd,
        ]
    )
    after = datetime.now(UTC)
    ungated_out = json.loads(capsys.readouterr().out)
    assert ungated_code == EXIT_OK
    assert ungated_out["synced_at"] != "2026-01-01T00:00:00Z"
    recorded = parse_iso_utc(ungated_out["synced_at"])
    assert before - timedelta(minutes=2) <= recorded <= after + timedelta(minutes=2)
    assert log_path.exists()


def test_errors_leak_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    snap_dir = tmp_path / "leak_snap"
    secret_tok = "SYNTH_TOKEN_ALPHA_9911"
    secret_title = "Synthetic Secret Notebook Title"
    stderr_payload = f"stderr {secret_tok} {secret_title}"
    cfg = {
        "emit_stderr_secret": stderr_payload,
        "list_notebooks_error": {
            "result": {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": f"upstream failed for {secret_title} with {secret_tok}",
                    }
                ],
            }
        },
    }
    cmd, _ = _write_fake_server(tmp_path, cfg, tag="leak")
    cmd_with_marker = [*cmd, "--extra-arg", "SYNTH_CMD_MARKER_4422"]

    exit_code = main(["--snapshot-dir", str(snap_dir), "--server-command", *cmd_with_marker])
    captured = capsys.readouterr()

    assert exit_code == EXIT_ERROR
    assert captured.out == ""
    err_lines = captured.err.splitlines()
    assert err_lines[0] == "error: mcp_error"
    summary_lines = [line for line in err_lines if line.startswith("server_stderr:")]
    assert len(summary_lines) == 1
    expected_bytes = len((stderr_payload + "\n").encode("utf-8"))
    assert summary_lines[0] == f"server_stderr: bytes={expected_bytes} exit_code=0"
    combined = captured.out + captured.err
    for forbidden in (secret_tok, secret_title, "SYNTH_CMD_MARKER_4422", str(snap_dir)):
        assert forbidden not in combined

    for written in snap_dir.rglob("*"):
        if written.is_file():
            content = written.read_text(encoding="utf-8", errors="ignore")
            assert secret_tok not in content
            assert secret_title not in content


def test_server_stderr_summary_byte_count_and_nonzero_exit_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snap_dir = tmp_path / "stderr_summary_snap"
    secret_tok = "SYNTH_SECRET_STDERR_7788"
    secret_title = "Synthetic Forbidden Title 7788"
    stderr_line = f"fatal {secret_tok} for {secret_title}"
    cfg = {
        "emit_stderr_secret": stderr_line,
        "crash_after_stderr_exit": 1,
    }
    cmd, _ = _write_fake_server(tmp_path, cfg, tag="stderr_exit1")

    exit_code = main(["--snapshot-dir", str(snap_dir), "--json", "--server-command", *cmd])
    captured = capsys.readouterr()

    assert exit_code == EXIT_ERROR
    assert json.loads(captured.out) == {"ok": False, "reason": "process_error"}
    combined = captured.out + captured.err
    assert secret_tok not in combined
    assert secret_title not in combined

    err_lines = captured.err.splitlines()
    assert len(err_lines) == 1
    expected_bytes = len((stderr_line + "\n").encode("utf-8"))
    assert err_lines[0] == f"server_stderr: bytes={expected_bytes} exit_code=1"


def test_write_snapshot_atomic_rejects_malicious_old_data_file(tmp_path: Path) -> None:
    for malicious in (META_FILENAME, LOCK_FILENAME, ".hidden.jsonl"):
        snap_dir = tmp_path / f"malicious_{malicious.replace('.', '_')}"
        ensure_snapshot_dir(snap_dir)
        lock_file = snap_dir / LOCK_FILENAME
        lock_file.write_text("", encoding="utf-8")
        os.chmod(lock_file, 0o600)

        meta_path = snap_dir / META_FILENAME
        meta_path.write_text(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "synced_at": "2026-01-01T00:00:00Z",
                    "notebook_count": 0,
                    "source_count": 0,
                    "truncated": False,
                    "data_file": malicious,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        os.chmod(meta_path, 0o600)

        with pytest.raises(SnapshotError) as exc_info:
            read_snapshot_meta(snap_dir)
        assert exc_info.value.code == "invalid_snapshot"

        new_meta = write_snapshot_atomic(
            snap_dir,
            [
                NotebookRecord(
                    name="notebooks/nb-safe",
                    display_name="Safe Notebook",
                    sources=(SourceRecord(name="notebooks/nb-safe/sources/s1"),),
                )
            ],
            synced_at="2026-01-02T00:00:00Z",
            truncated=False,
        )
        assert meta_path.exists()
        assert lock_file.exists()
        assert (snap_dir / new_meta.data_file).exists()
        loaded = load_snapshot(snap_dir)
        assert loaded.meta.notebook_count == 1
        assert loaded.meta.source_count == 1


def test_format_status_missing_data_file_and_load_source_count_and_rotation_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snap_dir = tmp_path / "integrity_snap"
    records = [
        NotebookRecord(
            name="notebooks/nb-1",
            display_name="Notebook One",
            sources=(
                SourceRecord(name="notebooks/nb-1/sources/s1", display_name="Source One"),
                SourceRecord(name="notebooks/nb-1/sources/s2", display_name="Source Two"),
            ),
        )
    ]
    meta1 = write_snapshot_atomic(
        snap_dir, records, synced_at="2026-02-01T00:00:00Z", truncated=False
    )

    # Simulate concurrent atomic rotation: first read sees stale meta pointing to unlinked file,
    # second read sees current valid meta and succeeds.
    stale_meta = SnapshotMeta(
        schema_version=SCHEMA_VERSION,
        synced_at=meta1.synced_at,
        notebook_count=meta1.notebook_count,
        source_count=meta1.source_count,
        truncated=meta1.truncated,
        data_file="catalog.rotated_away.jsonl",
    )
    real_read_meta = snapshot_mod.read_snapshot_meta
    calls = [0]

    def _rotating_read_meta(path: Path) -> SnapshotMeta:
        calls[0] += 1
        if calls[0] == 1:
            return stale_meta
        return real_read_meta(path)

    monkeypatch.setattr(snapshot_mod, "read_snapshot_meta", _rotating_read_meta)
    loaded = load_snapshot(snap_dir)
    assert calls[0] == 2
    assert loaded.meta.notebook_count == 1
    assert loaded.meta.source_count == 2
    monkeypatch.setattr(snapshot_mod, "read_snapshot_meta", real_read_meta)

    # Corrupt source_count mismatch fails closed in load_snapshot.
    meta_path = snap_dir / META_FILENAME
    meta_obj = json.loads(meta_path.read_text(encoding="utf-8"))
    meta_obj["source_count"] = 99
    meta_path.write_text(json.dumps(meta_obj) + "\n", encoding="utf-8")
    with pytest.raises(SnapshotError) as src_exc:
        load_snapshot(snap_dir)
    assert src_exc.value.code == "invalid_snapshot"

    # Restore source_count, then delete data_file: format_status must fail instead of exists: true.
    meta_obj["source_count"] = 2
    meta_path.write_text(json.dumps(meta_obj) + "\n", encoding="utf-8")
    (snap_dir / meta1.data_file).unlink()

    with pytest.raises(SnapshotError) as status_exc:
        format_status(snap_dir)
    assert status_exc.value.code == "invalid_snapshot"

    cli_code = main(["--snapshot-dir", str(snap_dir), "--status", "--json"])
    cli_cap = capsys.readouterr()
    assert cli_code == EXIT_ERROR
    assert json.loads(cli_cap.out) == {"ok": False, "reason": "invalid_snapshot"}


def test_parse_argv_variants_and_bad_args(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parsed1 = parse_argv(
        [
            "--snapshot-dir",
            str(tmp_path),
            "--server-command",
            "python3",
            "-m",
            "synthetic.srv",
            "--fixture",
            "demo.json",
            "--max-notebooks",
            "12",
        ]
    )
    assert parsed1.server_command == ("python3", "-m", "synthetic.srv", "--fixture", "demo.json")
    assert parsed1.max_notebooks == 12

    parsed2 = parse_argv(
        [
            "--snapshot-dir",
            str(tmp_path),
            "--server-command",
            "--",
            "python3",
            "srv.py",
            "--status",
            "--json",
        ]
    )
    assert parsed2.server_command == ("python3", "srv.py", "--status", "--json")
    assert parsed2.status is False

    parsed3 = parse_argv([f"--snapshot-dir={tmp_path}", "--server-command=python3 -m demo"])
    assert parsed3.server_command == ("python3", "-m", "demo")

    parsed4 = parse_argv(
        [
            f"--snapshot-dir={tmp_path}",
            "--server-command=python3",
            "srv.py",
            "--fixture",
            "demo.json",
            "--max-notebooks",
            "8",
            "--now=2026-01-01T00:00:00Z",
        ]
    )
    assert parsed4.server_command == ("python3", "srv.py", "--fixture", "demo.json")
    assert parsed4.max_notebooks == 8
    assert parsed4.cli_now == "2026-01-01T00:00:00Z"

    assert main(["--snapshot-dir", str(tmp_path)]) == EXIT_BAD_ARGS
    assert capsys.readouterr().err == "error: bad_args\n"


def test_format_status_succeeds_across_atomic_generation_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap_dir = tmp_path / "status_rot_snap"
    gen1_records = [
        NotebookRecord(
            name="notebooks/gen1",
            display_name="Synthetic Gen1",
            sources=(SourceRecord(name="notebooks/gen1/sources/s1", display_name="Gen1 Src1"),),
        )
    ]
    gen2_records = [
        NotebookRecord(
            name="notebooks/gen2-a",
            display_name="Synthetic Gen2 A",
            sources=(
                SourceRecord(name="notebooks/gen2-a/sources/s1", display_name="Gen2 Src1"),
                SourceRecord(name="notebooks/gen2-a/sources/s2", display_name="Gen2 Src2"),
            ),
        ),
        NotebookRecord(
            name="notebooks/gen2-b",
            display_name="Synthetic Gen2 B",
            sources=(SourceRecord(name="notebooks/gen2-b/sources/s1", display_name="Gen2 Src3"),),
        ),
    ]
    meta1 = write_snapshot_atomic(
        snap_dir, gen1_records, synced_at="2026-05-01T10:00:00Z", truncated=False
    )

    real_stat_key: Callable[[Path, SnapshotMeta], tuple[int, int, int, int, int, int]] = (
        snapshot_mod.snapshot_stat_key
    )
    stat_calls = 0

    def _rotating_stat_key(
        path: Path, meta: SnapshotMeta
    ) -> tuple[int, int, int, int, int, int]:
        nonlocal stat_calls
        stat_calls += 1
        if stat_calls == 1:
            assert meta == meta1
            meta2 = write_snapshot_atomic(
                snap_dir,
                gen2_records,
                synced_at="2026-05-01T12:00:00Z",
                truncated=True,
            )
            assert meta2.data_file != meta1.data_file
            assert not (snap_dir / meta1.data_file).exists()
        return real_stat_key(path, meta)

    monkeypatch.setattr(snapshot_mod, "snapshot_stat_key", _rotating_stat_key)

    code, payload = format_status(
        snap_dir, now_fn=lambda: datetime(2026, 5, 1, 14, 0, 0, tzinfo=UTC)
    )
    assert stat_calls == 2
    assert code == EXIT_OK
    assert payload == {
        "exists": True,
        "schema_version": SCHEMA_VERSION,
        "synced_at": "2026-05-01T12:00:00Z",
        "notebook_count": 2,
        "source_count": 3,
        "truncated": True,
        "age_hours": 2.0,
    }


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--json"], True),
        (["--status", "--json"], True),
        (["--snapshot-dir", "/tmp/snap", "--json"], True),
        (["--snapshot-dir=/tmp/snap", "--json"], True),
        (["--snapshot-dir", "--json"], False),
        (["--call-timeout", "--json"], False),
        (["--now", "--json"], False),
        (["--max-rpm", "--json"], False),
        (["--max-notebooks", "--json"], False),
        (["--json=true"], False),
        (["--server-command", "fake-mcp", "--json"], True),
        (["--server-command=fake-mcp", "--json"], True),
        (["--server-command", "--", "fake-mcp", "--json"], False),
        (["--", "--json"], False),
        (["--json", "--", "fake-mcp"], True),
        (["--server-command", "fake-mcp", "--snapshot-dir", "--json"], False),
        (["--unknown-flag", "--json"], True),
    ],
)
def test_has_top_level_json_flag_edge_cases(argv: list[str], expected: bool) -> None:
    assert _has_top_level_json_flag(argv) is expected


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--snapshot-dir", "/tmp/snap", "--status"], False),
        (["--snapshot-dir", "/tmp/snap", "--status", "--json"], True),
        (["--snapshot-dir=/tmp/snap", "--status", "--json"], True),
        (["--snapshot-dir", "--json", "--status"], False),
        (["--snapshot-dir", "/tmp/snap", "--server-command", "fake-mcp", "--json"], True),
        (["--snapshot-dir", "/tmp/snap", "--server-command=fake-mcp", "--json"], True),
        (
            ["--snapshot-dir", "/tmp/snap", "--server-command", "--", "fake-mcp", "--json"],
            False,
        ),
        (["--snapshot-dir", "/tmp/snap", "--", "fake-mcp", "--json"], False),
        (["--snapshot-dir", "/tmp/snap", "--json", "--", "fake-mcp"], True),
        (
            ["--snapshot-dir", "/tmp/snap", "--call-timeout", "5", "--status", "--json"],
            True,
        ),
        (
            ["--snapshot-dir", "/tmp/snap", "--max-rpm=10", "--max-notebooks=20", "--status"],
            False,
        ),
        (["--server-command", "fake-mcp", "--snapshot-dir", "--json"], False),
    ],
)
def test_has_top_level_json_flag_matches_parse_argv_parity(
    argv: list[str], expected: bool
) -> None:
    parsed = parse_argv(argv)
    assert parsed.as_json is expected
    assert _has_top_level_json_flag(argv) == parsed.as_json


@pytest.mark.parametrize(
    ("argv_template", "expect_json"),
    [
        (["--snapshot-dir", "--json", "--unknown-flag"], False),
        (["--call-timeout", "--json", "--snapshot-dir", "{snap}", "--status"], False),
        (["--server-command", "--", "fake", "--json", "--bad"], False),
        (["--", "fake", "--json"], False),
        (["--json", "--unknown-flag"], True),
        (["--json", "--", "fake-mcp"], True),
        (
            ["--snapshot-dir", "{snap}", "--server-command", "fake", "--json", "--unknown-flag"],
            True,
        ),
    ],
)
def test_main_error_envelope_matches_top_level_json_flag(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv_template: list[str],
    expect_json: bool,
) -> None:
    argv = [token.replace("{snap}", str(tmp_path)) for token in argv_template]
    assert _has_top_level_json_flag(argv) is expect_json

    exit_code = main(argv)
    captured = capsys.readouterr()

    assert exit_code == EXIT_BAD_ARGS
    if expect_json:
        assert captured.err == ""
        assert json.loads(captured.out) == {"ok": False, "reason": "bad_args"}
    else:
        assert captured.out == ""
        assert captured.err == "error: bad_args\n"


# r2 regressions (I1, I5, M2). Written to fail before the production fix.

_JSONL_SPLIT_CHARS = (
    "\u2028",
    "\u2029",
    "\u0085",
    "\r",
    "\x0b",
    "\x0c",
    "\x1c",
    "\x1d",
    "\x1e",
)


def _one_notebook_server(
    name: Any,
    *,
    display_name: str = "SyntheticMarker",
    source_title: str = "SourceMarker",
) -> dict[str, Any]:
    parent = name if isinstance(name, str) else "notebooks/unused"
    return {
        "notebook_pages": {
            "": {
                "notebooks": [
                    {
                        "name": name,
                        "displayName": display_name,
                        "createTime": "2026-01-01T00:00:00Z",
                    }
                ]
            }
        },
        "source_pages": {
            parent: {
                "": {
                    "sources": [
                        {
                            "name": f"{parent}/sources/s1",
                            "displayName": source_title,
                            "mimeType": "text/plain",
                            "state": "ACTIVE",
                        }
                    ]
                }
            }
        },
    }


@pytest.mark.parametrize("separator", _JSONL_SPLIT_CHARS)
def test_line_separator_titles_round_trip_sync_status_and_recall(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], separator: str
) -> None:
    """I1: legal Unicode in a title must survive sync, status, and recall."""

    from memfw_adapter_notebook_catalog.provider import factory

    from memfw.ports.types import RecallBudget

    snap_dir = tmp_path / "snapshot"
    title = f"SyntheticMarker{separator}"
    source_title = f"SyntheticMarker{separator}Src"
    cfg = _one_notebook_server(
        "notebooks/nb-uni", display_name=title, source_title=source_title
    )
    cmd, _log = _write_fake_server(tmp_path, cfg, tag=f"uni-{ord(separator):04x}")
    assert main(["--snapshot-dir", str(snap_dir), "--server-command", *cmd]) == EXIT_OK
    capsys.readouterr()

    status_code = main(["--snapshot-dir", str(snap_dir), "--status", "--json"])
    status_out = json.loads(capsys.readouterr().out)
    assert status_code == EXIT_OK
    assert status_out["exists"] is True

    loaded = load_snapshot(snap_dir)
    assert loaded.notebooks[0].display_name == title
    assert loaded.notebooks[0].sources[0].display_name == source_title

    provider = factory({"snapshot_dir": str(snap_dir), "privacy": "shared"})
    rows = provider.search_pointers(
        "SyntheticMarker",
        limit=5,
        budget=RecallBudget(timeout_seconds=1.0),
        tenant="",
        as_of=None,
    )
    assert len(rows) == 1
    assert rows[0]["title"] == title
    assert source_title in rows[0]["matched_sources"]


def test_unreadable_new_snapshot_keeps_previous_and_uses_schema_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """I1: a stand-in unreadable catalog must not replace S1 or leave temp files."""

    snap_dir = tmp_path / "snapshot"
    cmd1, _ = _write_fake_server(tmp_path, _one_notebook_server("notebooks/nb-s1"), tag="s1")
    assert main(["--snapshot-dir", str(snap_dir), "--server-command", *cmd1]) == EXIT_OK
    capsys.readouterr()
    before = _snapshot_bytes(snap_dir)
    names_before = sorted(p.name for p in snap_dir.iterdir())

    def _unreadable(_notebooks: object) -> bytes:
        return b"NOT-JSON\n"

    monkeypatch.setattr(snapshot_mod, "_serialize_notebooks", _unreadable)
    cmd2, _ = _write_fake_server(tmp_path, _one_notebook_server("notebooks/nb-s2"), tag="s2")
    exit_code = main(["--snapshot-dir", str(snap_dir), "--json", "--server-command", *cmd2])
    captured = capsys.readouterr()

    assert exit_code != EXIT_OK
    assert json.loads(captured.out) == {"ok": False, "reason": "schema_mismatch"}
    assert _snapshot_bytes(snap_dir) == before
    assert sorted(p.name for p in snap_dir.iterdir()) == names_before
    assert not [p for p in snap_dir.iterdir() if p.name.startswith(".tmp-")]


@pytest.mark.parametrize(
    "bad_name",
    ["bare-synthetic-id", "notebooks/", "notebooks/a/b", "notebooks/ a", 5],
)
def test_illegal_notebook_name_fails_before_list_sources(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bad_name: object
) -> None:
    """I5: notebooks/<id> is checked before any list_sources call; S1 stays."""

    snap_dir = tmp_path / "snapshot"
    cmd1, _ = _write_fake_server(tmp_path, _one_notebook_server("notebooks/nb-s1"), tag="good")
    assert main(["--snapshot-dir", str(snap_dir), "--server-command", *cmd1]) == EXIT_OK
    capsys.readouterr()
    before = _snapshot_bytes(snap_dir)

    cmd2, log_path = _write_fake_server(
        tmp_path, _one_notebook_server(bad_name), tag=f"bad-{type(bad_name).__name__}"
    )
    exit_code = main(["--snapshot-dir", str(snap_dir), "--json", "--server-command", *cmd2])
    captured = capsys.readouterr()

    assert exit_code != EXIT_OK
    assert json.loads(captured.out) == {"ok": False, "reason": "schema_mismatch"}
    calls = _read_call_log(log_path)
    assert not [entry for entry in calls if entry.get("tool") == "list_sources"]
    assert _snapshot_bytes(snap_dir) == before
    assert not [p for p in snap_dir.iterdir() if p.name.startswith(".tmp-")]


def test_empty_source_name_is_schema_mismatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """I5: a source name must be a non-empty string."""

    snap_dir = tmp_path / "snapshot"
    cfg = _one_notebook_server("notebooks/nb-src")
    cfg["source_pages"]["notebooks/nb-src"][""]["sources"][0]["name"] = ""
    cmd, _ = _write_fake_server(tmp_path, cfg, tag="empty-src")
    exit_code = main(["--snapshot-dir", str(snap_dir), "--json", "--server-command", *cmd])
    captured = capsys.readouterr()
    assert exit_code != EXIT_OK
    assert json.loads(captured.out) == {"ok": False, "reason": "schema_mismatch"}


def test_truncated_true_when_count_equals_cap_and_no_next_page(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """M2: reaching --max-notebooks marks truncated even without a next token."""

    snap_dir = tmp_path / "snapshot"
    cmd, _ = _write_fake_server(
        tmp_path, _one_notebook_server("notebooks/only-one"), tag="cap-eq"
    )
    exit_code = main(
        ["--snapshot-dir", str(snap_dir), "--max-notebooks", "1", "--server-command", *cmd]
    )
    summary = json.loads(capsys.readouterr().out)
    assert exit_code == EXIT_OK
    assert summary["truncated"] is True
    assert load_snapshot(snap_dir).meta.truncated is True


def test_truncated_false_when_count_is_under_cap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snap_dir = tmp_path / "snapshot"
    cmd, _ = _write_fake_server(
        tmp_path, _one_notebook_server("notebooks/only-one"), tag="cap-under"
    )
    exit_code = main(
        ["--snapshot-dir", str(snap_dir), "--max-notebooks", "2", "--server-command", *cmd]
    )
    summary = json.loads(capsys.readouterr().out)
    assert exit_code == EXIT_OK
    assert summary["truncated"] is False

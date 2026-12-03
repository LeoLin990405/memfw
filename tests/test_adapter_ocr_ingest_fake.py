"""End-to-end and unit tests for the loopback fake OCR MCP server (D6)."""

from __future__ import annotations

import io
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
MCP_STDIO_SRC = ROOT / "packages" / "memfw-mcp-stdio" / "src"
ADAPTER_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-ocr-ingest" / "src"
for _src in (MCP_STDIO_SRC, ADAPTER_SRC):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

from memfw_adapter_ocr_ingest.fake import (  # noqa: E402
    FAKE_SERVER_NAME,
    FAKE_SERVER_VERSION,
    PROTOCOL_VERSION,
    FakeOcrConfig,
    FakeOcrServer,
    load_config_from_args,
    read_call_log,
    server_command,
)
from memfw_mcp_stdio import (  # noqa: E402
    McpStdioConfig,
    McpStdioError,
    create_mcp_client,
)

SYNTHETIC_SECRET = "SYNTHETIC_SECRET_MARKER_DO_NOT_LEAK"
SYNTHETIC_BODY = "SYNTHETIC_BODY_MARKER_DO_NOT_LEAK"
SYNTHETIC_STDERR = "SYNTHETIC_STDERR_MARKER_DO_NOT_LEAK"

EXPECTED_TOOL_NAMES = {
    "pdf_info",
    "pdf_text",
    "ocr_pdf",
    "ocr_image",
    "ocr_submit",
    "ocr_job_status",
    "ocr_job_result",
}


def _child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    parts = [str(MCP_STDIO_SRC), str(ADAPTER_SRC)]
    existing = os.environ.get("PYTHONPATH")
    if existing:
        parts.append(existing)
    env = {"PYTHONPATH": os.pathsep.join(parts)}
    if extra:
        env.update(extra)
    return env


def _make_config(
    command: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    default_timeout: float = 10.0,
    total_timeout: float | None = 15.0,
) -> McpStdioConfig:
    return McpStdioConfig(
        command=tuple(command),
        env=_child_env(env),
        initialize_timeout=10.0,
        default_timeout=default_timeout,
        total_timeout=total_timeout,
    )


def test_text_pdf_mode_and_call_log(tmp_path: Path) -> None:
    log_path = tmp_path / "calls.jsonl"
    cmd = server_command(mode="text-pdf", call_log=log_path)

    with create_mcp_client(_make_config(cmd)) as client:
        assert client.server_name == FAKE_SERVER_NAME
        assert client.server_version == FAKE_SERVER_VERSION

        info = client.call_tool("pdf_info", {"path": str(tmp_path / "doc.pdf")})
        assert info.is_json is True
        assert info.payload["words_per_page"] >= 50
        assert info.payload["recommendation"] == "pdf_text"
        assert info.payload["pages"] == 3

        out_dir = tmp_path / "out_text"
        extracted = client.call_tool(
            "pdf_text", {"path": str(tmp_path / "doc.pdf"), "out_dir": str(out_dir)}
        )
        assert extracted.is_json is True
        body = Path(extracted.payload["text_path"]).read_text(encoding="utf-8")
        assert "## Page 1" in body
        assert "## Page 3" in body

    entries = read_call_log(log_path)
    methods = [entry["method"] for entry in entries]
    assert methods == ["initialize", "notifications/initialized", "tools/call", "tools/call"]
    assert entries[2]["tool"] == "pdf_info"
    assert entries[3]["tool"] == "pdf_text"
    assert entries[3]["arguments"]["path"] == str(tmp_path / "doc.pdf")


def test_text_pdf_custom_text_and_text_file(tmp_path: Path) -> None:
    custom_md = "# Synthetic Notes\n\nParagraph from text-file."
    text_file = tmp_path / "fixture.md"
    text_file.write_text(custom_md, encoding="utf-8")
    out_dir = tmp_path / "out"

    cmd_inline = server_command(mode="text-pdf", pages=5, text="Inline synthetic body")
    with create_mcp_client(_make_config(cmd_inline)) as client:
        info = client.call_tool("pdf_info", {"path": "sample.pdf"})
        assert info.payload["pages"] == 5
        extracted = client.call_tool("pdf_text", {"path": "sample.pdf", "out_dir": str(out_dir)})
        assert Path(extracted.payload["text_path"]).read_text(encoding="utf-8") == (
            "Inline synthetic body"
        )

    cmd_file = server_command(mode="text-pdf", text_file=text_file)
    with create_mcp_client(_make_config(cmd_file)) as client:
        extracted = client.call_tool("pdf_text", {"path": "sample.pdf", "out_dir": str(out_dir)})
        assert Path(extracted.payload["text_path"]).read_text(encoding="utf-8") == custom_md


def test_scanned_pdf_mode_engines(tmp_path: Path) -> None:
    out_dir = tmp_path / "ocr_out"
    cmd_default = server_command(mode="scanned-pdf")
    with create_mcp_client(_make_config(cmd_default)) as client:
        info = client.call_tool("pdf_info", {"path": str(tmp_path / "scan.pdf")})
        assert info.payload["words_per_page"] < 50
        assert info.payload["recommendation"] == "ocr_pdf"
        assert info.payload["pages"] == 10

        ocr = client.call_tool(
            "ocr_pdf", {"path": str(tmp_path / "scan.pdf"), "out_dir": str(out_dir)}
        )
        assert ocr.payload["engine"] == "paddle"
        assert "## Page 10" in Path(ocr.payload["output_file"]).read_text(encoding="utf-8")

    cmd_mineru = server_command(
        mode="scanned-pdf",
        pages=4,
        engine="mineru",
        text="Recognized by mineru",
    )
    with create_mcp_client(_make_config(cmd_mineru)) as client:
        info = client.call_tool("pdf_info", {"path": "scan.pdf"})
        assert info.payload["pages"] == 4
        assert info.payload["words_per_page"] < 50

        ocr = client.call_tool("ocr_pdf", {"path": "scan.pdf", "out_dir": str(out_dir)})
        assert ocr.payload["engine"] == "mineru"
        assert Path(ocr.payload["output_file"]).read_text(encoding="utf-8") == (
            "Recognized by mineru"
        )


def test_async_pdf_mode_done_failed_and_hang(tmp_path: Path) -> None:
    log_path = tmp_path / "async-calls.jsonl"
    out_dir = tmp_path / "async_out"
    cmd_done = server_command(
        mode="async-pdf",
        engine="mineru",
        running_polls=2,
        text="# Async Result\n\nCompleted text.",
        call_log=log_path,
    )
    with create_mcp_client(_make_config(cmd_done)) as client:
        info = client.call_tool("pdf_info", {"path": "big.pdf"})
        assert info.payload["words_per_page"] < 50
        assert info.payload["pages"] == 120

        submitted = client.call_tool("ocr_submit", {"path": "big.pdf", "out_dir": str(out_dir)})
        job_id = submitted.payload["job_id"]
        assert isinstance(job_id, str) and job_id

        st1 = client.call_tool("ocr_job_status", {"job_id": job_id})
        st2 = client.call_tool("ocr_job_status", {"job_id": job_id})
        st3 = client.call_tool("ocr_job_status", {"job_id": job_id})
        assert st1.payload["running"] is True
        assert st2.payload["running"] is True
        assert st3.payload["running"] is False

        res = client.call_tool("ocr_job_result", {"job_id": job_id, "max_chars": 200})
        assert res.payload["job_id"] == job_id
        assert Path(res.payload["output_file"]).read_text(encoding="utf-8") == (
            "# Async Result\n\nCompleted text."
        )

    logged_tools = [e["tool"] for e in read_call_log(log_path) if e["method"] == "tools/call"]
    assert logged_tools == [
        "pdf_info",
        "ocr_submit",
        "ocr_job_status",
        "ocr_job_status",
        "ocr_job_status",
        "ocr_job_result",
    ]

    cmd_failed = server_command(
        mode="async-pdf",
        running_polls=1,
        job_outcome="failed",
        error_text="synthetic_job_failure",
    )
    with create_mcp_client(_make_config(cmd_failed)) as client:
        job_id = client.call_tool("ocr_submit", {"path": "big.pdf"}).payload["job_id"]
        assert client.call_tool("ocr_job_status", {"job_id": job_id}).payload["running"] is True
        st_fail = client.call_tool("ocr_job_status", {"job_id": job_id})
        assert st_fail.payload["running"] is False
        res_fail = client.call_tool("ocr_job_result", {"job_id": job_id, "max_chars": 200})
        assert res_fail.payload["status"] == "no output yet"
        assert "output_file" not in res_fail.payload

    cmd_hang = server_command(mode="async-pdf", running_polls=1, job_outcome="hang")
    with create_mcp_client(_make_config(cmd_hang)) as client:
        job_id = client.call_tool("ocr_submit", {"path": "big.pdf"}).payload["job_id"]
        for _ in range(4):
            st = client.call_tool("ocr_job_status", {"job_id": job_id})
            assert st.payload["running"] is True


def test_image_mode() -> None:
    cmd = server_command(mode="image", text="Line A\n\nLine B", engine="paddle")
    with create_mcp_client(_make_config(cmd)) as client:
        res = client.call_tool("ocr_image", {"path": "photo.png", "lang": "en"})
        assert res.is_json is True
        assert res.payload["texts"] == ["Line A", "", "Line B"]
        assert len(res.payload["scores"]) == 3


def test_file_output_and_escape_output_modes(tmp_path: Path) -> None:
    ocr_out = tmp_path / "ocr_out"
    text_out = tmp_path / "text_out"
    async_out = tmp_path / "async_out"

    cmd_file = server_command(mode="file-output", text="# Written Markdown\n\nBody.")
    with create_mcp_client(_make_config(cmd_file)) as client:
        pdf_res = client.call_tool("ocr_pdf", {"path": "scan.pdf", "out_dir": str(ocr_out)})
        out_file = Path(pdf_res.payload["output_file"])
        assert out_file == ocr_out / "ocr.md"
        assert out_file.read_text(encoding="utf-8") == "# Written Markdown\n\nBody."

        txt_res = client.call_tool("pdf_text", {"path": "doc.pdf", "out_dir": str(text_out)})
        text_path = Path(txt_res.payload["text_path"])
        assert text_path == text_out / "text.txt"
        assert text_path.read_text(encoding="utf-8") == "# Written Markdown\n\nBody."

        job_id = client.call_tool(
            "ocr_submit", {"path": "big.pdf", "out_dir": str(async_out)}
        ).payload["job_id"]
        client.call_tool("ocr_job_status", {"job_id": job_id})
        client.call_tool("ocr_job_status", {"job_id": job_id})
        done_status = client.call_tool("ocr_job_status", {"job_id": job_id})
        assert done_status.payload["running"] is False

        job_res = client.call_tool("ocr_job_result", {"job_id": job_id, "max_chars": 200})
        assert Path(job_res.payload["output_file"]) == async_out / "ocr.md"
        assert Path(job_res.payload["output_file"]).read_text(encoding="utf-8") == (
            "# Written Markdown\n\nBody."
        )

    cmd_escape = server_command(mode="escape-output")
    with create_mcp_client(_make_config(cmd_escape)) as client:
        assert client.call_tool("ocr_pdf", {"path": "x.pdf"}).payload["output_file"] == "/etc/hosts"
        assert (
            client.call_tool("pdf_text", {"path": "x.pdf"}).payload["text_path"] == "/etc/hosts"
        )
        assert (
            client.call_tool("ocr_image", {"path": "x.png"}).payload["output_file"] == "/etc/hosts"
        )


def test_sse_and_structured_content_modes(tmp_path: Path) -> None:
    out_dir = tmp_path / "sse_out"
    cmd_sse = server_command(mode="text-pdf", sse=True, text="SSE payload text")
    with create_mcp_client(_make_config(cmd_sse)) as client:
        res = client.call_tool("pdf_text", {"path": "doc.pdf", "out_dir": str(out_dir)})
        assert res.is_json is True
        assert res.raw_text is not None
        assert Path(res.payload["text_path"]).read_text(encoding="utf-8") == "SSE payload text"

    cmd_structured = server_command(mode="scanned-pdf", structured=True, text="Structured OCR")
    with create_mcp_client(_make_config(cmd_structured)) as client:
        res = client.call_tool("ocr_pdf", {"path": "scan.pdf", "out_dir": str(out_dir)})
        assert res.is_json is True
        assert res.raw_text is None
        assert Path(res.payload["output_file"]).read_text(encoding="utf-8") == "Structured OCR"
        assert res.payload["engine"] == "paddle"

    cmd_both = server_command(mode="image", sse=True, structured=True, text="Both SSE + Structured")
    with create_mcp_client(_make_config(cmd_both)) as client:
        res = client.call_tool("ocr_image", {"path": "img.png"})
        assert res.is_json is True
        assert res.raw_text is None
        assert res.payload["texts"] == ["Both SSE + Structured"]


def test_error_and_rpc_error_modes_zero_leakage() -> None:
    secret_error = f"failure {SYNTHETIC_SECRET} {SYNTHETIC_BODY}"
    stderr_payload = f"trace {SYNTHETIC_STDERR} {SYNTHETIC_SECRET}"

    cmd_tool_err = server_command(
        mode="error",
        error_text=secret_error,
        stderr_text=stderr_payload,
    )
    with create_mcp_client(_make_config(cmd_tool_err)) as client:
        with pytest.raises(McpStdioError) as exc_info:
            client.call_tool("pdf_info", {"path": "doc.pdf"})
        err = exc_info.value
        assert err.code == "mcp_tool_error"
        assert str(err) == "mcp_tool_error"
        for marker in (SYNTHETIC_SECRET, SYNTHETIC_BODY, SYNTHETIC_STDERR):
            assert marker not in str(err)
            assert marker not in repr(err)

    cmd_rpc_err = server_command(
        mode="rpc-error",
        error_text=secret_error,
        stderr_text=stderr_payload,
    )
    with create_mcp_client(_make_config(cmd_rpc_err)) as client:
        with pytest.raises(McpStdioError) as exc_info:
            client.call_tool("ocr_pdf", {"path": "scan.pdf"})
        err = exc_info.value
        assert err.code == "mcp_error"
        assert str(err) == "mcp_error"
        for marker in (SYNTHETIC_SECRET, SYNTHETIC_BODY, SYNTHETIC_STDERR):
            assert marker not in str(err)
            assert marker not in repr(err)


def test_hang_mode_triggers_client_timeout(tmp_path: Path) -> None:
    log_path = tmp_path / "hang.jsonl"
    cmd = server_command(mode="hang", call_log=log_path)

    with create_mcp_client(
        _make_config(cmd, default_timeout=0.35, total_timeout=3.0)
    ) as client:
        with pytest.raises(McpStdioError) as exc_info:
            client.call_tool("ocr_pdf", {"path": "slow.pdf"}, timeout=0.35)
        assert exc_info.value.code == "mcp_timeout"

    entries = read_call_log(log_path)
    assert any(e.get("method") == "tools/call" and e.get("tool") == "ocr_pdf" for e in entries)


def test_scenario_file_overrides_and_cli_precedence(tmp_path: Path) -> None:
    scenario_path = tmp_path / "scenario.json"
    scenario_data: dict[str, Any] = {
        "mode": "scanned-pdf",
        "pages": 17,
        "has_text_layer": True,
        "engine": "mineru",
        "sse": True,
        "structured": True,
        "error_tool": "ocr_image",
        "error_text": f"tool fail {SYNTHETIC_SECRET}",
        "stderr_text": SYNTHETIC_STDERR,
        "responses": {
            "pdf_text": {"text": "From scenario override", "custom": 42},
            "ocr_job_status": {
                "sequence": [
                    {"job_id": "seq-1", "status": "running", "running": True},
                    {"job_id": "seq-1", "status": "done", "running": False},
                ]
            },
        },
    }
    scenario_path.write_text(json.dumps(scenario_data), encoding="utf-8")

    cmd = server_command(scenario_file=scenario_path)
    with create_mcp_client(_make_config(cmd)) as client:
        info = client.call_tool("pdf_info", {"path": "doc.pdf"})
        assert info.raw_text is None
        assert info.payload["pages"] == 17
        assert info.payload["words_per_page"] >= 50

        txt = client.call_tool("pdf_text", {"path": "doc.pdf"})
        assert txt.payload == {"text": "From scenario override", "custom": 42}

        st1 = client.call_tool("ocr_job_status", {"job_id": "seq-1"})
        st2 = client.call_tool("ocr_job_status", {"job_id": "seq-1"})
        assert st1.payload["status"] == "running"
        assert st2.payload["status"] == "done"

        with pytest.raises(McpStdioError) as exc_info:
            client.call_tool("ocr_image", {"path": "img.png"})
        assert exc_info.value.code == "mcp_tool_error"
        assert SYNTHETIC_SECRET not in str(exc_info.value)

    # CLI flags override scenario values and environment variables.
    cfg = load_config_from_args(
        ["--scenario-file", str(scenario_path), "--pages", "9", "--engine", "paddle"],
        env={
            "MEMFW_FAKE_OCR_MODE": "image",
            "MEMFW_FAKE_OCR_PAGES": "99",
            "MEMFW_FAKE_OCR_ENGINE": "mineru",
        },
    )
    assert cfg.mode == "scanned-pdf"  # scenario overrides env
    assert cfg.effective_pages == 9  # CLI overrides scenario and env
    assert cfg.engine == "paddle"  # CLI overrides scenario and env
    assert cfg.sse is True
    assert cfg.structured is True


def test_in_process_server_protocol_and_stderr() -> None:
    err_buf = io.StringIO()
    cfg = FakeOcrConfig(
        mode="error",
        error_text=SYNTHETIC_SECRET,
        stderr_text=SYNTHETIC_STDERR,
    )
    server = FakeOcrServer(cfg, stderr=err_buf)

    init_resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init_resp is not None
    assert init_resp["result"]["protocolVersion"] == PROTOCOL_VERSION
    assert init_resp["result"]["serverInfo"]["name"] == FAKE_SERVER_NAME
    assert init_resp["result"]["serverInfo"]["version"] == FAKE_SERVER_VERSION

    assert (
        server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    )

    list_resp = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert list_resp is not None
    tools = list_resp["result"]["tools"]
    assert {t["name"] for t in tools} == EXPECTED_TOOL_NAMES

    unknown_resp = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "no/such/method"})
    assert unknown_resp is not None
    assert unknown_resp["error"]["code"] == -32601

    err_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "pdf_info", "arguments": {"path": "x.pdf"}},
        }
    )
    assert err_resp is not None
    assert err_resp["result"]["isError"] is True
    assert err_resp["result"]["content"][0]["text"] == SYNTHETIC_SECRET
    assert SYNTHETIC_STDERR in err_buf.getvalue()


def test_end_to_end_cli_lifecycle_with_loopback_fake(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise add -> list -> reject -> re-add -> approve using the loopback fake."""

    from memfw_adapter_ocr_ingest.cli import main as cli_main

    # Ensure child subprocess `python -m memfw_adapter_ocr_ingest.fake` can import package.
    pythonpath_entries = [
        str(ROOT / "packages" / "memfw-mcp-stdio" / "src"),
        str(ROOT / "packages" / "adapters" / "memfw-adapter-ocr-ingest" / "src"),
    ]
    existing_pp = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(pythonpath_entries + ([existing_pp] if existing_pp else [])),
    )

    cdir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()
    sample = tmp_path / "chapter-01.pdf"
    sample.write_bytes(b"%PDF-1.4\n% synthetic chapter bytes\n")
    call_log = tmp_path / "calls.jsonl"
    body = "# Chapter One\n\n" + ("Synthetic OCR sentence for loopback verification. " * 20)
    cmd = server_command(mode="scanned-pdf", pages=2, text=body, call_log=call_log)

    # 1. add
    rc = cli_main(
        [
            "add",
            str(sample),
            "--candidates-dir",
            str(cdir),
            "--privacy",
            "shared",
            "--server-command",
            *cmd,
        ]
    )
    assert rc == 0
    added = json.loads(capsys.readouterr().out)
    cid = added["id"]
    assert added["status"] == "added"
    assert added["engine"] == "paddle"
    assert added["quality"] == "ok"
    assert [e["tool"] for e in read_call_log(call_log) if e.get("method") == "tools/call"] == [
        "pdf_info",
        "ocr_pdf",
    ]

    # 2. list --json (no body)
    assert cli_main(["list", "--candidates-dir", str(cdir), "--json"]) == 0
    out_list = capsys.readouterr().out
    listed = json.loads(out_list)
    assert len(listed) == 1 and listed[0]["id"] == cid
    assert "Synthetic OCR sentence" not in out_list

    # 3. reject -> moves to _trash and logs rejected
    assert cli_main(["reject", cid, "--candidates-dir", str(cdir)]) == 0
    rejected = json.loads(capsys.readouterr().out)
    assert rejected["status"] == "rejected"
    assert rejected["trash_dir"].startswith("_trash/")
    assert (cdir / rejected["trash_dir"] / "note.md").is_file()

    # 4. re-add after reject succeeds
    assert (
        cli_main(
            [
                "add",
                str(sample),
                "--candidates-dir",
                str(cdir),
                "--privacy",
                "shared",
                "--server-command",
                *cmd,
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "added"

    # 5. approve writes note and sidecar
    assert (
        cli_main(
            [
                "approve",
                cid,
                "--candidates-dir",
                str(cdir),
                "--notes-root",
                str(notes_root),
                "--vault",
                str(vault),
                "--dest",
                "books/sample",
            ]
        )
        == 0
    )
    approved = json.loads(capsys.readouterr().out)
    assert approved["status"] == "approved"
    assert (notes_root / approved["path"]).is_file()
    assert (vault / approved["sidecar"]).is_file()
    assert not (cdir / cid).exists()


def test_review_hardening_i1_to_i5_and_m1_to_m6(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression coverage for adversarial review findings I1-I5 and M1-M6."""

    from memfw_adapter_ocr_ingest import cli as ocr_cli
    from memfw_adapter_ocr_ingest.approve import approve_candidate
    from memfw_adapter_ocr_ingest.errors import CLOSED_REASON_CODES, OcrIngestError
    from memfw_mcp_stdio import ERROR_CODES, extract_tool_payload

    pythonpath_entries = [
        str(ROOT / "packages" / "memfw-mcp-stdio" / "src"),
        str(ROOT / "packages" / "adapters" / "memfw-adapter-ocr-ingest" / "src"),
    ]
    existing_pp = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(pythonpath_entries + ([existing_pp] if existing_pp else [])),
    )

    # I1: structuredContent string result + multi-block content preservation
    r_str = extract_tool_payload({"structuredContent": {"result": "# Heading\nBody"}})
    assert r_str.is_json is False
    assert r_str.payload == "# Heading\nBody"
    r_multi_key = extract_tool_payload(
        {"structuredContent": {"result": "ok", "engine": "mineru"}}
    )
    assert r_multi_key.is_json is True
    assert r_multi_key.payload == {"result": "ok", "engine": "mineru"}
    r_blocks = extract_tool_payload(
        {
            "content": [
                {"type": "text", "text": '{"a": 1}'},
                {"type": "text", "text": "second block"},
            ]
        }
    )
    assert r_blocks.is_json is False
    assert r_blocks.payload == '{"a": 1}\nsecond block'

    # I2: non-secret MEMFW_FAKE_OCR_* env vars pass through to child fake server
    cdir = tmp_path / "cands"
    call_log = tmp_path / "env_calls.jsonl"
    sample_pdf = tmp_path / "env-test.pdf"
    sample_pdf.write_bytes(b"%PDF-1.4\n% env test\n")
    monkeypatch.setenv("MEMFW_FAKE_OCR_MODE", "scanned-pdf")
    monkeypatch.setenv("MEMFW_FAKE_OCR_CALL_LOG", str(call_log))
    monkeypatch.setenv("MEMFW_FAKE_OCR_TEXT", "Scanned via env " * 25)
    rc_env = ocr_cli.main(
        [
            "add",
            str(sample_pdf),
            "--candidates-dir",
            str(cdir),
            "--server-command",
            sys.executable,
            "-m",
            "memfw_adapter_ocr_ingest.fake",
        ]
    )
    assert rc_env == 0
    env_added = json.loads(capsys.readouterr().out)
    assert env_added["engine"] == "paddle"
    assert [e["tool"] for e in read_call_log(call_log) if e.get("method") == "tools/call"] == [
        "pdf_info",
        "ocr_pdf",
    ]
    monkeypatch.delenv("MEMFW_FAKE_OCR_MODE")
    monkeypatch.delenv("MEMFW_FAKE_OCR_CALL_LOG")
    monkeypatch.delenv("MEMFW_FAKE_OCR_TEXT")

    # I3: unexpected exception in dispatch emits closed reason JSON without traceback
    def _boom(_ns: Any) -> int:
        raise RuntimeError("/secret/physical/path/leak")

    monkeypatch.setattr(ocr_cli, "_dispatch", _boom)
    rc_boom = ocr_cli.main(["list", "--candidates-dir", str(cdir)])
    captured_boom = capsys.readouterr()
    assert rc_boom == 1
    assert captured_boom.err == "error: internal_error\n"
    assert "/secret/physical/path/leak" not in captured_boom.err
    monkeypatch.undo()
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(pythonpath_entries + ([existing_pp] if existing_pp else [])),
    )

    # I4: empty/whitespace path args rejected (never coerced to Path("."))
    for bad_argv, expected_reason, expected_rc in (
        (["add", "doc.pdf", "--candidates-dir", ""], "invalid_config", 2),
        (["list", "--candidates-dir", "   "], "invalid_config", 2),
        (
            [
                "approve",
                "0123456789abcdef",
                "--candidates-dir",
                str(cdir),
                "--notes-root",
                "",
                "--vault",
                str(tmp_path),
                "--dest",
                "sub",
            ],
            "unsafe_dest",
            1,
        ),
        (
            [
                "approve",
                "0123456789abcdef",
                "--candidates-dir",
                str(cdir),
                "--notes-root",
                str(tmp_path),
                "--vault",
                "   ",
                "--dest",
                "sub",
            ],
            "unsafe_vault",
            1,
        ),
    ):
        rc_empty = ocr_cli.main(bad_argv)
        err_empty = capsys.readouterr().err
        assert rc_empty == expected_rc
        assert err_empty == f"error: {expected_reason}\n"

    # I5: fake.py --mode file-output works with ocr_image (uses TMPDIR fallback)
    img = tmp_path / "scan.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake-image-bytes")
    img_cmd = server_command(mode="file-output", text="Image file output body " * 20)
    rc_img = ocr_cli.main(
        [
            "add",
            str(img),
            "--candidates-dir",
            str(cdir),
            "--server-command",
            *img_cmd,
        ]
    )
    assert rc_img == 0
    img_added = json.loads(capsys.readouterr().out)
    assert img_added["engine"] == "image"

    # M1: second-precision UTC created_at (no microseconds) and no `ingest` key in candidate.json
    cand_meta = json.loads((cdir / img_added["id"] / "candidate.json").read_text(encoding="utf-8"))
    assert "." not in cand_meta["created_at"] and cand_meta["created_at"].endswith("Z")
    assert "ingest" not in cand_meta

    # M4: add --help documents --server-command
    help_text = ocr_cli.build_parser().format_help()
    assert "add" in help_text
    rc_help = ocr_cli.main(["add", "--help"])
    assert rc_help == 0
    assert "--server-command" in capsys.readouterr().out

    # M5: approve rejects malformed source_sha256 (non-64-hex) fail-closed
    bad_cid = "fedcba9876543210"
    bad_dir = cdir / bad_cid
    bad_dir.mkdir(mode=0o700)
    (bad_dir / "note.md").write_text(
        "---\n"
        "title: BadSha\n"
        "source_sha256: not-a-sha\n"
        "source_name: m.pdf\n"
        "engine: paddle\n"
        "pages: 1\n"
        "created_at: '2026-12-03T06:00:00Z'\n"
        "quality: ok\n"
        "privacy: local-private\n"
        "ingest: ocr-v1\n"
        "---\nbody\n",
        encoding="utf-8",
    )
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()
    with pytest.raises(OcrIngestError) as exc_m5:
        approve_candidate(
            bad_cid,
            candidates_dir=cdir,
            notes_root=notes_root,
            vault=vault,
            dest="sub",
        )
    assert exc_m5.value.code == "invalid_candidate"

    # M6: CLOSED_REASON_CODES includes all MCP error codes
    assert ERROR_CODES <= CLOSED_REASON_CODES

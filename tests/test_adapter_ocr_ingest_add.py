"""Self-contained tests for ``memfw-ocr-ingest add`` (D3)."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import stat
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
for _src in (
    REPO_ROOT / "packages" / "memfw-mcp-stdio" / "src",
    REPO_ROOT / "packages" / "adapters" / "memfw-adapter-ocr-ingest" / "src",
):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

from memfw_adapter_ocr_ingest import (  # noqa: E402
    CANDIDATE_DIR_MODE,
    CANDIDATE_FILE_MODE,
    append_ledger,
    main,
    parse_frontmatter,
)

INGEST_PY = (
    REPO_ROOT
    / "packages"
    / "adapters"
    / "memfw-adapter-ocr-ingest"
    / "src"
    / "memfw_adapter_ocr_ingest"
    / "ingest.py"
)

FORBIDDEN_JUDGMENT_NAMES = frozenset(
    {
        "classify_privacy",
        "normalize_privacy",
        "tag_privacy_class",
        "tags_privacy_class",
        "metadata_privacy",
        "privacy_level",
        "legacy_privacy",
        "vault_legacy_privacy",
        "forced_privacy",
        "privacy_value",
        "evaluate",
        "filter_decision",
        "_skip_reason",
        "is_change_event",
        "join_lifecycle",
        "_strict_lifecycle",
        "_visible",
        "_row_visible",
        "temporally_visible",
        "edge_visible",
        "visible_related",
        "_strongest_lifecycle",
        "_strictest_privacy",
        "load_lifecycle",
        "lifecycle_source_state",
    }
)

FORBIDDEN_NETWORK_MODULES = frozenset(
    {
        "socket",
        "ssl",
        "http",
        "urllib",
        "requests",
        "httpx",
        "aiohttp",
        "ftplib",
        "smtplib",
        "xmlrpc",
    }
)

EXACT_FRONTMATTER_KEYS = [
    "title",
    "source_sha256",
    "source_name",
    "engine",
    "pages",
    "created_at",
    "quality",
    "privacy",
    "ingest",
]

EXACT_CANDIDATE_JSON_KEYS = [
    "id",
    "source_sha256",
    "source_name",
    "title",
    "engine",
    "pages",
    "quality",
    "privacy",
    "created_at",
]

_FAKE_SERVER_SOURCE = textwrap.dedent(
    """\
    import json
    import os
    import sys
    import time
    from pathlib import Path

    scenario_path = Path(sys.argv[1])
    log_path = Path(sys.argv[2])
    scenario = json.loads(scenario_path.read_text(encoding="utf-8"))
    poll_index = 0
    last_out_dir = None

    def record(entry):
        entry = dict(entry)
        entry["ts"] = time.monotonic()
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\\n")

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    def make_tool_response(req_id, spec, arguments):
        if "delay" in spec:
            time.sleep(float(spec["delay"]))
        if "mutate_source" in spec:
            Path(arguments["path"]).write_bytes(spec["mutate_source"].encode("utf-8"))
        if "stderr_noise" in spec:
            sys.stderr.write(spec["stderr_noise"] + "\\n")
            sys.stderr.flush()

        if spec.get("rpc_error"):
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": spec.get("rpc_code", -32000),
                    "message": spec["rpc_error"],
                },
            })
            return

        if spec.get("tool_error"):
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": spec["tool_error"]}],
                },
            })
            return

        if "write_out_file" in spec:
            out_dir = Path(arguments.get("out_dir") or last_out_dir)
            rel = spec["write_out_file"]
            target = out_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(spec["file_content"], encoding="utf-8")
            key = spec.get("path_key", "output_file")
            payload = dict(spec.get("extra", {}))
            payload[key] = str(target)
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
            })
            return

        if "replace_out_dir_with_symlink" in spec:
            out_dir = Path(arguments["out_dir"])
            moved = out_dir.parent / (out_dir.name + "-moved")
            os.rename(out_dir, moved)
            os.symlink(spec["replace_out_dir_with_symlink"], out_dir)
            payload = {"output_file": str(out_dir / "ocr.md"), "engine": "paddle"}
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
            })
            return

        if "create_symlink_escape" in spec:
            out_dir = Path(arguments["out_dir"])
            link = out_dir / "escape.md"
            os.symlink(spec["create_symlink_escape"], link)
            payload = {"output_file": str(link), "engine": "paddle"}
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
            })
            return

        if "create_hardlink_escape" in spec:
            out_dir = Path(arguments["out_dir"])
            link = out_dir / "hardlink.md"
            os.link(spec["create_hardlink_escape"], link)
            payload = {"output_file": str(link), "engine": "paddle"}
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
            })
            return

        if "plain_text" in spec:
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": spec["plain_text"]}]},
            })
            return

        if "structured" in spec:
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"structuredContent": spec["structured"]},
            })
            return

        payload = spec.get("json", {})
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
        })

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}
        record({
            "method": method,
            "tool": params.get("name"),
            "arguments": params.get("arguments"),
        })

        if method == "initialize":
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "serverInfo": {"name": "fake-ocr", "version": "0.1.0"},
                },
            })
            continue

        if method == "notifications/initialized":
            continue

        if method == "tools/call":
            params = msg.get("params") or {}
            tool_name = params.get("name")
            arguments = params.get("arguments") or {}
            if "out_dir" in arguments:
                last_out_dir = arguments["out_dir"]
            if tool_name == "ocr_job_status" and "ocr_job_status_seq" in scenario:
                seq = scenario["ocr_job_status_seq"]
                idx = min(poll_index, len(seq) - 1)
                poll_index += 1
                spec = seq[idx]
            else:
                spec = scenario.get("tools", {}).get(tool_name, {"tool_error": "unknown tool"})
            make_tool_response(req_id, spec, arguments)
            continue

        if req_id is not None:
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": "method not found"},
            })
    """
)


def _setup_fake_server(
    tmp_path: Path,
    scenario: dict[str, Any],
    *,
    name: str = "fake_mcp_server.py",
) -> tuple[list[str], Path]:
    script = tmp_path / name
    script.write_text(_FAKE_SERVER_SOURCE, encoding="utf-8")
    scenario_file = tmp_path / f"{name}.scenario.json"
    scenario_file.write_text(json.dumps(scenario), encoding="utf-8")
    log_file = tmp_path / f"{name}.log.jsonl"
    cmd = [sys.executable, str(script), str(scenario_file), str(log_file)]
    return cmd, log_file


def _read_call_log(log_file: Path) -> list[dict[str, Any]]:
    if not log_file.exists():
        return []
    return [
        json.loads(line)
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _tool_names(log_file: Path) -> list[str]:
    return [
        entry["tool"]
        for entry in _read_call_log(log_file)
        if entry.get("method") == "tools/call"
    ]


def _method_names(log_file: Path) -> list[str]:
    return [entry["method"] for entry in _read_call_log(log_file)]


def _make_sample_file(tmp_path: Path, filename: str, content: bytes = b"%PDF-1.4 sample\n") -> Path:
    path = tmp_path / filename
    path.write_bytes(content)
    return path


def _sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().lower()


def _long_text(chars: int = 320) -> str:
    unit = "Sample extracted paragraph text for OCR verification. "
    return (unit * ((chars // len(unit)) + 2))[:chars]


def _assert_no_rooted_paths_in_mapping(meta: dict[str, Any]) -> None:
    for key, value in meta.items():
        if isinstance(value, str):
            assert not value.startswith("/"), f"metadata key {key!r} contains rooted path"


def test_ingest_module_static_guardrails() -> None:
    tree = ast.parse(INGEST_PY.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            assert node.name not in FORBIDDEN_JUDGMENT_NAMES
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in FORBIDDEN_NETWORK_MODULES
        if isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in FORBIDDEN_NETWORK_MODULES


def test_add_text_layer_pdf_calls_pdf_info_then_pdf_text_and_no_tools_list(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _make_sample_file(tmp_path, "lecture-notes.pdf", b"%PDF-1.4 text-layer\n")
    candidates = tmp_path / "candidates"
    body = "# Heading\n\n" + _long_text(520) + "\n"
    preview_canary = "SYNTH_PREVIEW_CANARY_NEVER_IN_CANDIDATE"
    cmd, log_file = _setup_fake_server(
        tmp_path,
        {
            "tools": {
                "pdf_info": {
                    "json": {
                        "path": str(source.resolve()),
                        "pages": 2,
                        "text_layer_words": 200,
                        "words_per_page": 100.0,
                        "recommendation": "pdf_text",
                        "preview": preview_canary,
                    }
                },
                "pdf_text": {
                    "write_out_file": "out.txt",
                    "file_content": body,
                    "path_key": "text_path",
                    "extra": {"words": 80, "preview": preview_canary},
                },
            }
        },
    )

    rc = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            "--server-command",
            *cmd,
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)

    expected_sha = _sha256_of(source)
    expected_id = expected_sha[:16]
    assert out == {
        "status": "added",
        "id": expected_id,
        "quality": "ok",
        "engine": "pdftotext",
        "pages": 2,
        "privacy": "local-private",
    }

    methods = _method_names(log_file)
    assert "tools/list" not in methods
    assert methods[:2] == ["initialize", "notifications/initialized"]
    assert _tool_names(log_file) == ["pdf_info", "pdf_text"]
    calls = [e for e in _read_call_log(log_file) if e.get("method") == "tools/call"]
    assert calls[0]["arguments"] == {"path": str(source.resolve())}
    assert calls[1]["arguments"]["path"] == str(source.resolve())

    cand_dir = candidates / expected_id
    note_path = cand_dir / "note.md"
    json_path = cand_dir / "candidate.json"
    assert cand_dir.is_dir()
    assert note_path.is_file()
    assert json_path.is_file()
    assert preview_canary not in note_path.read_text(encoding="utf-8")
    assert preview_canary not in json_path.read_text(encoding="utf-8")

    assert stat.S_IMODE(os.lstat(candidates).st_mode) == CANDIDATE_DIR_MODE
    assert stat.S_IMODE(os.lstat(cand_dir).st_mode) == CANDIDATE_DIR_MODE
    assert stat.S_IMODE(os.lstat(note_path).st_mode) == CANDIDATE_FILE_MODE
    assert stat.S_IMODE(os.lstat(json_path).st_mode) == CANDIDATE_FILE_MODE

    fm, parsed_body = parse_frontmatter(note_path.read_bytes())
    assert list(fm.keys()) == EXACT_FRONTMATTER_KEYS
    assert fm["title"] == "lecture-notes"
    assert fm["source_sha256"] == expected_sha
    assert fm["source_name"] == "lecture-notes.pdf"
    assert fm["engine"] == "pdftotext"
    assert fm["pages"] == 2
    assert fm["quality"] == "ok"
    assert fm["privacy"] == "local-private"
    assert fm["ingest"] == "ocr-v1"
    assert isinstance(fm["created_at"], str)
    assert len(fm["created_at"]) == 20 and fm["created_at"].endswith("Z")
    assert "." not in fm["created_at"]
    # M1: created_at MUST be a quoted string in raw YAML frontmatter
    raw_note_text = note_path.read_text(encoding="utf-8")
    assert f"created_at: '{fm['created_at']}'" in raw_note_text or (
        f'created_at: "{fm["created_at"]}"' in raw_note_text
    )
    assert parsed_body == body
    _assert_no_rooted_paths_in_mapping(fm)

    cand_meta = json.loads(json_path.read_text(encoding="utf-8"))
    assert list(cand_meta.keys()) == EXACT_CANDIDATE_JSON_KEYS
    assert "ingest" not in cand_meta
    assert cand_meta["id"] == expected_id
    assert "body" not in cand_meta
    assert body not in json_path.read_text(encoding="utf-8")
    _assert_no_rooted_paths_in_mapping(cand_meta)


@pytest.mark.parametrize(
    ("cli_engine", "server_engine", "expect_ok"),
    [
        ("paddle", "paddle", True),
        ("mineru", "mineru", True),
        ("paddle", None, False),
        ("paddle", "unexpected-engine", False),
    ],
)
def test_add_scanned_pdf_sync_path_and_strict_engine(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    cli_engine: str,
    server_engine: str | None,
    expect_ok: bool,
) -> None:
    source = _make_sample_file(tmp_path, "scanned-doc.pdf", b"%PDF-1.4 scanned\n")
    candidates = tmp_path / "candidates"
    body = _long_text(500)
    extra: dict[str, Any] = {"elapsed_sec": 0.1, "preview": "IGN_PREVIEW"}
    if server_engine is not None:
        extra["engine"] = server_engine

    cmd, log_file = _setup_fake_server(
        tmp_path,
        {
            "tools": {
                "pdf_info": {
                    "json": {"pages": 2, "words_per_page": 49.9, "recommendation": "ocr_pdf"}
                },
                "ocr_pdf": {
                    "write_out_file": "ocr.md",
                    "file_content": body,
                    "path_key": "output_file",
                    "extra": extra,
                },
            }
        },
    )

    rc = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            "--ocr-engine",
            cli_engine,
            "--ocr-lang",
            "ch",
            "--title",
            "Custom Title",
            "--privacy",
            "shared",
            "--server-command",
            *cmd,
        ]
    )
    captured = capsys.readouterr()
    calls = [e for e in _read_call_log(log_file) if e.get("method") == "tools/call"]
    assert [c["tool"] for c in calls] == ["pdf_info", "ocr_pdf"]
    ocr_args = calls[1]["arguments"]
    assert ocr_args["path"] == str(source.resolve())
    assert ocr_args["engine"] == cli_engine
    assert ocr_args["dpi"] == 200
    assert ocr_args["lang"] == "ch"
    assert "out_dir" in ocr_args
    assert "max_pages" not in ocr_args
    assert "timeout" not in ocr_args

    if not expect_ok:
        assert rc == 1
        assert captured.out == ""
        assert captured.err == "error: bad_tool_result tool=ocr_pdf\n"
        return

    assert rc == 0
    out = json.loads(captured.out)
    assert out["engine"] == server_engine
    assert out["privacy"] == "shared"
    assert out["quality"] == "ok"

    fm, parsed_body = parse_frontmatter((candidates / out["id"] / "note.md").read_bytes())
    assert list(fm.keys()) == EXACT_FRONTMATTER_KEYS
    assert fm["title"] == "Custom Title"
    assert fm["engine"] == server_engine
    assert fm["privacy"] == "shared"
    assert parsed_body == body


def test_add_long_scanned_pdf_async_polling_exact_three_polls(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _make_sample_file(tmp_path, "long-book.pdf", b"%PDF-1.4 long-scanned\n")
    candidates = tmp_path / "candidates"
    body = _long_text(30000)
    cmd, log_file = _setup_fake_server(
        tmp_path,
        {
            "tools": {
                "pdf_info": {
                    "json": {"pages": 120, "words_per_page": 0, "recommendation": "ocr_pdf"}
                },
                "ocr_submit": {
                    "delay": 0.25,
                    "json": {"job_id": "job-async-001", "pid": 12345},
                },
                "ocr_job_result": {
                    "write_out_file": "sub/result.md",
                    "file_content": body,
                    "path_key": "output_file",
                    "extra": {"job_id": "job-async-001", "chars": len(body), "preview": "IGNORED"},
                },
            },
            "ocr_job_status_seq": [
                {"json": {"job_id": "job-async-001", "running": True, "status": "failed"}},
                {"json": {"job_id": "job-async-001", "running": True}},
                {"json": {"job_id": "job-async-001", "running": False}},
            ],
        },
    )

    # Even with --job-timeout 0.5 and ocr_submit taking 0.25s, polling timer starts AFTER
    # ocr_submit returns, and poll interval >= 0.08s is respected.
    rc = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            "--ocr-engine",
            "mineru",
            "--ocr-lang",
            "en",
            "--async-pages",
            "50",
            "--poll-seconds",
            "0.08",
            "--job-timeout",
            "0.5",
            "--server-command",
            *cmd,
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "added"
    assert out["engine"] == "mineru"
    assert out["pages"] == 120
    assert out["quality"] == "ok"

    calls = [e for e in _read_call_log(log_file) if e.get("method") == "tools/call"]
    assert [c["tool"] for c in calls] == [
        "pdf_info",
        "ocr_submit",
        "ocr_job_status",
        "ocr_job_status",
        "ocr_job_status",
        "ocr_job_result",
    ]
    submit_args = calls[1]["arguments"]
    assert submit_args["path"] == str(source.resolve())
    assert submit_args["engine"] == "mineru"
    assert submit_args["dpi"] == 200
    assert submit_args["lang"] == "en"
    assert "out_dir" in submit_args
    assert calls[5]["arguments"] == {"job_id": "job-async-001", "max_chars": 200}

    status_ts = [c["ts"] for c in calls if c["tool"] == "ocr_job_status"]
    assert status_ts[1] - status_ts[0] >= 0.06
    assert status_ts[2] - status_ts[1] >= 0.06

    assert "tools/list" not in _method_names(log_file)
    fm, parsed_body = parse_frontmatter((candidates / out["id"] / "note.md").read_bytes())
    assert fm["pages"] == 120
    assert fm["engine"] == "mineru"
    assert parsed_body == body


@pytest.mark.parametrize("ext", [".png", ".jpg", ".tiff", ".bmp"])
def test_add_supported_images_calls_only_ocr_image(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    ext: str,
) -> None:
    source = _make_sample_file(tmp_path, f"scan{ext}", f"img-bytes-{ext}".encode())
    candidates = tmp_path / "candidates"
    body = _long_text(260)
    cmd, log_file = _setup_fake_server(
        tmp_path,
        {
            "tools": {
                "ocr_image": {
                    "json": {"texts": [body[:120], "", body[120:]], "scores": [0.9, 0.9, 0.9]}
                },
            }
        },
    )

    rc = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            "--server-command",
            *cmd,
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "added"
    assert out["engine"] == "image"
    assert out["pages"] == 1
    assert out["quality"] == "ok"
    calls = [e for e in _read_call_log(log_file) if e.get("method") == "tools/call"]
    assert [c["tool"] for c in calls] == ["ocr_image"]
    assert calls[0]["arguments"] == {"path": str(source.resolve()), "lang": "en"}
    assert "tools/list" not in _method_names(log_file)

    fm, parsed_body = parse_frontmatter((candidates / out["id"] / "note.md").read_bytes())
    assert fm["engine"] == "image"
    assert fm["pages"] == 1
    # Empty lines in texts MUST be preserved!
    assert parsed_body == f"{body[:120]}\n\n{body[120:]}"


def test_add_unsupported_extension_exits_2_without_calling_server(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _make_sample_file(tmp_path, "notes.docx", b"PK\x03\x04fake-docx")
    candidates = tmp_path / "candidates"
    cmd, log_file = _setup_fake_server(tmp_path, {"tools": {}})

    rc = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            "--server-command",
            *cmd,
        ]
    )
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "error: unsupported_type\n"
    assert not log_file.exists()
    assert not candidates.exists()


@pytest.mark.parametrize(
    ("scenario_kind", "extra_args", "expected_err"),
    [
        ("ocr_pdf_error", [], "error: tool_error tool=ocr_pdf\n"),
        ("ocr_pdf_rpc_error", [], "error: tool_error tool=ocr_pdf code=-32042\n"),
        (
            "async_failed",
            ["--async-pages", "5", "--poll-seconds", "0.01", "--job-timeout", "5"],
            "error: ocr_failed tool=ocr_job_result\n",
        ),
        (
            "async_timeout",
            ["--async-pages", "5", "--poll-seconds", "0.05", "--job-timeout", "0.2"],
            "error: job_timeout tool=ocr_job_status\n",
        ),
    ],
)
def test_add_failure_modes_leave_no_candidate_and_leak_no_secrets_or_body(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    scenario_kind: str,
    extra_args: list[str],
    expected_err: str,
) -> None:
    secret_marker = "SYNTH_SECRET_CANARY_88412"
    body_marker = "SYNTH_PRIVATE_BODY_CANARY_55903"
    source = _make_sample_file(tmp_path, "failing.pdf", b"%PDF-1.4 fail-case\n")
    candidates = tmp_path / "candidates"

    if scenario_kind == "ocr_pdf_error":
        scenario: dict[str, Any] = {
            "tools": {
                "pdf_info": {"json": {"pages": 2, "words_per_page": 0}},
                "ocr_pdf": {
                    "tool_error": f"boom {secret_marker} {body_marker}",
                    "stderr_noise": f"stderr {secret_marker} {body_marker}",
                },
            }
        }
    elif scenario_kind == "ocr_pdf_rpc_error":
        scenario = {
            "tools": {
                "pdf_info": {"json": {"pages": 2, "words_per_page": 0}},
                "ocr_pdf": {
                    "rpc_error": f"rpc boom {secret_marker} {body_marker}",
                    "rpc_code": -32042,
                    "stderr_noise": f"stderr {secret_marker} {body_marker}",
                },
            }
        }
    elif scenario_kind == "async_failed":
        scenario = {
            "tools": {
                "pdf_info": {"json": {"pages": 10, "words_per_page": 0}},
                "ocr_submit": {"json": {"job_id": "job-fail-1", "pid": 1}},
                "ocr_job_result": {
                    "json": {
                        "job_id": "job-fail-1",
                        "status": "no output yet",
                        "out_dir": "/tmp/x",
                    },
                    "stderr_noise": f"stderr {secret_marker} {body_marker}",
                },
            },
            "ocr_job_status_seq": [
                {
                    "json": {"running": False, "detail": f"{secret_marker} {body_marker}"},
                    "stderr_noise": f"stderr {secret_marker} {body_marker}",
                }
            ],
        }
    else:
        scenario = {
            "tools": {
                "pdf_info": {"json": {"pages": 10, "words_per_page": 0}},
                "ocr_submit": {"json": {"job_id": "job-timeout-1", "pid": 1}},
            },
            "ocr_job_status_seq": [
                {
                    "json": {"running": True, "detail": f"{secret_marker} {body_marker}"},
                    "stderr_noise": f"stderr {secret_marker} {body_marker}",
                }
            ],
        }

    cmd, _ = _setup_fake_server(tmp_path, scenario)
    rc = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            *extra_args,
            "--server-command",
            *cmd,
        ]
    )
    assert rc == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == expected_err
    assert secret_marker not in captured.out
    assert secret_marker not in captured.err
    assert body_marker not in captured.out
    assert body_marker not in captured.err

    expected_id = _sha256_of(source)[:16]
    assert not (candidates / expected_id).exists()
    if candidates.exists():
        leftover_tmp = [p.name for p in candidates.iterdir() if p.name.startswith(".tmp-")]
        assert leftover_tmp == []


def _async_missing_output_file_scenario(result_json: dict[str, Any]) -> dict[str, Any]:
    return {
        "tools": {
            "pdf_info": {"json": {"pages": 10, "words_per_page": 0}},
            "ocr_submit": {"json": {"job_id": "job-d1", "pid": 1}},
            "ocr_job_result": {"json": result_json},
        },
        "ocr_job_status_seq": [{"json": {"running": False}}],
    }


def _assert_missing_output_file_is_ocr_failed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    result_json: dict[str, Any],
    *,
    leaked: str,
) -> None:
    source = _make_sample_file(tmp_path, "d1.pdf", b"%PDF-1.4 d1\n")
    candidates = tmp_path / "candidates"
    cmd, _log = _setup_fake_server(tmp_path, _async_missing_output_file_scenario(result_json))
    rc = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            "--async-pages",
            "5",
            "--poll-seconds",
            "0.01",
            "--job-timeout",
            "5",
            "--server-command",
            *cmd,
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert captured.err == "error: ocr_failed tool=ocr_job_result\n"
    assert leaked not in captured.out
    assert leaked not in captured.err
    expected_id = _sha256_of(source)[:16]
    assert not (candidates / expected_id).exists()
    if candidates.exists():
        leftover_tmp = [p.name for p in candidates.iterdir() if p.name.startswith(".tmp-")]
        assert leftover_tmp == []


def test_d1_a2_done_shape_without_output_file_is_ocr_failed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """D-1 A2: a done payload with output_file removed is ocr_failed."""

    _assert_missing_output_file_is_ocr_failed(
        tmp_path,
        capsys,
        {"job_id": "job-d1", "chars": 12, "preview": "preview-not-body"},
        leaked="preview-not-body",
    )


def test_d1_a3_inline_text_without_output_file_is_ocr_failed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """D-1 A3: missing output_file plus inline text is ocr_failed; the text is ignored."""

    inline = "Synthetic inline body"
    _assert_missing_output_file_is_ocr_failed(
        tmp_path,
        capsys,
        {
            "job_id": "job-d1",
            "chars": 21,
            "preview": "preview-not-body",
            "text": inline,
        },
        leaked=inline,
    )


@pytest.mark.parametrize("escape_mode", ["etc_hosts", "symlink", "hardlink", "dotdot"])
def test_add_rejects_output_file_escape_and_leaves_no_candidate(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    escape_mode: str,
) -> None:
    source = _make_sample_file(tmp_path, "escape.pdf", b"%PDF-1.4 escape-test\n")
    outside_secret = tmp_path / "outside.txt"
    outside_secret.write_text("SYNTH_OUTSIDE_CONTENT_7731", encoding="utf-8")
    candidates = tmp_path / "candidates"

    if escape_mode == "etc_hosts":
        ocr_spec: dict[str, Any] = {"json": {"output_file": "/etc/hosts", "engine": "paddle"}}
    elif escape_mode == "symlink":
        ocr_spec = {"create_symlink_escape": str(outside_secret)}
    elif escape_mode == "hardlink":
        ocr_spec = {"create_hardlink_escape": str(outside_secret)}
    else:
        ocr_spec = {"json": {"output_file": "../outside.txt", "engine": "paddle"}}

    cmd, _ = _setup_fake_server(
        tmp_path,
        {
            "tools": {
                "pdf_info": {"json": {"pages": 1, "words_per_page": 0}},
                "ocr_pdf": ocr_spec,
            }
        },
    )

    rc = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            "--server-command",
            *cmd,
        ]
    )
    assert rc == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "error: bad_tool_result tool=ocr_pdf\n"
    assert "SYNTH_OUTSIDE_CONTENT_7731" not in captured.err
    expected_id = _sha256_of(source)[:16]
    assert not (candidates / expected_id).exists()


@pytest.mark.parametrize(
    ("body", "pages", "min_chars", "expected_quality"),
    [
        ("", 1, 0, "low"),
        ("   \n\t  ", 1, 10, "low"),
        ("a" * 199, 1, 200, "low"),
        ("a" * 200, 1, 200, "ok"),
        ("a" * 399, 2, 200, "low"),
        ("a" * 400, 2, 200, "ok"),
    ],
)
def test_add_quality_threshold(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    body: str,
    pages: int,
    min_chars: int,
    expected_quality: str,
) -> None:
    source = _make_sample_file(tmp_path, "quality.pdf", f"q-{len(body)}-{pages}".encode())
    candidates = tmp_path / "candidates"
    cmd, _ = _setup_fake_server(
        tmp_path,
        {
            "tools": {
                "pdf_info": {"json": {"pages": pages, "words_per_page": 100.0}},
                "pdf_text": {
                    "write_out_file": "text.txt",
                    "file_content": body,
                    "path_key": "text_path",
                },
            }
        },
    )

    rc = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            "--min-chars-per-page",
            str(min_chars),
            "--server-command",
            *cmd,
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["quality"] == expected_quality
    fm, parsed_body = parse_frontmatter((candidates / out["id"] / "note.md").read_bytes())
    assert fm["quality"] == expected_quality
    assert parsed_body == body


def test_add_dedup_pending_approved_and_force_supersedes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _make_sample_file(tmp_path, "dedup-sample.pdf", b"%PDF-1.4 dedup-bytes\n")
    candidates = tmp_path / "candidates"
    body_v1 = _long_text(300)
    cmd1, log1 = _setup_fake_server(
        tmp_path,
        {
            "tools": {
                "pdf_info": {"json": {"pages": 1, "words_per_page": 100.0}},
                "pdf_text": {
                    "write_out_file": "v1.txt",
                    "file_content": body_v1,
                    "path_key": "text_path",
                },
            }
        },
        name="srv1.py",
    )

    rc1 = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            "--server-command",
            *cmd1,
        ]
    )
    assert rc1 == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["status"] == "added"
    assert _tool_names(log1) == ["pdf_info", "pdf_text"]

    # Second run against pending candidate: NO server invocation, exit 0 duplicate.
    cmd2, log2 = _setup_fake_server(tmp_path, {"tools": {}}, name="srv2.py")
    rc2 = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            "--server-command",
            *cmd2,
        ]
    )
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2 == {
        "status": "duplicate",
        "id": out1["id"],
        "source_sha256": _sha256_of(source),
    }
    assert not log2.exists()
    pending_dirs = [p for p in candidates.iterdir() if p.is_dir() and not p.name.startswith(".")]
    assert len(pending_dirs) == 1

    # Second run WITH --force against pending candidate: STILL duplicate, NO server call,
    # and existing pending candidate MUST remain byte-identical (I3).
    orig_note_bytes = (candidates / out1["id"] / "note.md").read_bytes()
    orig_json_bytes = (candidates / out1["id"] / "candidate.json").read_bytes()
    cmd2f, log2f = _setup_fake_server(tmp_path, {"tools": {}}, name="srv2f.py")
    rc2f = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            "--force",
            "--server-command",
            *cmd2f,
        ]
    )
    assert rc2f == 0
    out2f = json.loads(capsys.readouterr().out)
    assert out2f == {
        "status": "duplicate",
        "id": out1["id"],
        "source_sha256": _sha256_of(source),
    }
    assert not log2f.exists()
    assert (candidates / out1["id"] / "note.md").read_bytes() == orig_note_bytes
    assert (candidates / out1["id"] / "candidate.json").read_bytes() == orig_json_bytes

    # Simulate approval: remove pending dir and append approved record to ledger.
    for child in (candidates / out1["id"]).iterdir():
        child.unlink()
    (candidates / out1["id"]).rmdir()
    append_ledger(
        candidates,
        {
            "event": "approved",
            "id": out1["id"],
            "source_sha256": _sha256_of(source),
            "path": "notes/dedup-sample.md",
            "note_sha256": "0" * 64,
            "at": "2026-01-01T00:00:00Z",
        },
    )
    # Also append a later rejected record for the same source: without --force it MUST still
    # be duplicate because an approved record exists in the ledger (Q-DR4).
    append_ledger(
        candidates,
        {
            "event": "rejected",
            "id": out1["id"],
            "source_sha256": _sha256_of(source),
            "trash_dir": "_trash/dummy",
            "at": "2026-01-02T00:00:00Z",
        },
    )

    # Third run without --force: NO server call, exit 0 duplicate.
    cmd3, log3 = _setup_fake_server(tmp_path, {"tools": {}}, name="srv3.py")
    rc3 = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            "--server-command",
            *cmd3,
        ]
    )
    assert rc3 == 0
    out3 = json.loads(capsys.readouterr().out)
    assert out3 == {
        "status": "duplicate",
        "id": out1["id"],
        "source_sha256": _sha256_of(source),
    }
    assert not log3.exists()

    # Fourth run WITH --force: runs OCR, writes supersedes ONLY into candidate.json (I3),
    # and keeps note.md frontmatter strictly at the 9 canonical keys.
    body_v2 = _long_text(350) + " updated"
    cmd4, log4 = _setup_fake_server(
        tmp_path,
        {
            "tools": {
                "pdf_info": {"json": {"pages": 1, "words_per_page": 100.0}},
                "pdf_text": {
                    "write_out_file": "v2.txt",
                    "file_content": body_v2,
                    "path_key": "text_path",
                },
            }
        },
        name="srv4.py",
    )
    rc4 = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            "--force",
            "--server-command",
            *cmd4,
        ]
    )
    assert rc4 == 0
    out4 = json.loads(capsys.readouterr().out)
    assert out4["status"] == "added"
    assert _tool_names(log4) == ["pdf_info", "pdf_text"]

    fm4, parsed_body4 = parse_frontmatter((candidates / out4["id"] / "note.md").read_bytes())
    assert list(fm4.keys()) == EXACT_FRONTMATTER_KEYS
    assert "supersedes" not in fm4
    assert parsed_body4 == body_v2
    _assert_no_rooted_paths_in_mapping(fm4)

    cand4 = json.loads((candidates / out4["id"] / "candidate.json").read_text(encoding="utf-8"))
    assert cand4["supersedes"] == "notes/dedup-sample.md"
    _assert_no_rooted_paths_in_mapping(cand4)


def test_add_config_file_merge_and_input_validation_guards(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _make_sample_file(tmp_path, "from-config.png", b"\x89PNG\r\n\x1a\nfake")
    candidates = tmp_path / "candidates"
    cmd, log_file = _setup_fake_server(
        tmp_path,
        {"tools": {"ocr_image": {"structured": {"texts": [_long_text(240)], "scores": [0.99]}}}},
    )
    cfg_path = tmp_path / "ingest.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "candidates_dir": str(candidates),
                "server_command": cmd,
                "privacy": "public",
                "min_chars_per_page": 100,
            }
        ),
        encoding="utf-8",
    )

    # Reject rooted --title before calling server.
    rc_bad_title = main(["add", str(source), "--config", str(cfg_path), "--title", "/etc/passwd"])
    assert rc_bad_title == 2
    assert capsys.readouterr().err == "error: invalid_config\n"
    assert not log_file.exists()

    # Reject missing file before calling server.
    rc_missing = main(
        ["add", str(tmp_path / "missing.pdf"), "--config", str(cfg_path)]
    )
    assert rc_missing == 2
    assert capsys.readouterr().err == "error: file_not_found\n"
    assert not log_file.exists()

    # Valid run via --config with CLI override for --privacy.
    rc_ok = main(["add", str(source), "--config", str(cfg_path), "--privacy", "shared"])
    assert rc_ok == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "added"
    assert out["privacy"] == "shared"
    assert out["engine"] == "image"
    assert _tool_names(log_file) == ["ocr_image"]


@pytest.mark.parametrize(
    ("case", "tools_spec", "expected_tool"),
    [
        (
            "pdf_info_alias_only",
            {"pdf_info": {"json": {"pages": 2, "has_text_layer": True}}},
            "pdf_info",
        ),
        (
            "pdf_info_page_count_alias",
            {"pdf_info": {"json": {"page_count": 2, "words_per_page": 100}}},
            "pdf_info",
        ),
        (
            "pdf_text_inline_rejected",
            {
                "pdf_info": {"json": {"pages": 2, "words_per_page": 100}},
                "pdf_text": {"json": {"text": "inline body not allowed"}},
            },
            "pdf_text",
        ),
        (
            "ocr_pdf_markdown_path_alias_rejected",
            {
                "pdf_info": {"json": {"pages": 2, "words_per_page": 0}},
                "ocr_pdf": {"json": {"engine": "paddle", "markdown_path": "a.md"}},
            },
            "ocr_pdf",
        ),
        (
            "ocr_submit_id_alias_rejected",
            {
                "pdf_info": {"json": {"pages": 100, "words_per_page": 0}},
                "ocr_submit": {"json": {"id": "job-1"}},
            },
            "ocr_submit",
        ),
        (
            "ocr_job_status_non_bool_running",
            {
                "pdf_info": {"json": {"pages": 100, "words_per_page": 0}},
                "ocr_submit": {"json": {"job_id": "job-1"}},
                "ocr_job_status": {"json": {"status": "done"}},
            },
            "ocr_job_status",
        ),
    ],
)
def test_add_rejects_non_spec_aliases_and_inline_payloads(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case: str,
    tools_spec: dict[str, Any],
    expected_tool: str,
) -> None:
    del case
    source = _make_sample_file(tmp_path, "strict.pdf", b"%PDF-1.4 strict\n")
    candidates = tmp_path / "candidates"
    cmd, _ = _setup_fake_server(tmp_path, {"tools": tools_spec})
    rc = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            "--server-command",
            *cmd,
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert captured.err == f"error: bad_tool_result tool={expected_tool}\n"


def test_i9_pinned_out_dir_rejects_server_swapping_out_dir_to_symlink(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """I9: if server replaces out_dir with a symlink to outside dir, add rejects bad_tool_result."""

    source = _make_sample_file(tmp_path, "swap.pdf", b"%PDF-1.4 swap-out-dir\n")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "ocr.md").write_text("SYNTH_OUTSIDE_SWAP_SECRET_9911\n", encoding="utf-8")
    candidates = tmp_path / "candidates"

    cmd, _ = _setup_fake_server(
        tmp_path,
        {
            "tools": {
                "pdf_info": {"json": {"pages": 1, "words_per_page": 0}},
                "ocr_pdf": {"replace_out_dir_with_symlink": str(outside_dir)},
            }
        },
    )
    rc = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            "--server-command",
            *cmd,
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert captured.err == "error: bad_tool_result tool=ocr_pdf\n"
    assert "SYNTH_OUTSIDE_SWAP_SECRET_9911" not in captured.err
    assert not (candidates / _sha256_of(source)[:16]).exists()


def test_i8_add_fails_with_source_changed_when_source_mutated_during_ocr(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """I8: mutating source file during OCR fails closed with source_changed and no candidate."""

    source = _make_sample_file(tmp_path, "changing.pdf", b"%PDF-1.4 original-content\n")
    orig_id = _sha256_of(source)[:16]
    candidates = tmp_path / "candidates"
    cmd, _ = _setup_fake_server(
        tmp_path,
        {
            "tools": {
                "pdf_info": {"json": {"pages": 1, "words_per_page": 100.0}},
                "pdf_text": {
                    "mutate_source": "%PDF-1.4 mutated-during-ocr\n",
                    "write_out_file": "out.txt",
                    "file_content": _long_text(300),
                    "path_key": "text_path",
                },
            }
        },
    )
    rc = main(
        [
            "add",
            str(source),
            "--candidates-dir",
            str(candidates),
            "--server-command",
            *cmd,
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert captured.err == "error: source_changed\n"
    assert not (candidates / orig_id).exists()
    assert not (candidates / _sha256_of(source)[:16]).exists()


def test_decision2_add_rejects_queue_overlapping_notes_root_without_starting_server(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Decision 2: add rejects overlapping --notes-root before starting MCP server."""

    source = _make_sample_file(tmp_path, "overlap.pdf", b"%PDF-1.4 overlap\n")
    notes_root = tmp_path / "notes"
    notes_root.mkdir()
    other_notes = tmp_path / "other_notes"
    other_notes.mkdir()
    cmd, log_file = _setup_fake_server(tmp_path, {"tools": {}})

    sym_q = tmp_path / "sym_q"
    sym_q.symlink_to(notes_root / "queue")
    for bad_q in (notes_root, notes_root / "queue", tmp_path, sym_q):
        rc = main(
            [
                "add",
                str(source),
                "--candidates-dir",
                str(bad_q),
                "--notes-root",
                str(other_notes),
                "--notes-root",
                str(notes_root),
                "--server-command",
                *cmd,
            ]
        )
        captured = capsys.readouterr()
        assert rc == 1
        assert captured.out == ""
        assert captured.err == "error: queue_overlaps_notes\n"
        assert not log_file.exists()


def test_m1_created_at_is_quoted_utc_seconds_under_non_utc_tz_and_title_whitespace(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M1: created_at is quoted YYYY-MM-DDTHH:MM:SSZ UTC regardless of TZ; title trimmed/checked."""

    import re
    import time
    from datetime import UTC, datetime

    prev_tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    if hasattr(time, "tzset"):
        time.tzset()
    try:
        source = _make_sample_file(tmp_path, "tz-test.pdf", b"%PDF-1.4 tz-utc\n")
        candidates = tmp_path / "candidates"
        cmd, _ = _setup_fake_server(
            tmp_path,
            {
                "tools": {
                    "pdf_info": {"json": {"pages": 1, "words_per_page": 100.0}},
                    "pdf_text": {
                        "write_out_file": "out.txt",
                        "file_content": _long_text(250),
                        "path_key": "text_path",
                    },
                }
            },
        )

        # Whitespace-only explicit --title is rejected with invalid_config (exit 2)
        for bad_title in ("", "   ", "\t\n"):
            rc_bad = main(
                [
                    "add",
                    str(source),
                    "--candidates-dir",
                    str(candidates),
                    "--title",
                    bad_title,
                    "--server-command",
                    *cmd,
                ]
            )
            assert rc_bad == 2
            assert capsys.readouterr().err == "error: invalid_config\n"

        before_utc = datetime.now(UTC).replace(microsecond=0)
        rc = main(
            [
                "add",
                str(source),
                "--candidates-dir",
                str(candidates),
                "--title",
                "  Trimmed Title  ",
                "--server-command",
                *cmd,
            ]
        )
        after_utc = datetime.now(UTC).replace(microsecond=0)
        assert rc == 0
        out = json.loads(capsys.readouterr().out)

        note_path = candidates / out["id"] / "note.md"
        raw_note = note_path.read_text(encoding="utf-8")
        fm, _ = parse_frontmatter(note_path.read_bytes())
        assert fm["title"] == "Trimmed Title"
        created_at = fm["created_at"]
        assert isinstance(created_at, str)
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", created_at)
        assert (
            f"created_at: '{created_at}'" in raw_note
            or f'created_at: "{created_at}"' in raw_note
        )

        parsed_dt = datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        assert (parsed_dt - before_utc).total_seconds() >= -2.0
        assert (parsed_dt - after_utc).total_seconds() <= 2.0

        cand_meta = json.loads(
            (candidates / out["id"] / "candidate.json").read_text(encoding="utf-8")
        )
        assert list(cand_meta.keys()) == EXACT_CANDIDATE_JSON_KEYS
        assert "ingest" not in cand_meta
        assert cand_meta["created_at"] == created_at
    finally:
        if prev_tz is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", prev_tz)
        if hasattr(time, "tzset"):
            time.tzset()

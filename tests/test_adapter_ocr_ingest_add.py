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

_FAKE_SERVER_SOURCE = textwrap.dedent(
    """\
    import json
    import os
    import sys
    from pathlib import Path

    scenario_path = Path(sys.argv[1])
    log_path = Path(sys.argv[2])
    scenario = json.loads(scenario_path.read_text(encoding="utf-8"))
    poll_index = 0
    last_out_dir = None

    def record(entry):
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\\n")

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    def make_tool_response(req_id, spec, arguments):
        if "stderr_noise" in spec:
            sys.stderr.write(spec["stderr_noise"] + "\\n")
            sys.stderr.flush()

        if spec.get("rpc_error"):
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": spec["rpc_error"]},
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

        if "create_symlink_escape" in spec:
            out_dir = Path(arguments["out_dir"])
            link = out_dir / "escape.md"
            os.symlink(spec["create_symlink_escape"], link)
            payload = {"output_file": str(link)}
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
            payload = {"output_file": str(link)}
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
        record({"method": method, "tool": (msg.get("params") or {}).get("name")})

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
    cmd, log_file = _setup_fake_server(
        tmp_path,
        {
            "tools": {
                "pdf_info": {"json": {"pages": 2, "has_text_layer": True}},
                "pdf_text": {
                    "write_out_file": "out.txt",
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

    cand_dir = candidates / expected_id
    note_path = cand_dir / "note.md"
    json_path = cand_dir / "candidate.json"
    assert cand_dir.is_dir()
    assert note_path.is_file()
    assert json_path.is_file()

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
    assert fm["created_at"].endswith("Z")
    assert parsed_body == body
    _assert_no_rooted_paths_in_mapping(fm)

    cand_meta = json.loads(json_path.read_text(encoding="utf-8"))
    assert list(cand_meta.keys()) == ["id", *EXACT_FRONTMATTER_KEYS]
    assert cand_meta["id"] == expected_id
    assert "body" not in cand_meta
    assert body not in json_path.read_text(encoding="utf-8")
    _assert_no_rooted_paths_in_mapping(cand_meta)


@pytest.mark.parametrize(
    ("server_engine", "expected_engine"),
    [
        (None, "paddle"),
        ("paddle", "paddle"),
        ("mineru", "mineru"),
        ("unexpected-engine", "paddle"),
    ],
)
def test_add_scanned_pdf_sync_path_and_engine(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    server_engine: str | None,
    expected_engine: str,
) -> None:
    source = _make_sample_file(tmp_path, "scanned-doc.pdf", b"%PDF-1.4 scanned\n")
    candidates = tmp_path / "candidates"
    body = _long_text(500)
    ocr_payload: dict[str, Any] = {"markdown": body}
    if server_engine is not None:
        ocr_payload["engine"] = server_engine

    cmd, log_file = _setup_fake_server(
        tmp_path,
        {
            "tools": {
                "pdf_info": {"json": {"pages": 2, "has_text_layer": False}},
                "ocr_pdf": {"json": ocr_payload},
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
            "--title",
            "Custom Title",
            "--privacy",
            "shared",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["engine"] == expected_engine
    assert out["privacy"] == "shared"
    assert out["quality"] == "ok"
    assert _tool_names(log_file) == ["pdf_info", "ocr_pdf"]

    fm, parsed_body = parse_frontmatter((candidates / out["id"] / "note.md").read_bytes())
    assert list(fm.keys()) == EXACT_FRONTMATTER_KEYS
    assert fm["title"] == "Custom Title"
    assert fm["engine"] == expected_engine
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
                "pdf_info": {"json": {"page_count": 120, "recommendation": "ocr_pdf"}},
                "ocr_submit": {"json": {"job_id": "job-async-001", "engine": "mineru"}},
                "ocr_job_result": {
                    "write_out_file": "sub/result.md",
                    "file_content": body,
                    "path_key": "markdown_path",
                },
            },
            "ocr_job_status_seq": [
                {"json": {"status": "running"}},
                {"json": {"status": "running"}},
                {"json": {"status": "done"}},
            ],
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
            "--async-pages",
            "50",
            "--poll-seconds",
            "0.01",
            "--job-timeout",
            "10",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "added"
    assert out["engine"] == "mineru"
    assert out["pages"] == 120
    assert out["quality"] == "ok"
    assert _tool_names(log_file) == [
        "pdf_info",
        "ocr_submit",
        "ocr_job_status",
        "ocr_job_status",
        "ocr_job_status",
        "ocr_job_result",
    ]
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
                "ocr_image": {"json": {"texts": [body[:120], "", body[120:]]}},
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
    assert _tool_names(log_file) == ["ocr_image"]
    assert "tools/list" not in _method_names(log_file)

    fm, parsed_body = parse_frontmatter((candidates / out["id"] / "note.md").read_bytes())
    assert fm["engine"] == "image"
    assert fm["pages"] == 1
    assert parsed_body == f"{body[:120]}\n{body[120:]}"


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
    assert json.loads(captured.err) == {"reason": "unsupported_type"}
    assert not log_file.exists()
    assert not candidates.exists()


@pytest.mark.parametrize(
    ("scenario_kind", "extra_args"),
    [
        ("ocr_pdf_error", []),
        ("async_failed", ["--async-pages", "5", "--poll-seconds", "0.01", "--job-timeout", "5"]),
        (
            "async_timeout",
            ["--async-pages", "5", "--poll-seconds", "0.05", "--job-timeout", "0.25"],
        ),
    ],
)
def test_add_failure_modes_leave_no_candidate_and_leak_no_secrets_or_body(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    scenario_kind: str,
    extra_args: list[str],
) -> None:
    secret_marker = "SYNTH_SECRET_CANARY_88412"
    body_marker = "SYNTH_PRIVATE_BODY_CANARY_55903"
    source = _make_sample_file(tmp_path, "failing.pdf", b"%PDF-1.4 fail-case\n")
    candidates = tmp_path / "candidates"

    if scenario_kind == "ocr_pdf_error":
        scenario: dict[str, Any] = {
            "tools": {
                "pdf_info": {"json": {"pages": 2, "has_text_layer": False}},
                "ocr_pdf": {
                    "tool_error": f"boom {secret_marker} {body_marker}",
                    "stderr_noise": f"stderr {secret_marker} {body_marker}",
                },
            }
        }
    elif scenario_kind == "async_failed":
        scenario = {
            "tools": {
                "pdf_info": {"json": {"pages": 10, "has_text_layer": False}},
                "ocr_submit": {"json": {"job_id": "job-fail-1"}},
            },
            "ocr_job_status_seq": [
                {
                    "json": {"status": "failed", "detail": f"{secret_marker} {body_marker}"},
                    "stderr_noise": f"stderr {secret_marker} {body_marker}",
                }
            ],
        }
    else:
        scenario = {
            "tools": {
                "pdf_info": {"json": {"pages": 10, "has_text_layer": False}},
                "ocr_submit": {"json": {"job_id": "job-timeout-1"}},
            },
            "ocr_job_status_seq": [
                {
                    "json": {"status": "running", "detail": f"{secret_marker} {body_marker}"},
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
            "--server-command",
            *cmd,
            *extra_args,
        ]
    )
    assert rc != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    err_obj = json.loads(captured.err)
    assert isinstance(err_obj.get("reason"), str) and err_obj["reason"]
    assert secret_marker not in captured.out
    assert secret_marker not in captured.err
    assert body_marker not in captured.out
    assert body_marker not in captured.err

    expected_id = _sha256_of(source)[:16]
    assert not (candidates / expected_id).exists()
    if candidates.exists():
        leftover_tmp = [p.name for p in candidates.iterdir() if p.name.startswith(".tmp-")]
        assert leftover_tmp == []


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
        ocr_spec: dict[str, Any] = {"json": {"output_file": "/etc/hosts"}}
    elif escape_mode == "symlink":
        ocr_spec = {"create_symlink_escape": str(outside_secret)}
    elif escape_mode == "hardlink":
        ocr_spec = {"create_hardlink_escape": str(outside_secret)}
    else:
        ocr_spec = {"json": {"output_file": "../outside.txt"}}

    cmd, _ = _setup_fake_server(
        tmp_path,
        {
            "tools": {
                "pdf_info": {"json": {"pages": 1, "has_text_layer": False}},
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
    assert json.loads(captured.err) == {"reason": "mcp_bad_result"}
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
                "pdf_info": {"json": {"pages": pages, "has_text_layer": True}},
                "pdf_text": {"json": {"text": body}},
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
            "--min-chars-per-page",
            str(min_chars),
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
                "pdf_info": {"json": {"pages": 1, "has_text_layer": True}},
                "pdf_text": {"plain_text": body_v1},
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

    # Fourth run WITH --force: runs OCR and writes supersedes into frontmatter + candidate.json.
    body_v2 = _long_text(350) + " updated"
    cmd4, log4 = _setup_fake_server(
        tmp_path,
        {
            "tools": {
                "pdf_info": {"json": {"pages": 1, "has_text_layer": True}},
                "pdf_text": {"plain_text": body_v2},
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
            "--server-command",
            *cmd4,
            "--force",
        ]
    )
    assert rc4 == 0
    out4 = json.loads(capsys.readouterr().out)
    assert out4["status"] == "added"
    assert _tool_names(log4) == ["pdf_info", "pdf_text"]

    fm4, parsed_body4 = parse_frontmatter((candidates / out4["id"] / "note.md").read_bytes())
    assert list(fm4.keys()) == [*EXACT_FRONTMATTER_KEYS, "supersedes"]
    assert fm4["supersedes"] == "notes/dedup-sample.md"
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
        {"tools": {"ocr_image": {"structured": {"text": _long_text(240)}}}},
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
    assert json.loads(capsys.readouterr().err) == {"reason": "invalid_config"}
    assert not log_file.exists()

    # Reject missing file before calling server.
    rc_missing = main(
        ["add", str(tmp_path / "missing.pdf"), "--config", str(cfg_path)]
    )
    assert rc_missing == 2
    assert json.loads(capsys.readouterr().err) == {"reason": "file_not_found"}
    assert not log_file.exists()

    # Valid run via --config with CLI override for --privacy.
    rc_ok = main(["add", str(source), "--config", str(cfg_path), "--privacy", "shared"])
    assert rc_ok == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "added"
    assert out["privacy"] == "shared"
    assert out["engine"] == "image"
    assert _tool_names(log_file) == ["ocr_image"]

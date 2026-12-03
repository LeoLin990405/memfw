"""Loopback test double (fake OCR MCP stdio server) for ``memfw-adapter-ocr-ingest``.

Run standalone over JSON-RPC 2.0 stdio::

    python -m memfw_adapter_ocr_ingest.fake --mode text-pdf

Pure Python standard library implementation supporting CLI flags, optional
``--scenario-file`` JSON overrides, and ``MEMFW_FAKE_OCR_*`` environment
variables (CLI flags take precedence over scenario file and environment).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, TextIO

FAKE_SERVER_NAME: Final[str] = "memfw-fake-ocr"
FAKE_SERVER_VERSION: Final[str] = "0.1.0-fake"
PROTOCOL_VERSION: Final[str] = "2025-06-18"

VALID_MODES: Final[frozenset[str]] = frozenset(
    {
        "text-pdf",
        "scanned-pdf",
        "async-pdf",
        "image",
        "error",
        "rpc-error",
        "hang",
        "file-output",
        "escape-output",
    }
)
VALID_ENGINES: Final[frozenset[str]] = frozenset({"paddle", "mineru"})
VALID_JOB_OUTCOMES: Final[frozenset[str]] = frozenset({"done", "failed", "hang"})

_DEFAULT_PAGES_BY_MODE: Final[dict[str, int]] = {
    "text-pdf": 3,
    "scanned-pdf": 10,
    "async-pdf": 120,
    "image": 1,
    "error": 1,
    "rpc-error": 1,
    "hang": 1,
    "file-output": 3,
    "escape-output": 3,
}

_MAX_SYNTHETIC_PAGES: Final[int] = 200
_ESCAPE_OUTPUT_PATH: Final[str] = "/etc/hosts"

_OCR_TOOLS: Final[tuple[dict[str, Any], ...]] = (
    {
        "name": "pdf_info",
        "description": "Inspect PDF page count and text layer availability.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "pdf_text",
        "description": "Extract embedded text layer from a PDF.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "out_dir": {"type": "string"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "ocr_pdf",
        "description": "Run synchronous OCR on a PDF document.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "out_dir": {"type": "string"},
                "engine": {"type": "string"},
                "lang": {"type": "string"},
                "dpi": {"type": "integer"},
                "max_pages": {"type": "integer"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "ocr_image",
        "description": "Run OCR on an image file.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "out_dir": {"type": "string"},
                "engine": {"type": "string"},
                "lang": {"type": "string"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "ocr_submit",
        "description": "Submit an asynchronous OCR job for a PDF document.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "out_dir": {"type": "string"},
                "engine": {"type": "string"},
                "lang": {"type": "string"},
                "dpi": {"type": "integer"},
                "max_pages": {"type": "integer"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "ocr_job_status",
        "description": "Query the status of an asynchronous OCR job.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    },
    {
        "name": "ocr_job_result",
        "description": "Retrieve the output of a completed asynchronous OCR job.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    },
)


def _synthetic_markdown(mode: str, pages: int) -> str:
    if mode == "image":
        return "Synthetic OCR image text.\nSecond line from fake OCR."
    count = max(1, min(pages, _MAX_SYNTHETIC_PAGES))
    sections = [
        f"## Page {page_num}\n\nSynthetic recognized text for page {page_num}."
        for page_num in range(1, count + 1)
    ]
    return "\n\n".join(sections)


def _parse_bool_env(raw: str | None) -> bool | None:
    if raw is None:
        return None
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"invalid boolean environment value: {raw!r}")


def _parse_int_env(raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return None
    return int(raw.strip())


@dataclass(frozen=True, slots=True)
class FakeOcrConfig:
    """Validated runtime configuration for :class:`FakeOcrServer`."""

    mode: str = "text-pdf"
    pages: int | None = None
    has_text_layer: bool | None = None
    text: str | None = None
    text_file: Path | None = None
    engine: str = "paddle"
    running_polls: int = 2
    job_outcome: str = "done"
    sse: bool = False
    structured: bool = False
    error_tool: str | None = None
    error_text: str = "fake_ocr_error"
    stderr_text: str | None = None
    call_log: Path | None = None
    tool_overrides: Mapping[str, Any] = field(default_factory=dict)
    hang_seconds: float = 3600.0

    def __post_init__(self) -> None:
        if self.mode not in VALID_MODES:
            raise ValueError(f"unsupported fake OCR mode: {self.mode!r}")
        if self.engine not in VALID_ENGINES:
            raise ValueError(f"unsupported fake OCR engine: {self.engine!r}")
        if self.job_outcome not in VALID_JOB_OUTCOMES:
            raise ValueError(f"unsupported fake OCR job_outcome: {self.job_outcome!r}")
        if self.pages is not None and (isinstance(self.pages, bool) or self.pages < 1):
            raise ValueError("pages must be an integer >= 1")
        if isinstance(self.running_polls, bool) or self.running_polls < 0:
            raise ValueError("running_polls must be an integer >= 0")
        if isinstance(self.hang_seconds, bool) or self.hang_seconds < 0:
            raise ValueError("hang_seconds must be >= 0")
        object.__setattr__(
            self,
            "tool_overrides",
            MappingProxyType(dict(self.tool_overrides)),
        )

    @property
    def effective_pages(self) -> int:
        if self.pages is not None:
            return self.pages
        return _DEFAULT_PAGES_BY_MODE.get(self.mode, 3)

    @property
    def effective_has_text_layer(self) -> bool:
        if self.has_text_layer is not None:
            return self.has_text_layer
        return self.mode == "text-pdf"

    def resolved_text(self) -> str:
        if self.text is not None:
            return self.text
        if self.text_file is not None:
            return self.text_file.read_text(encoding="utf-8")
        return _synthetic_markdown(self.mode, self.effective_pages)


class FakeOcrServer:
    """In-process JSON-RPC 2.0 handler for the loopback fake OCR MCP server."""

    def __init__(
        self,
        config: FakeOcrConfig | None = None,
        *,
        stderr: TextIO | None = None,
    ) -> None:
        self._config = config if config is not None else FakeOcrConfig()
        self._stderr = stderr if stderr is not None else sys.stderr
        self._job_counter = 0
        self._jobs: dict[str, dict[str, Any]] = {}
        self._override_counts: dict[str, int] = {}
        self._should_hang = False

    @property
    def config(self) -> FakeOcrConfig:
        return self._config

    @property
    def should_hang(self) -> bool:
        return self._should_hang

    def handle_message(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 message and return a response object or ``None``."""

        self._should_hang = False
        method = message.get("method")
        req_id = message.get("id")
        has_id = "id" in message
        params = message.get("params")

        if not isinstance(method, str):
            if has_id:
                return self._rpc_error(req_id, -32600, "Invalid Request")
            return None

        if method == "notifications/initialized":
            self._log_call({"method": method})
            return None

        if method == "initialize":
            self._log_call({"method": method})
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": FAKE_SERVER_NAME,
                        "version": FAKE_SERVER_VERSION,
                    },
                },
            }

        if method == "tools/list":
            self._log_call({"method": method})
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": list(_OCR_TOOLS)},
            }

        if method == "ping":
            self._log_call({"method": method})
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/call":
            return self._handle_tools_call(req_id, params)

        self._log_call({"method": method})
        if not has_id:
            return None
        return self._rpc_error(req_id, -32601, f"Method not found: {method}")

    def _log_call(self, entry: Mapping[str, Any]) -> None:
        log_path = self._config.call_log
        if log_path is None:
            return
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(dict(entry), ensure_ascii=False) + "\n")
            handle.flush()

    def _emit_stderr(self) -> None:
        if not self._config.stderr_text:
            return
        self._stderr.write(self._config.stderr_text + "\n")
        self._stderr.flush()

    @staticmethod
    def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }

    @staticmethod
    def _tool_error_result(req_id: Any, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "isError": True,
                "content": [{"type": "text", "text": message}],
            },
        }

    def _wrap_payload(self, req_id: Any, payload: Any) -> dict[str, Any]:
        if self._config.structured:
            if isinstance(payload, Mapping):
                structured_body: dict[str, Any] = dict(payload)
            else:
                structured_body = {"result": payload}
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"structuredContent": structured_body},
            }

        if isinstance(payload, str):
            text_body = payload
        else:
            text_body = json.dumps(payload, ensure_ascii=False)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": text_body}],
            },
        }

    def _handle_tools_call(self, req_id: Any, params: Any) -> dict[str, Any] | None:
        if not isinstance(params, Mapping):
            self._log_call({"method": "tools/call", "tool": None, "arguments": {}})
            return self._rpc_error(req_id, -32602, "Invalid params")

        tool_name = params.get("name")
        raw_args = params.get("arguments")
        arguments: dict[str, Any] = dict(raw_args) if isinstance(raw_args, Mapping) else {}
        self._log_call({"method": "tools/call", "tool": tool_name, "arguments": arguments})

        if not isinstance(tool_name, str) or not tool_name:
            return self._rpc_error(req_id, -32602, "Missing tool name")

        if self._config.mode == "hang":
            self._should_hang = True
            return None

        self._emit_stderr()

        if self._config.mode == "rpc-error":
            if self._config.error_tool is None or self._config.error_tool == tool_name:
                return self._rpc_error(req_id, -32000, self._config.error_text)

        if self._config.mode == "error":
            if self._config.error_tool is None or self._config.error_tool == tool_name:
                return self._tool_error_result(req_id, self._config.error_text)

        if self._config.error_tool is not None and self._config.error_tool == tool_name:
            return self._tool_error_result(req_id, self._config.error_text)

        if tool_name in self._config.tool_overrides:
            return self._handle_override(req_id, tool_name, self._config.tool_overrides[tool_name])

        return self._dispatch_tool(req_id, tool_name, arguments)

    def _handle_override(self, req_id: Any, tool_name: str, override: Any) -> dict[str, Any]:
        call_index = self._override_counts.get(tool_name, 0)
        self._override_counts[tool_name] = call_index + 1

        selected = override
        if isinstance(override, Mapping):
            seq = override.get("sequence") or override.get("_sequence")
            if isinstance(seq, Sequence) and not isinstance(seq, str | bytes) and len(seq) > 0:
                selected = seq[min(call_index, len(seq) - 1)]

        if isinstance(selected, Mapping):
            rpc_err = selected.get("rpc_error")
            if isinstance(rpc_err, Mapping):
                code = rpc_err.get("code", -32000)
                msg = str(rpc_err.get("message", self._config.error_text))
                return self._rpc_error(req_id, int(code) if isinstance(code, int) else -32000, msg)
            if selected.get("isError") is True:
                msg = str(selected.get("text") or selected.get("error") or self._config.error_text)
                return self._tool_error_result(req_id, msg)

        return self._wrap_payload(req_id, selected)

    def _dispatch_tool(
        self, req_id: Any, tool_name: str, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        if tool_name == "pdf_info":
            return self._wrap_payload(req_id, self._tool_pdf_info())
        if tool_name == "pdf_text":
            return self._tool_pdf_text(req_id, arguments)
        if tool_name == "ocr_pdf":
            return self._tool_ocr_pdf(req_id, arguments)
        if tool_name == "ocr_image":
            return self._tool_ocr_image(req_id, arguments)
        if tool_name == "ocr_submit":
            return self._wrap_payload(req_id, self._tool_ocr_submit(arguments))
        if tool_name == "ocr_job_status":
            return self._wrap_payload(req_id, self._tool_ocr_job_status(arguments))
        if tool_name == "ocr_job_result":
            return self._tool_ocr_job_result(req_id, arguments)
        return self._tool_error_result(req_id, f"unknown tool: {tool_name}")

    def _tool_pdf_info(self) -> dict[str, Any]:
        pages = self._config.effective_pages
        has_text = self._config.effective_has_text_layer
        return {
            "pages": pages,
            "has_text_layer": has_text,
            "text_layer_words": pages * 100 if has_text else 0,
            "chars_per_page": 500 if has_text else 0,
        }

    def _write_output_file(self, out_dir: Any, filename: str, content: str) -> Path | None:
        if not isinstance(out_dir, str) or not out_dir.strip():
            return None
        target_dir = Path(out_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        out_file = target_dir / filename
        out_file.write_text(content, encoding="utf-8")
        return out_file

    def _tool_pdf_text(self, req_id: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
        pages = self._config.effective_pages
        text = self._config.resolved_text()
        if self._config.mode == "escape-output":
            return self._wrap_payload(
                req_id,
                {"text_path": _ESCAPE_OUTPUT_PATH, "output_file": _ESCAPE_OUTPUT_PATH},
            )
        if self._config.mode == "file-output":
            out_file = self._write_output_file(arguments.get("out_dir"), "text.txt", text)
            if out_file is None:
                return self._tool_error_result(req_id, "missing out_dir")
            return self._wrap_payload(req_id, {"text_path": str(out_file), "pages": pages})
        return self._wrap_payload(req_id, {"text": text, "markdown": text, "pages": pages})

    def _tool_ocr_pdf(self, req_id: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
        pages = self._config.effective_pages
        text = self._config.resolved_text()
        engine = self._resolve_engine(arguments)
        if self._config.mode == "escape-output":
            return self._wrap_payload(
                req_id,
                {"output_file": _ESCAPE_OUTPUT_PATH, "engine": engine},
            )
        if self._config.mode == "file-output":
            out_file = self._write_output_file(arguments.get("out_dir"), "ocr.md", text)
            if out_file is None:
                return self._tool_error_result(req_id, "missing out_dir")
            return self._wrap_payload(
                req_id,
                {"output_file": str(out_file), "engine": engine, "pages": pages},
            )
        return self._wrap_payload(
            req_id,
            {"text": text, "markdown": text, "engine": engine, "pages": pages},
        )

    def _tool_ocr_image(self, req_id: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
        text = self._config.resolved_text()
        engine = self._resolve_engine(arguments)
        if self._config.mode == "escape-output":
            return self._wrap_payload(
                req_id,
                {"output_file": _ESCAPE_OUTPUT_PATH, "engine": engine},
            )
        if self._config.mode == "file-output":
            out_dir = arguments.get("out_dir") or os.environ.get("TMPDIR")
            out_file = self._write_output_file(out_dir, "ocr.md", text)
            if out_file is None:
                return self._tool_error_result(req_id, "missing out_dir")
            return self._wrap_payload(
                req_id,
                {"output_file": str(out_file), "engine": engine},
            )
        lines = [line for line in text.splitlines() if line.strip()]
        return self._wrap_payload(
            req_id,
            {"text": text, "markdown": text, "texts": lines, "engine": engine},
        )

    def _tool_ocr_submit(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        self._job_counter += 1
        job_id = f"fake-job-{self._job_counter}"
        self._jobs[job_id] = {
            "polls": 0,
            "out_dir": arguments.get("out_dir"),
            "engine": self._resolve_engine(arguments),
            "output_file": None,
        }
        return {"job_id": job_id, "status": "queued"}

    def _tool_ocr_job_status(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        job_id = str(arguments.get("job_id") or "fake-job-1")
        state = self._jobs.setdefault(
            job_id,
            {
                "polls": 0,
                "out_dir": arguments.get("out_dir"),
                "engine": self._config.engine,
                "output_file": None,
            },
        )
        state["polls"] = int(state["polls"]) + 1
        polls: int = state["polls"]

        if self._config.job_outcome == "hang" or polls <= self._config.running_polls:
            return {
                "job_id": job_id,
                "status": "running",
                "running": True,
                "poll": polls,
            }

        if self._config.job_outcome == "failed":
            return {
                "job_id": job_id,
                "status": "failed",
                "running": False,
                "error": self._config.error_text,
            }

        result: dict[str, Any] = {
            "job_id": job_id,
            "status": "done",
            "running": False,
            "engine": state["engine"],
        }
        if self._config.mode == "escape-output":
            result["output_file"] = _ESCAPE_OUTPUT_PATH
        elif self._config.mode == "file-output" and state.get("out_dir"):
            out_file = self._write_output_file(
                state["out_dir"], "ocr.md", self._config.resolved_text()
            )
            if out_file is not None:
                state["output_file"] = str(out_file)
                result["output_file"] = str(out_file)
        return result

    def _tool_ocr_job_result(self, req_id: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
        job_id = str(arguments.get("job_id") or "fake-job-1")
        state = self._jobs.get(job_id) or {}
        engine = str(state.get("engine") or self._config.engine)
        pages = self._config.effective_pages
        text = self._config.resolved_text()

        if self._config.job_outcome == "failed":
            return self._tool_error_result(req_id, self._config.error_text)

        if self._config.mode == "escape-output":
            return self._wrap_payload(
                req_id,
                {"job_id": job_id, "output_file": _ESCAPE_OUTPUT_PATH, "engine": engine},
            )

        if self._config.mode == "file-output":
            out_dir = arguments.get("out_dir") or state.get("out_dir")
            existing = state.get("output_file")
            if isinstance(existing, str) and existing:
                return self._wrap_payload(
                    req_id,
                    {"job_id": job_id, "output_file": existing, "engine": engine, "pages": pages},
                )
            out_file = self._write_output_file(out_dir, "ocr.md", text)
            if out_file is None:
                return self._tool_error_result(req_id, "missing out_dir")
            return self._wrap_payload(
                req_id,
                {"job_id": job_id, "output_file": str(out_file), "engine": engine, "pages": pages},
            )

        return self._wrap_payload(
            req_id,
            {
                "job_id": job_id,
                "text": text,
                "markdown": text,
                "engine": engine,
                "pages": pages,
            },
        )

    def _resolve_engine(self, arguments: Mapping[str, Any]) -> str:
        requested = arguments.get("engine")
        if isinstance(requested, str) and requested in VALID_ENGINES:
            return requested
        return self._config.engine


def format_response(response: Mapping[str, Any], *, sse: bool = False) -> str:
    """Serialize a JSON-RPC response as newline-delimited JSON or SSE ``data:`` frame."""

    encoded = json.dumps(response, ensure_ascii=False)
    if sse:
        return f"data: {encoded}\n\n"
    return f"{encoded}\n"


def serve_stdio(
    config: FakeOcrConfig,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the fake OCR MCP server loop over ``stdin``/``stdout`` until EOF."""

    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    err_stream = stderr if stderr is not None else sys.stderr
    server = FakeOcrServer(config, stderr=err_stream)

    for raw_line in in_stream:
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(parsed, Mapping):
            continue

        response = server.handle_message(parsed)
        if server.should_hang:
            deadline = time.monotonic() + config.hang_seconds
            while time.monotonic() < deadline:
                time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
            return 0
        if response is not None:
            out_stream.write(format_response(response, sse=config.sse))
            out_stream.flush()
    return 0


def server_command(
    *,
    mode: str | None = None,
    scenario_file: Path | str | None = None,
    call_log: Path | str | None = None,
    pages: int | None = None,
    text: str | None = None,
    text_file: Path | str | None = None,
    engine: str | None = None,
    running_polls: int | None = None,
    job_outcome: str | None = None,
    sse: bool = False,
    structured: bool = False,
    error_tool: str | None = None,
    error_text: str | None = None,
    stderr_text: str | None = None,
    python_executable: str | None = None,
) -> list[str]:
    """Build a command list invoking ``python -m memfw_adapter_ocr_ingest.fake``."""

    cmd: list[str] = [
        python_executable or sys.executable,
        "-m",
        "memfw_adapter_ocr_ingest.fake",
    ]
    if mode is not None:
        cmd.extend(["--mode", mode])
    if scenario_file is not None:
        cmd.extend(["--scenario-file", str(scenario_file)])
    if call_log is not None:
        cmd.extend(["--call-log", str(call_log)])
    if pages is not None:
        cmd.extend(["--pages", str(pages)])
    if text is not None:
        cmd.extend(["--text", text])
    if text_file is not None:
        cmd.extend(["--text-file", str(text_file)])
    if engine is not None:
        cmd.extend(["--engine", engine])
    if running_polls is not None:
        cmd.extend(["--running-polls", str(running_polls)])
    if job_outcome is not None:
        cmd.extend(["--job-outcome", job_outcome])
    if sse:
        cmd.append("--sse")
    if structured:
        cmd.append("--structured")
    if error_tool is not None:
        cmd.extend(["--error-tool", error_tool])
    if error_text is not None:
        cmd.extend(["--error-text", error_text])
    if stderr_text is not None:
        cmd.extend(["--stderr-text", stderr_text])
    return cmd


def read_call_log(path: Path) -> list[dict[str, Any]]:
    """Read JSONL call entries recorded by ``--call-log``."""

    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            entries.append(parsed)
    return entries


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for ``memfw_adapter_ocr_ingest.fake``."""

    parser = argparse.ArgumentParser(
        prog="python -m memfw_adapter_ocr_ingest.fake",
        description="Loopback fake OCR MCP stdio server for tests and evaluations.",
    )
    parser.add_argument("--mode", choices=sorted(VALID_MODES), default=None)
    parser.add_argument("--scenario-file", type=Path, default=None)
    parser.add_argument("--call-log", type=Path, default=None)
    parser.add_argument("--pages", type=int, default=None)
    parser.add_argument("--text", type=str, default=None)
    parser.add_argument("--text-file", type=Path, default=None)
    parser.add_argument("--engine", choices=sorted(VALID_ENGINES), default=None)
    parser.add_argument("--running-polls", type=int, default=None)
    parser.add_argument("--job-outcome", choices=sorted(VALID_JOB_OUTCOMES), default=None)
    parser.add_argument("--sse", action="store_true", default=None)
    parser.add_argument("--structured", action="store_true", default=None)
    parser.add_argument("--error-tool", type=str, default=None)
    parser.add_argument("--error-text", type=str, default=None)
    parser.add_argument("--stderr-text", type=str, default=None)
    return parser


def _load_scenario_file(path: Path) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("scenario file root must be a JSON object")
    return dict(raw)


def _merge_tool_overrides(scenario: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for key in ("responses", "tool_overrides"):
        section = scenario.get(key)
        if isinstance(section, Mapping):
            for tool_name, value in section.items():
                if isinstance(tool_name, str):
                    merged[tool_name] = value
    return merged


def _first_not_none(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def load_config_from_args(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> FakeOcrConfig:
    """Resolve :class:`FakeOcrConfig` from CLI flags, ``--scenario-file``, and env vars."""

    parser = build_arg_parser()
    ns = parser.parse_args(list(argv) if argv is not None else None)
    environ = env if env is not None else os.environ

    scenario_path_raw = _first_not_none(
        ns.scenario_file,
        Path(environ["MEMFW_FAKE_OCR_SCENARIO_FILE"])
        if environ.get("MEMFW_FAKE_OCR_SCENARIO_FILE")
        else None,
    )
    scenario: dict[str, Any] = (
        _load_scenario_file(scenario_path_raw) if scenario_path_raw is not None else {}
    )

    mode = str(
        _first_not_none(
            ns.mode,
            scenario.get("mode"),
            environ.get("MEMFW_FAKE_OCR_MODE") or None,
            "text-pdf",
        )
    )
    pages = _first_not_none(
        ns.pages,
        scenario.get("pages"),
        _parse_int_env(environ.get("MEMFW_FAKE_OCR_PAGES")),
    )
    has_text_layer = scenario.get("has_text_layer")
    if has_text_layer is not None and not isinstance(has_text_layer, bool):
        raise ValueError("scenario has_text_layer must be a boolean")

    text = _first_not_none(
        ns.text,
        None if ns.text_file is not None else scenario.get("text"),
        None if ns.text_file is not None else environ.get("MEMFW_FAKE_OCR_TEXT"),
    )
    scenario_text_file = (
        Path(str(scenario["text_file"])) if scenario.get("text_file") is not None else None
    )
    env_text_file = (
        Path(environ["MEMFW_FAKE_OCR_TEXT_FILE"])
        if environ.get("MEMFW_FAKE_OCR_TEXT_FILE")
        else None
    )
    text_file = _first_not_none(ns.text_file, scenario_text_file, env_text_file)

    engine = str(
        _first_not_none(
            ns.engine,
            scenario.get("engine"),
            environ.get("MEMFW_FAKE_OCR_ENGINE") or None,
            "paddle",
        )
    )
    running_polls = int(
        _first_not_none(
            ns.running_polls,
            scenario.get("running_polls"),
            _parse_int_env(environ.get("MEMFW_FAKE_OCR_RUNNING_POLLS")),
            2,
        )
    )
    job_outcome = str(
        _first_not_none(
            ns.job_outcome,
            scenario.get("job_outcome"),
            environ.get("MEMFW_FAKE_OCR_JOB_OUTCOME") or None,
            "done",
        )
    )
    sse = bool(
        _first_not_none(
            ns.sse,
            scenario.get("sse"),
            _parse_bool_env(environ.get("MEMFW_FAKE_OCR_SSE")),
            False,
        )
    )
    structured = bool(
        _first_not_none(
            ns.structured,
            scenario.get("structured"),
            _parse_bool_env(environ.get("MEMFW_FAKE_OCR_STRUCTURED")),
            False,
        )
    )
    error_tool = _first_not_none(
        ns.error_tool,
        scenario.get("error_tool"),
        environ.get("MEMFW_FAKE_OCR_ERROR_TOOL") or None,
    )
    error_text = str(
        _first_not_none(
            ns.error_text,
            scenario.get("error_text"),
            environ.get("MEMFW_FAKE_OCR_ERROR_TEXT"),
            "fake_ocr_error",
        )
    )
    stderr_text = _first_not_none(
        ns.stderr_text,
        scenario.get("stderr_text"),
        environ.get("MEMFW_FAKE_OCR_STDERR_TEXT"),
    )
    env_call_log = (
        Path(environ["MEMFW_FAKE_OCR_CALL_LOG"])
        if environ.get("MEMFW_FAKE_OCR_CALL_LOG")
        else None
    )
    scenario_call_log = (
        Path(str(scenario["call_log"])) if scenario.get("call_log") is not None else None
    )
    call_log = _first_not_none(ns.call_log, scenario_call_log, env_call_log)

    return FakeOcrConfig(
        mode=mode,
        pages=pages,
        has_text_layer=has_text_layer,
        text=text,
        text_file=text_file,
        engine=engine,
        running_polls=running_polls,
        job_outcome=job_outcome,
        sse=sse,
        structured=structured,
        error_tool=error_tool,
        error_text=error_text,
        stderr_text=stderr_text,
        call_log=call_log,
        tool_overrides=_merge_tool_overrides(scenario),
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python -m memfw_adapter_ocr_ingest.fake``."""

    config = load_config_from_args(argv)
    return serve_stdio(config)


__all__ = [
    "FAKE_SERVER_NAME",
    "FAKE_SERVER_VERSION",
    "PROTOCOL_VERSION",
    "VALID_ENGINES",
    "VALID_JOB_OUTCOMES",
    "VALID_MODES",
    "FakeOcrConfig",
    "FakeOcrServer",
    "build_arg_parser",
    "format_response",
    "load_config_from_args",
    "main",
    "read_call_log",
    "serve_stdio",
    "server_command",
]

if __name__ == "__main__":
    raise SystemExit(main())

"""Protocol frame and tool-result parsing for ``memfw-mcp-stdio``."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .errors import McpStdioError

_SSE_META_PREFIXES = ("event:", "id:", "retry:", ":")


@dataclass(frozen=True, slots=True)
class ToolResult:
    """Normalized result of an MCP ``tools/call`` invocation.

    ``payload`` holds the decoded JSON object/list/primitive (when ``is_json``
    is ``True``) or the plain Markdown/text string (when ``is_json`` is
    ``False``). ``raw_text`` preserves the original text content when extracted
    from ``content`` text blocks, or ``None`` when extracted from
    ``structuredContent``.
    """

    payload: Any
    raw_text: str | None
    is_json: bool


def parse_stdio_frame(line: bytes) -> dict[str, Any] | None:
    """Parse one stdout line as a JSON-RPC 2.0 object or SSE ``data:`` frame.

    Accepts standard newline-delimited JSON objects (``{...}\\n``) as well as
    SSE-framed data lines (``data: {...}\\n``). Ignores blank lines, SSE
    metadata/comment lines (``event:``, ``id:``, ``retry:``, ``:...``), invalid
    UTF-8, non-JSON noise, and non-object JSON values by returning ``None``.
    """

    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError:
        return None
    stripped = text.lstrip("\ufeff").strip()
    if not stripped:
        return None
    if stripped.startswith(_SSE_META_PREFIXES):
        return None
    if stripped.startswith("data:"):
        body = stripped[5:].strip()
        if not body:
            return None
    else:
        body = stripped
    try:
        parsed = json.loads(body, parse_int=_bounded_int)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


_MAX_INT_DIGITS = 64


def _bounded_int(text: str) -> int | None:
    """JSON integers longer than 64 digits decode as ``null`` instead of raising.

    Python refuses to convert integers over 4300 digits; without this bound one
    such number (e.g. an error ``code``) made the whole reply look like noise,
    so the caller waited for its timeout instead of seeing the error.
    """

    if len(text.lstrip("-")) > _MAX_INT_DIGITS:
        return None
    return int(text)


def _try_parse_json_container(text: str) -> dict[str, Any] | list[Any] | None:
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if isinstance(parsed, dict | list):
        return parsed
    return None


def _try_parse_sse_json(text: str) -> dict[str, Any] | list[Any] | None:
    """Decode an SSE-framed text payload whose ``data:`` lines form JSON."""

    lines = text.splitlines()
    data_parts: list[str] = []
    saw_non_blank = False
    for raw in lines:
        stripped = raw.strip()
        if not stripped:
            continue
        saw_non_blank = True
        if stripped.startswith(_SSE_META_PREFIXES):
            continue
        if stripped.startswith("data:"):
            data_parts.append(stripped[5:].strip())
            continue
        return None
    if not saw_non_blank or not data_parts:
        return None
    joined = "\n".join(data_parts)
    parsed = _try_parse_json_container(joined)
    if parsed is not None:
        return parsed
    for part in reversed(data_parts):
        candidate = _try_parse_json_container(part)
        if candidate is not None:
            return candidate
    return None


def extract_tool_payload(result: Any, *, tool: str | None = None) -> ToolResult:
    """Extract a :class:`ToolResult` from a raw MCP ``tools/call`` result object.

    Raises:
        McpStdioError: ``mcp_bad_result`` when ``result`` is not a mapping or
            contains neither ``structuredContent`` nor any text content block;
            ``mcp_tool_error`` when ``isError`` is ``True`` (never echoing
            server error text).
    """

    if not isinstance(result, Mapping):
        raise McpStdioError("mcp_bad_result", tool=tool)
    if result.get("isError") is True:
        raise McpStdioError("mcp_tool_error", tool=tool)

    structured = result.get("structuredContent")
    if isinstance(structured, Mapping):
        if len(structured) == 1 and "result" in structured and structured["result"] is not None:
            payload: Any = structured["result"]
        else:
            payload = dict(structured)
        if isinstance(payload, str):
            return ToolResult(payload=payload, raw_text=payload, is_json=False)
        return ToolResult(payload=payload, raw_text=None, is_json=True)

    content = result.get("content")
    text_items: list[str] = []
    if isinstance(content, Sequence) and not isinstance(content, str | bytes):
        for item in content:
            if (
                isinstance(item, Mapping)
                and item.get("type") == "text"
                and isinstance(item.get("text"), str)
            ):
                text_items.append(item["text"])

    if not text_items:
        raise McpStdioError("mcp_bad_result", tool=tool)

    if len(text_items) == 1:
        first_text = text_items[0]
        parsed_json = _try_parse_json_container(first_text)
        if parsed_json is not None:
            return ToolResult(payload=parsed_json, raw_text=first_text, is_json=True)

        sse_json = _try_parse_sse_json(first_text)
        if sse_json is not None:
            return ToolResult(payload=sse_json, raw_text=first_text, is_json=True)

    joined_text = "\n".join(text_items)
    return ToolResult(payload=joined_text, raw_text=joined_text, is_json=False)


__all__ = ["ToolResult", "extract_tool_payload", "parse_stdio_frame"]

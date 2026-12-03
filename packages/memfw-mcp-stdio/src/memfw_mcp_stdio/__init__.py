"""Shared, hardened MCP stdio client for ``memfw`` adapters."""

from __future__ import annotations

from .client import (
    FIXED_ENV,
    MAX_LINE_BYTES,
    MAX_SERVER_REQUESTS,
    PROTOCOL_VERSION,
    READ_QUEUE,
    WRITE_QUEUE,
    McpStdioClient,
    McpStdioConfig,
    create_mcp_client,
    scrub_child_env,
)
from .errors import ERROR_CODES, McpStdioError
from .parsing import ToolResult, extract_tool_payload, parse_stdio_frame

__version__ = "0.1.0"

__all__ = [
    "ERROR_CODES",
    "FIXED_ENV",
    "MAX_LINE_BYTES",
    "MAX_SERVER_REQUESTS",
    "PROTOCOL_VERSION",
    "READ_QUEUE",
    "WRITE_QUEUE",
    "McpStdioClient",
    "McpStdioConfig",
    "McpStdioError",
    "ToolResult",
    "__version__",
    "create_mcp_client",
    "extract_tool_payload",
    "parse_stdio_frame",
    "scrub_child_env",
]

"""Closed-vocabulary errors for ``memfw-mcp-stdio``."""

from __future__ import annotations

ERROR_CODES: frozenset[str] = frozenset(
    {
        "bad_mcp_command",
        "invalid_timeout",
        "mcp_start_failed",
        "mcp_timeout",
        "mcp_closed",
        "mcp_error",
        "mcp_tool_error",
        "mcp_bad_result",
        "mcp_message_too_large",
        "mcp_flood",
        "mcp_orphans",
        "mcp_not_started",
    }
)


class McpStdioError(RuntimeError):
    """MCP stdio client failure carrying only a closed-vocabulary reason code.

    ``code`` is strictly one of :data:`ERROR_CODES` and never embeds raw server
    error messages, credentials, document contents, or file paths. Optional
    structured attributes ``tool`` and ``rpc_code`` record the failing tool
    name and numeric JSON-RPC error code without altering ``str(exc)``.
    """

    def __init__(
        self,
        code: str,
        *,
        tool: str | None = None,
        rpc_code: int | None = None,
    ) -> None:
        if code not in ERROR_CODES:
            raise ValueError("unknown_mcp_error_code")
        super().__init__(code)
        self.code = code
        self.tool: str | None = tool if isinstance(tool, str) and tool else None
        self.rpc_code: int | None = rpc_code if type(rpc_code) is int else None


__all__ = ["ERROR_CODES", "McpStdioError"]

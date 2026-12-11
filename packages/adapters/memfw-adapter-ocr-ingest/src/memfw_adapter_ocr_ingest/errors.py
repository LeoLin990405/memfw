"""Closed-vocabulary error types and reason codes for memfw-adapter-ocr-ingest."""

from __future__ import annotations

import re
from typing import Final

from memfw_mcp_stdio import ERROR_CODES as _MCP_ERROR_CODES

# Usage / CLI / config errors (exit code 2)
INVALID_ID: Final[str] = "invalid_id"
INVALID_PRIVACY: Final[str] = "invalid_privacy"
UNSUPPORTED_TYPE: Final[str] = "unsupported_type"
INVALID_CONFIG: Final[str] = "invalid_config"
NOT_IMPLEMENTED: Final[str] = "not_implemented"

# Business / path-safety / candidate / ledger / OCR refusals (exit code 1)
NOT_FOUND: Final[str] = "not_found"
TARGET_EXISTS: Final[str] = "target_exists"
TARGET_MODIFIED: Final[str] = "target_modified"
PUBLISH_CONFLICT: Final[str] = "publish_conflict"
PUBLISH_IN_PROGRESS: Final[str] = "publish_in_progress"
UNSAFE_DEST: Final[str] = "unsafe_dest"
UNSAFE_VAULT: Final[str] = "unsafe_vault"
UNSAFE_CANDIDATE: Final[str] = "unsafe_candidate"
INVALID_CANDIDATE: Final[str] = "invalid_candidate"
QUEUE_OVERLAPS_NOTES: Final[str] = "queue_overlaps_notes"
LOCK_TIMEOUT: Final[str] = "lock_timeout"
SOURCE_CHANGED: Final[str] = "source_changed"
INVALID_LEDGER: Final[str] = "invalid_ledger"
FILE_NOT_FOUND: Final[str] = "file_not_found"
UNREADABLE_FILE: Final[str] = "unreadable_file"
TOOL_ERROR: Final[str] = "tool_error"
OCR_FAILED: Final[str] = "ocr_failed"
JOB_TIMEOUT: Final[str] = "job_timeout"
BAD_TOOL_RESULT: Final[str] = "bad_tool_result"
INTERNAL_ERROR: Final[str] = "internal_error"

# Canonical aliases for backward compatibility with internal callers/tests
CANDIDATE_NOT_FOUND: Final[str] = NOT_FOUND
INVALID_CANDIDATE_ID: Final[str] = INVALID_ID
JOB_FAILED: Final[str] = OCR_FAILED

REASON_EXIT_CODES: Final[dict[str, int]] = {
    INVALID_ID: 2,
    INVALID_PRIVACY: 2,
    UNSUPPORTED_TYPE: 2,
    INVALID_CONFIG: 2,
    NOT_IMPLEMENTED: 2,
    NOT_FOUND: 1,
    TARGET_EXISTS: 1,
    TARGET_MODIFIED: 1,
    PUBLISH_CONFLICT: 1,
    PUBLISH_IN_PROGRESS: 1,
    UNSAFE_DEST: 1,
    UNSAFE_VAULT: 1,
    UNSAFE_CANDIDATE: 1,
    INVALID_CANDIDATE: 1,
    QUEUE_OVERLAPS_NOTES: 1,
    LOCK_TIMEOUT: 1,
    SOURCE_CHANGED: 1,
    INVALID_LEDGER: 1,
    FILE_NOT_FOUND: 2,
    UNREADABLE_FILE: 2,
    TOOL_ERROR: 1,
    OCR_FAILED: 1,
    JOB_TIMEOUT: 1,
    BAD_TOOL_RESULT: 1,
    INTERNAL_ERROR: 1,
    **{code: 1 for code in _MCP_ERROR_CODES},
}

CLOSED_REASON_CODES: Final[frozenset[str]] = frozenset(REASON_EXIT_CODES)

_SAFE_TOOL_RE: Final[re.Pattern[str]] = re.compile(r"\A[A-Za-z0-9_.-]{1,64}\Z")


def _sanitize_tool_name(tool: str | None) -> str | None:
    if isinstance(tool, str) and _SAFE_TOOL_RE.match(tool):
        return tool
    return None


_MAX_RPC_CODE: Final[int] = 2**63 - 1


def _sanitize_rpc_code(rpc_code: int | None) -> int | None:
    # JSON-RPC codes are small integers; a longer one is dropped from the error
    # line rather than printed digit by digit (M-5).
    if (
        not isinstance(rpc_code, bool)
        and isinstance(rpc_code, int)
        and -_MAX_RPC_CODE - 1 <= rpc_code <= _MAX_RPC_CODE
    ):
        return rpc_code
    return None


def _sanitize_replaces(replaces: str | None) -> str | None:
    if not isinstance(replaces, str) or not replaces:
        return None
    if replaces.startswith("/") or any(ch in replaces for ch in ("\x00", "\n", "\r", "\t")):
        return None
    return replaces


class OcrIngestError(RuntimeError):
    """Fail-closed error carrying only a closed-vocabulary reason code and safe metadata.

    Never embeds document text, secrets, or physical filesystem paths.
    """

    def __init__(
        self,
        code: str,
        exit_code: int | None = None,
        *,
        replaces: str | None = None,
        tool: str | None = None,
        rpc_code: int | None = None,
    ) -> None:
        safe_code = code if code in CLOSED_REASON_CODES else INTERNAL_ERROR
        resolved_exit = (
            REASON_EXIT_CODES.get(safe_code, 1) if exit_code is None else int(exit_code)
        )
        super().__init__(safe_code)
        self.code = safe_code
        self.exit_code = resolved_exit
        self.replaces = _sanitize_replaces(replaces)
        self.tool = _sanitize_tool_name(tool)
        self.rpc_code = _sanitize_rpc_code(rpc_code)

    def format_stderr_line(self) -> str:
        """Format the single-line plain-text stderr message required by O2 spec."""

        parts = [f"error: {self.code}"]
        if self.replaces is not None:
            parts.append(f"replaces={self.replaces}")
        if self.tool is not None:
            parts.append(f"tool={self.tool}")
        if self.rpc_code is not None:
            parts.append(f"code={self.rpc_code}")
        return " ".join(parts)


__all__ = [
    "BAD_TOOL_RESULT",
    "CANDIDATE_NOT_FOUND",
    "CLOSED_REASON_CODES",
    "FILE_NOT_FOUND",
    "INTERNAL_ERROR",
    "INVALID_CANDIDATE",
    "INVALID_CANDIDATE_ID",
    "INVALID_CONFIG",
    "INVALID_ID",
    "INVALID_LEDGER",
    "INVALID_PRIVACY",
    "JOB_FAILED",
    "JOB_TIMEOUT",
    "LOCK_TIMEOUT",
    "NOT_FOUND",
    "NOT_IMPLEMENTED",
    "OCR_FAILED",
    "PUBLISH_CONFLICT",
    "QUEUE_OVERLAPS_NOTES",
    "REASON_EXIT_CODES",
    "SOURCE_CHANGED",
    "TARGET_EXISTS",
    "TARGET_MODIFIED",
    "TOOL_ERROR",
    "UNREADABLE_FILE",
    "UNSAFE_CANDIDATE",
    "UNSAFE_DEST",
    "UNSAFE_VAULT",
    "UNSUPPORTED_TYPE",
    "OcrIngestError",
]

"""Closed-vocabulary error types and reason codes for memfw-adapter-ocr-ingest."""

from __future__ import annotations

from typing import Final

from memfw_mcp_stdio import ERROR_CODES as _MCP_ERROR_CODES

UNSUPPORTED_TYPE: Final[str] = "unsupported_type"
INVALID_PRIVACY: Final[str] = "invalid_privacy"
INVALID_CONFIG: Final[str] = "invalid_config"
UNSAFE_DEST: Final[str] = "unsafe_dest"
TARGET_MODIFIED: Final[str] = "target_modified"
CANDIDATE_NOT_FOUND: Final[str] = "candidate_not_found"
INVALID_CANDIDATE: Final[str] = "invalid_candidate"
INVALID_CANDIDATE_ID: Final[str] = "invalid_candidate_id"
FILE_NOT_FOUND: Final[str] = "file_not_found"
UNREADABLE_FILE: Final[str] = "unreadable_file"
JOB_FAILED: Final[str] = "job_failed"
JOB_TIMEOUT: Final[str] = "job_timeout"
LOCK_TIMEOUT: Final[str] = "lock_timeout"
INVALID_LEDGER: Final[str] = "invalid_ledger"
NOT_IMPLEMENTED: Final[str] = "not_implemented"
INTERNAL_ERROR: Final[str] = "internal_error"

REASON_EXIT_CODES: Final[dict[str, int]] = {
    UNSUPPORTED_TYPE: 2,
    INVALID_PRIVACY: 2,
    INVALID_CONFIG: 2,
    UNSAFE_DEST: 2,
    TARGET_MODIFIED: 1,
    CANDIDATE_NOT_FOUND: 2,
    INVALID_CANDIDATE: 2,
    INVALID_CANDIDATE_ID: 2,
    FILE_NOT_FOUND: 2,
    UNREADABLE_FILE: 2,
    JOB_FAILED: 1,
    JOB_TIMEOUT: 1,
    LOCK_TIMEOUT: 1,
    INVALID_LEDGER: 1,
    NOT_IMPLEMENTED: 2,
    INTERNAL_ERROR: 1,
    **{code: 1 for code in _MCP_ERROR_CODES},
}

CLOSED_REASON_CODES: Final[frozenset[str]] = frozenset(REASON_EXIT_CODES)


class OcrIngestError(RuntimeError):
    """Fail-closed error carrying only a closed-vocabulary reason code.

    Never embeds document text, secrets, or physical paths.
    """

    def __init__(self, code: str, exit_code: int = 1) -> None:
        safe_code = code if code in CLOSED_REASON_CODES else INTERNAL_ERROR
        super().__init__(safe_code)
        self.code = safe_code
        self.exit_code = exit_code


__all__ = [
    "CANDIDATE_NOT_FOUND",
    "CLOSED_REASON_CODES",
    "FILE_NOT_FOUND",
    "INTERNAL_ERROR",
    "INVALID_CANDIDATE",
    "INVALID_CANDIDATE_ID",
    "INVALID_CONFIG",
    "INVALID_LEDGER",
    "INVALID_PRIVACY",
    "JOB_FAILED",
    "JOB_TIMEOUT",
    "LOCK_TIMEOUT",
    "NOT_IMPLEMENTED",
    "OcrIngestError",
    "REASON_EXIT_CODES",
    "TARGET_MODIFIED",
    "UNREADABLE_FILE",
    "UNSAFE_DEST",
    "UNSUPPORTED_TYPE",
]

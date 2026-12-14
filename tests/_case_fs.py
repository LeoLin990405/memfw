"""Strictness toggle for tests that require a case-insensitive filesystem.

Tests that spell a vault or store directory in multiple letter cases rely on
the volume resolving them to one directory. On a case-sensitive volume (such as
Linux CI) that precondition cannot be met, so by default those tests skip with a
reason; setting ``MEMFW_REQUIRE_CASE_INSENSITIVE_FS=1`` turns the skip into a
failure so local macOS APFS or strict runs cannot silently skip them.
"""

from __future__ import annotations

import os
from typing import NoReturn

import pytest

CASE_FS_STRICT_ENV = "MEMFW_REQUIRE_CASE_INSENSITIVE_FS"


def skip_or_fail_case_insensitive(reason: str) -> NoReturn:
    """Skip by default, or fail when ``MEMFW_REQUIRE_CASE_INSENSITIVE_FS=1``."""

    if os.environ.get(CASE_FS_STRICT_ENV, "").strip() == "1":
        pytest.fail(
            f"{reason} ({CASE_FS_STRICT_ENV}=1 requires a case-insensitive filesystem)",
            pytrace=False,
        )
    pytest.skip(f"{reason} (set {CASE_FS_STRICT_ENV}=1 to fail instead of skipping)")

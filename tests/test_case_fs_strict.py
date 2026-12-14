"""Tests for ``tests/_case_fs.py`` strictness switch behaviour."""

from __future__ import annotations

import re

import pytest

from tests._case_fs import CASE_FS_STRICT_ENV, skip_or_fail_case_insensitive

_ABS_PATH_RE = re.compile(r"(?:^|\s)(?:/[^\s]*|[A-Za-z]:[/\\][^\s]*)")


def _assert_clean_message(msg: str, reason: str) -> None:
    assert CASE_FS_STRICT_ENV == "MEMFW_REQUIRE_CASE_INSENSITIVE_FS"
    assert CASE_FS_STRICT_ENV in msg
    assert reason in msg
    assert not _ABS_PATH_RE.search(msg), msg
    assert "/" not in msg and "\\" not in msg, msg


@pytest.mark.parametrize("raw_value", [None, "0", "", "true", "yes"])
def test_skip_or_fail_skips_when_switch_not_one(
    monkeypatch: pytest.MonkeyPatch, raw_value: str | None
) -> None:
    if raw_value is None:
        monkeypatch.delenv(CASE_FS_STRICT_ENV, raising=False)
    else:
        monkeypatch.setenv(CASE_FS_STRICT_ENV, raw_value)

    reason = "filesystem is case-sensitive"
    with pytest.raises(pytest.skip.Exception) as exc_info:
        skip_or_fail_case_insensitive(reason)

    _assert_clean_message(str(exc_info.value), reason)


@pytest.mark.parametrize("raw_value", ["1", " 1 "])
def test_skip_or_fail_fails_when_switch_is_one(
    monkeypatch: pytest.MonkeyPatch, raw_value: str
) -> None:
    monkeypatch.setenv(CASE_FS_STRICT_ENV, raw_value)

    reason = "filesystem is case-sensitive"
    try:
        skip_or_fail_case_insensitive(reason)
    except pytest.skip.Exception as exc:
        pytest.fail(f"expected Failed outcome, got Skipped: {exc}")
    except pytest.fail.Exception as exc:
        assert exc.pytrace is False
        _assert_clean_message(str(exc), reason)
    else:
        pytest.fail("expected Failed outcome, but returned normally")

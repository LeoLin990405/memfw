"""Requirement: 新鲜派生库下默认态不变 (2 scenarios)."""

from __future__ import annotations

import pytest
from _support import (
    ENTRIES,
    TITLE_SH,
    TITLE_SH_NEW,
    CliRun,
    Request,
    assert_same_as_reference,
    comparable_cli,
    observe,
    under_test,
)

SUBJECTS = ["m-pub", "m-sh", "m-priv", "m-nonexist"]
LIMITS = [1, 10, 50]
MATRIX = [Request(subject, limit) for subject in SUBJECTS for limit in LIMITS]


@pytest.mark.parametrize("entry", ENTRIES)
def test_r9_s1_fresh_database_golden(scenes, refs, entry: str) -> None:
    """Requirement: 新鲜派生库下默认态不变
    Scenario: 新鲜派生库金样

    The golden is the v0.8.2 response to every (subject, limit) pair, recorded
    on the same fixture bytes in the same session; the build under test runs
    with the default vault.yaml.
    """

    outcomes = assert_same_as_reference(scenes.standard(), entry, MATRIX, refs.v082())
    assert len(outcomes) == len(SUBJECTS) * len(LIMITS)


def _golden_bytes(outcome: object, install) -> bytes:
    if isinstance(outcome, CliRun):
        code, stdout, stderr = comparable_cli(outcome, install)
        return f"{code}\n".encode() + stdout + b"\n--stderr--\n" + stderr
    return outcome.normalized.encode("utf-8")  # type: ignore[attr-defined]


@pytest.mark.parametrize("entry", ENTRIES)
def test_r9_s2_stale_title_is_the_only_difference(scenes, refs, entry: str) -> None:
    """Requirement: 新鲜派生库下默认态不变
    Scenario: 差异只限于过期标题

    Golden: v0.8.2 on the fresh database.  Then only m-sh's title changes in
    the vault (database not rebuilt; the derived bytes are identical).  The
    only allowed difference is m-sh's ``title``: golden bytes with the old title
    replaced by the new one must equal the response under test.
    """

    reference = refs.v082()
    golden, _ = observe(scenes.standard(), entry, MATRIX, install=reference)
    stale = scenes.stale()
    stale.reset()
    scenes.standard().reset()
    assert stale.db.read_bytes() == scenes.standard().db.read_bytes(), (
        "FIXTURE: the stale scene must keep the fresh database bytes"
    )
    current, _ = observe(stale, entry, MATRIX)
    changed = 0
    for request, before, after in zip(MATRIX, golden, current, strict=True):
        expected = _golden_bytes(before, reference)
        occurrences = expected.count(TITLE_SH.encode("utf-8"))
        assert occurrences <= 1, f"FIXTURE: {TITLE_SH} occurs {occurrences} times: {expected!r}"
        changed += occurrences
        expected = expected.replace(TITLE_SH.encode("utf-8"), TITLE_SH_NEW.encode("utf-8"))
        assert _golden_bytes(after, under_test()) == expected, (
            f"[{entry}] {request}: the response may differ from the golden only in m-sh's title\n"
            f"golden:     {_golden_bytes(before, reference)!r}\n"
            f"under test: {_golden_bytes(after, under_test())!r}"
        )
    assert changed > 0, "FIXTURE: m-sh's title appears in no golden response"

"""pytest fixtures and golden assertions of the ``unify-sqlite-snapshot`` suite.

No ``conftest.py``: several suites under ``tests/acceptance`` share pytest's
default ``prepend`` import mode, so helpers carry a suite prefix and test
modules import the fixtures explicitly
(``from sqlitesnap_fixtures import template_base as template_base``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import sqlitesnap_support as support
from sqlitesnap_golden import GOLDEN


@pytest.fixture(scope="module")
def template_base(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Where the synthetic graph vault is built once per test module."""

    return tmp_path_factory.mktemp("sqlitesnap-template")


def measure(case_id: str, tmp_path: Path, template_base: Path) -> support.Measured:
    """Build and measure ``case_id``; a broken fixture is an error, not a red."""

    try:
        return support.run_case(case_id, tmp_path / "case", template_base)
    except support.SetupError as exc:  # pragma: no cover - fixture failure
        pytest.fail(f"fixture of {case_id} could not be built: {exc}", pytrace=False)


def assert_golden(case_id: str, measured: support.Measured) -> None:
    """The measurement equals the ``v0.8.2`` golden, field by field."""

    expected = GOLDEN.get(case_id)
    assert expected is not None, f"no golden recorded for {case_id}; run record_goldens.py"
    actual = measured.golden
    assert sorted(actual) == sorted(expected), (
        f"{case_id}: golden fields {sorted(expected)} != measured fields {sorted(actual)}"
    )
    for field in sorted(expected):
        if actual[field] != expected[field]:
            raise AssertionError(
                f"{case_id} [{field}] differs from the v0.8.2 golden\n"
                + support.diff_lines(
                    json.dumps(expected[field], ensure_ascii=False, sort_keys=True),
                    json.dumps(actual[field], ensure_ascii=False, sort_keys=True),
                )
            )


def golden_payload(case_id: str) -> dict[str, Any]:
    """The decoded ``graph health`` stdout stored in the golden of ``case_id``."""

    payload = json.loads(GOLDEN[case_id]["stdout"])
    assert isinstance(payload, dict)
    return payload


def assert_no_leaks(text: str, secrets: list[str], *, where: str) -> None:
    """No path of the fixture and no SQLite detail / traceback in ``text``."""

    for secret in secrets:
        assert secret not in text, f"{where} leaks the path {secret!r}: {text[:800]!r}"
    lowered = text.lower()
    for needle in support.SQLITE_DETAIL_NEEDLES:
        assert needle not in lowered, f"{where} carries {needle!r}: {text[:800]!r}"

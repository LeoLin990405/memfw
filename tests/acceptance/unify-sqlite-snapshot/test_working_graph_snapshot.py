"""Requirement: 工作图快照读的结果不变 (card ``agy-083-sqlitesnap``).

The read-only working-graph entries (MCP ``working_read``, ``memory_context``
v2 with the ``working`` slot, ``conversations_handoff`` with the working graph
attached, and the CLI ``memfw working read``) must answer as on ``v0.8.2`` on
a WAL-mode store and on a 0400 store, and must not create or change any file
(``working/``, the data root and the vault are inventoried around the calls
in ``sqlitesnap_support.measure_working``: names, sizes, modes, mtimes,
contents).  An untrusted store is ``store_unavailable`` without paths or a
traceback.

The ``WorkingTimeoutError`` deadline requirement of the card is not here:
ruling Q4 adds no test hook, so it is proven by the developer's unit tests
and the audit's mutation run.  All tests here are regression goldens, green
on ``v0.8.2`` by design (red-green exclusion list, README.md).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import sqlitesnap_support as support
from sqlitesnap_fixtures import assert_golden, assert_no_leaks, measure

_NODE_IDS = [op["id"] for op in support.SEED_OPS]


def _slot(payload: dict[str, Any], name: str) -> dict[str, Any]:
    for slot in payload.get("slots") or []:
        if slot.get("name") == name:
            return slot
    raise AssertionError(f"slot {name!r} missing: {payload!r}")


def _assert_reads_ok(measured: support.Measured) -> None:
    errors = measured.facts["errors"]
    payloads = measured.facts["payloads"]
    texts = measured.facts["texts"]
    for key in errors:
        assert errors[key] is False, f"{key} failed: {texts[key][:800]!r}"
    read = payloads["working_read"]
    assert [node["id"] for node in read["nodes"]] == _NODE_IDS, read
    slot = _slot(payloads["memory_context_working"], "working")
    assert slot.get("degraded") is None, slot
    assert [entry["id"] for entry in slot["entries"]] == [f"working:{i}" for i in _NODE_IDS]
    attached = payloads["conversations_handoff"].get("working_graph")
    assert isinstance(attached, dict), payloads["conversations_handoff"]
    assert [node["id"] for node in attached["nodes"]] == _NODE_IDS, attached
    cli = measured.facts["cli"]
    assert cli.returncode == 0, cli.describe()


def _expected_files(measured: support.Measured, *suffixes: str) -> list[str]:
    store = Path(measured.facts["secrets"][0]).name
    return sorted([store, *(f"{store}{suffix}" for suffix in suffixes)])


def test_scenario_wal_store_without_side_files(tmp_path: Path) -> None:
    """Requirement: 工作图快照读的结果不变

    Scenario: WAL 模式存储 (checkpointed, no ``-wal`` / ``-shm``)
    """

    case_id = "working/wal/no_sidecars"
    measured = measure(case_id, tmp_path, tmp_path / "unused-template")
    assert_golden(case_id, measured)
    _assert_reads_ok(measured)
    assert measured.facts["working_files"] == _expected_files(measured)


def test_scenario_wal_store_with_side_files(tmp_path: Path) -> None:
    """Requirement: 工作图快照读的结果不变

    Scenario: WAL 模式存储 (checkpointed, ``-wal`` / ``-shm`` left in place)
    """

    case_id = "working/wal/with_sidecars"
    measured = measure(case_id, tmp_path, tmp_path / "unused-template")
    assert_golden(case_id, measured)
    _assert_reads_ok(measured)
    assert measured.facts["working_files"] == _expected_files(measured, "-shm", "-wal")


def test_scenario_store_mode_0400(tmp_path: Path) -> None:
    """Requirement: 工作图快照读的结果不变

    Scenario: 0400 存储
    """

    case_id = "working/mode_0400"
    measured = measure(case_id, tmp_path, tmp_path / "unused-template")
    assert_golden(case_id, measured)
    _assert_reads_ok(measured)
    # No -wal, -shm or temporary file next to the read-only store.
    assert measured.facts["working_files"] == _expected_files(measured)


def _assert_unavailable(measured: support.Measured) -> None:
    text = measured.facts["texts"]["working_read"]
    assert measured.facts["errors"]["working_read"] is True, text
    assert "store_unavailable" in text, text
    assert "traceback" not in text.lower(), text
    assert_no_leaks(text, measured.facts["secrets"], where="working_read")
    cli = measured.facts["cli"]
    assert cli.returncode != 0, cli.describe()
    assert "store_unavailable" in cli.stderr, cli.describe()
    assert_no_leaks(cli.stdout + cli.stderr, measured.facts["secrets"], where="memfw working read")


def test_scenario_untrusted_store_symlink(tmp_path: Path) -> None:
    """Requirement: 工作图快照读的结果不变

    Scenario: 存储不可信 (store replaced by a symlink after the WAL switch)
    """

    case_id = "working/untrusted/symlink"
    measured = measure(case_id, tmp_path, tmp_path / "unused-template")
    assert_golden(case_id, measured)
    _assert_unavailable(measured)


def test_scenario_untrusted_store_foreign_sqlite(tmp_path: Path) -> None:
    """Requirement: 工作图快照读的结果不变

    Scenario: 存储不可信 (store replaced by a foreign WAL-mode SQLite file)
    """

    case_id = "working/untrusted/foreign"
    measured = measure(case_id, tmp_path, tmp_path / "unused-template")
    assert_golden(case_id, measured)
    _assert_unavailable(measured)

"""Self-checks of the suite's own goldens and normalisation (device checks).

These tests check the test device, not the product; they are green on every
commit and belong to the red-green exclusion list (CONVENTIONS §6.1,
"测试装置自检文件").
"""

from __future__ import annotations

import getpass
import json
import socket

import sqlitesnap_support as support
from sqlitesnap_golden import GOLDEN, RECORDED


def test_golden_covers_exactly_the_case_registry() -> None:
    assert sorted(GOLDEN) == sorted(support.all_case_ids()), (
        f"missing={sorted(set(support.all_case_ids()) - set(GOLDEN))} "
        f"extra={sorted(set(GOLDEN) - set(support.all_case_ids()))}"
    )


def test_golden_was_recorded_on_the_base_commit() -> None:
    assert RECORDED["ref"] == "v0.8.2", RECORDED
    assert RECORDED["commit"] == "4438e615a4101b458a3a5213ad396710e2806d48", RECORDED
    assert RECORDED["cases"] == len(GOLDEN), RECORDED


def test_golden_has_no_unstable_or_host_specific_values() -> None:
    host = (socket.gethostname(), getpass.getuser())
    problems = {
        case_id: support.golden_leaks(json.dumps(value, ensure_ascii=False), host)
        for case_id, value in GOLDEN.items()
    }
    assert not {key: value for key, value in problems.items() if value}, problems


def test_normalisation_masks_only_the_documented_fields() -> None:
    placeholders = support.Placeholders()
    placeholders.add("/synthetic/work-root", "<WORK>")
    raw = (
        '{"projected_at": "2026-12-15T06:53:36.163765Z", "path": "/synthetic/work-root/x",'
        ' "ts": "2026-01-05T10:00:00Z", "edges": 31}'
    )
    assert support.normalize_text(raw, placeholders) == (
        '{"projected_at": "<ts>", "path": "<WORK>/x", "ts": "2026-01-05T10:00:00Z", "edges": 31}'
    )
    value = {
        "generated_at": "2026-12-15T06:53:36Z",
        "nodes": [{"created_at": "2026-12-15T06:53:36+00:00", "id": "g1"}],
        "elapsed_ms": 12.5,
        "count_ms": "not a number",
        "ts": "2026-01-05T10:00:00Z",
    }
    assert support.normalize_value(value) == {
        "generated_at": "<generated_at>",
        "nodes": [{"created_at": "<created_at>", "id": "g1"}],
        "elapsed_ms": 0,
        "count_ms": "not a number",
        "ts": "2026-01-05T10:00:00Z",
    }


def test_every_card_scenario_has_cases() -> None:
    ids = support.all_case_ids()
    for prefix in (
        "graph/normal/",
        "graph/writer/",
        "graph/stray_wal/",
        "graph/bad_file/",
        "working/wal/",
        "working/mode_0400",
        "working/untrusted/",
    ):
        assert any(case.startswith(prefix) for case in ids), prefix
    # Card: five journal modes plus WAL+EXCLUSIVE, five stray-WAL variants,
    # four bad-file variants -- each for both projections.
    assert len([c for c in ids if c.startswith("graph/writer/")]) == 12
    assert len([c for c in ids if c.startswith("graph/stray_wal/")]) == 10
    assert len([c for c in ids if c.startswith("graph/bad_file/")]) == 8

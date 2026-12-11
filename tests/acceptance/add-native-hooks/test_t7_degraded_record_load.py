"""规划方裁定 Q31 -- the degraded record survives parallel load (opt-in acceptance item).

Requirement ``degraded 记录``: 「每次降级，运行时命令 SHALL 往 ``<state-
dir>/degraded.jsonl`` 追加一行 JSON」. rev9 saw 27 of 24,300 records
missing with 12 parallel processes (report §7). Q31 fixes the
acceptance result: with 12 processes in parallel and at least 24,000
runs in all, not one record is missing, and after every run ``<state-
dir>`` holds no ``*.tmp`` (dot-files included).

The ruling says not to make it a pytest that jitters with the machine; so this item only runs
when ``ANH_LOAD_PROBE=1`` is set (it takes tens of minutes) and is otherwise skipped with that
reason.  ``ANH_LOAD_PROBE_PARALLEL`` / ``ANH_LOAD_PROBE_RUNS`` may raise (never lower) the
12 × 2000 the ruling asks for.  The work is done by ``anh_probe_degraded_record.py``, which can
also be run on its own (the T6 report quotes its raw JSON).
"""

from __future__ import annotations

import json
import os

import anh_probe_degraded_record as probe
import pytest

PARALLEL = max(12, int(os.environ.get("ANH_LOAD_PROBE_PARALLEL", "12")))
RUNS = max(2000, int(os.environ.get("ANH_LOAD_PROBE_RUNS", "2000")))


@pytest.mark.skipif(
    os.environ.get("ANH_LOAD_PROBE") != "1",
    reason="规划方裁定 Q31 load probe: set ANH_LOAD_PROBE=1 (12 processes x 2000 runs)",
)
def test_degraded_record_survives_parallel_load() -> None:
    """
    Requirement: degraded 记录
    Scenario: 记一行只含元数据
    """
    report = probe.run_parallel(PARALLEL, RUNS)
    text = json.dumps(report, ensure_ascii=False, indent=1)
    assert report["runs"] >= 24_000, f"test bug: fewer than 24,000 runs:\n{text}"
    assert not report["broken_batches"], f"a probe process broke:\n{text}"
    assert report["other_odd_runs"] == 0, f"runs that did not degrade with bad_args:\n{text}"
    assert report["missing_record"] == 0, (
        f"degraded runs without their record (规划方裁定 Q31: 0 allowed):\n{text}"
    )
    assert report["tmp_leftovers"] == 0, (
        f"runs that left *.tmp under <state-dir> (规划方裁定 Q22 / Q31):\n{text}"
    )

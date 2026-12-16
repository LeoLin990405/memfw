"""Requirement: 判定路径邻居读取有上限 (3 scenarios)."""

from __future__ import annotations

import os
import statistics

import pytest
from _support import (
    REMOTE,
    assert_cli_error,
    assert_same_cli,
    parse_related,
    related_cli,
    run_cli,
    under_test,
)


def _hub_command(vault, install=None):
    """The scenario's literal command, run in the vault (default --related-db)."""

    return run_cli(
        "memory-related",
        "m-hub",
        "--limit",
        "10",
        install=install,
        cwd=vault,
        env={"MEMFW_MCP_CLEARANCE": REMOTE},
    )


def _ranked_listing(vault) -> list[dict]:
    """Every neighbour of m-hub through the undecided path (no clearance).

    That path prints the derived rows unfiltered with their scores; the order
    the spec defines is recomputed here: (-score, source, id).
    """

    run = related_cli("m-hub", vault=vault, clearance=None, limit=100000)
    rows = parse_related(run)["related"]
    return sorted(rows, key=lambda row: (-row["score"], row["source"], row["id"]))


@pytest.mark.load_sensitive
def test_r6_s1_two_thousand_neighbours(scenes, refs) -> None:
    """Requirement: 判定路径邻居读取有上限
    Scenario: 2,000 个邻居 (类别：时序, load_sensitive)

    Three runs on v0.8.2 and three on the build under test, interleaved so a
    load spike hits both sides alike; outputs are compared byte for byte and
    the median of the build under test must be at most half of v0.8.2's.
    """

    reference = refs.v082()
    scene = scenes.hub2000()
    vault = scene.reset()
    listing = _ranked_listing(vault)
    assert len(listing) == 2000, f"FIXTURE: m-hub has {len(listing)} neighbours"
    # Warm both installs once so neither pays for bytecode compilation.
    _hub_command(vault, install=reference)
    _hub_command(vault)
    ref_times: list[float] = []
    cur_times: list[float] = []
    for _ in range(3):
        ref_run = _hub_command(vault, install=reference)
        cur_run = _hub_command(vault)
        assert_same_cli(ref_run, reference, cur_run)
        ref_times.append(ref_run.seconds)
        cur_times.append(cur_run.seconds)
    payload = parse_related(cur_run)
    assert len(payload["related"]) == 10, payload
    ref_median = statistics.median(ref_times)
    cur_median = statistics.median(cur_times)
    load1 = os.getloadavg()[0]
    print(
        f"\n2000-neighbour timing: v0.8.2 {sorted(ref_times)} median {ref_median:.3f}s; "
        f"{under_test().name} {sorted(cur_times)} median {cur_median:.3f}s; load1 {load1:.1f}"
    )
    assert cur_median <= ref_median / 2, (
        f"median {cur_median:.3f}s is more than half of v0.8.2's {ref_median:.3f}s "
        f"(runs {cur_times} vs {ref_times}, load1 {load1:.1f})"
    )


def test_r6_s2_withheld_best_neighbours_are_skipped(scenes) -> None:
    """Requirement: 判定路径邻居读取有上限
    Scenario: 高分邻居被扣时继续往下读
    """

    scene = scenes.hub300()
    vault = scene.reset()
    listing = _ranked_listing(vault)
    assert len(listing) == 300, f"FIXTURE: m-hub has {len(listing)} neighbours"
    top200 = {row["id"] for row in listing[:200]}
    private = {f"m-n{i:04d}" for i in range(200)}
    assert top200 == private, "FIXTURE: the 200 best-scoring neighbours are not the private ones"
    assert listing[199]["score"] > listing[200]["score"], "FIXTURE: no score gap at rank 200"
    expected = [row["id"] for row in listing if row["id"] not in private][:10]

    vault = scene.reset()
    run = related_cli("m-hub", vault=vault, limit=10)
    rows = parse_related(run)["related"]
    ids = [row["id"] for row in rows]
    assert len(ids) == 10, f"expected exactly 10 neighbours, got {ids}"
    assert not set(ids) & private, f"a local-private neighbour leaked: {ids}"
    assert ids == expected, f"not the 10 best public neighbours: {ids} vs {expected}"


def test_r6_s3_withheld_subject_and_unknown_id_look_alike(scenes) -> None:
    """Requirement: 判定路径邻居读取有上限
    Scenario: 被扣主体与不存在 id 同形
    """

    scene = scenes.standard()
    vault = scene.reset()
    withheld = related_cli("m-priv", vault=vault)
    unknown = related_cli("m-nonexist", vault=vault)
    assert_cli_error(withheld, "error: Memory not found: m-priv", paths=[vault])
    assert_cli_error(unknown, "error: Memory not found: m-nonexist", paths=[vault])

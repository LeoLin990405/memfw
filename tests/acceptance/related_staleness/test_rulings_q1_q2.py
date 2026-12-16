"""Scenarios that depend on the 2026-12-15 rulings of QUESTION 1 and QUESTION 2.

Card agy-g6f, 「建议补充」: the planner confirmed the card's recommended answers,
so both are acceptance items now.  They live in this file of their own; every
test name carries the ruling it depends on.
"""

from __future__ import annotations

import pytest
from _embedder import query_env
from _support import (
    ENTRIES,
    Request,
    assert_cli_error,
    assert_mcp_error,
    assert_same_as_reference,
    observe,
    parse_related,
    related_cli,
    related_rows_any,
)

#: The read side needs the embedder configuration the build used; the URL is
#: never contacted by a read (only the fingerprint fields count).
SEMANTIC_ENV = query_env("http://127.0.0.1:9/v1/embeddings")


def _semantic_order(scene) -> list[str]:
    vault = scene.reset()
    run = related_cli("m-pub", vault=vault, clearance=None, env=SEMANTIC_ENV)
    return [row["id"] for row in parse_related(run)["related"]]


@pytest.mark.parametrize("entry", ENTRIES)
def test_ruling_q1_semantic_rows_match_control(scenes, entry: str) -> None:
    """Ruling Q1 - positive control for the two tests below.

    With every semantic edge carrying the build's fingerprint, the three
    entries answer limit 1 with m-sh; the plain order is m-sh, m-far, m-priv.
    """

    scene = scenes.semantic()
    assert _semantic_order(scene) == ["m-sh", "m-far", "m-priv"], "FIXTURE: semantic order"
    outcomes, _ = observe(scene, entry, [Request("m-pub", 1)], env=SEMANTIC_ENV)
    assert [row["id"] for row in related_rows_any(outcomes[0])] == ["m-sh"]


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("target", ["m-far", "m-priv"])
def test_ruling_q1_fingerprint_mismatch_beyond_limit_fails_whole_query(
    scenes, refs, target: str, entry: str
) -> None:
    """Ruling Q1: 语义指纹不符仍整次失败

    MEMFW_CATALOG_EMBEDDER_RELATED=1; 派生库例外: the evidence ``model`` of the
    semantic edge m-pub -> target becomes another 64-hex string (column
    dependency: related_edges.method/evidence).  target ranks below the limit:
    m-far is the second visible neighbour, m-priv a withheld one.  limit 1 must
    still fail as on v0.8.2: CLI ``error: related_unavailable`` (exit 2), MCP
    ``embedder_mismatch``.
    """

    scene = scenes.semantic_tampered(target)
    outcomes = assert_same_as_reference(
        scene, entry, [Request("m-pub", 1)], refs.v082(), env=SEMANTIC_ENV
    )
    if entry == "cli":
        assert_cli_error(outcomes[0], "error: related_unavailable", paths=[scene.vault])
    else:
        assert_mcp_error(outcomes[0], "embedder_mismatch", paths=[scene.vault])


@pytest.mark.parametrize("entry", ["native", "fleet"])
def test_ruling_q2_mcp_fifty_row_window_unchanged(scenes, refs, entry: str) -> None:
    """Ruling Q2: MCP 50 行窗口不变

    m-hub has 60 neighbours; the 55 best-scoring are local-private.  MCP limit
    10 must answer exactly as v0.8.2, which only judges the first 50 rows and
    so returns an empty list.  The ruling names the native MCP; the Fleet MCP
    shares the handler and is checked too.
    """

    scene = scenes.hub60()
    vault = scene.reset()
    listing = parse_related(related_cli("m-hub", vault=vault, clearance=None, limit=1000))
    rows = sorted(listing["related"], key=lambda r: (-r["score"], r["source"], r["id"]))
    assert len(rows) == 60, f"FIXTURE: m-hub has {len(rows)} neighbours"
    assert {row["id"] for row in rows[:55]} == {f"m-n{i:04d}" for i in range(55)}, (
        "FIXTURE: the 55 best-scoring neighbours are not the private ones"
    )
    outcomes = assert_same_as_reference(scene, entry, [Request("m-hub", 10)], refs.v082())
    assert related_rows_any(outcomes[0]) == [], f"[{entry}] expected the 50-row window answer"

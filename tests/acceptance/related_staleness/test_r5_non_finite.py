"""Requirement: 非有限数值按畸形行处理 (3 scenarios)."""

from __future__ import annotations

import pytest
from _support import (
    ENTRIES,
    CliRun,
    Request,
    assert_unavailable,
    observe,
    related_cli,
    strict_json,
    strip_ansi,
)


def _everything(outcome: object) -> str:
    if isinstance(outcome, CliRun):
        return strip_ansi(outcome.stdout + outcome.stderr)
    return outcome.raw + "\n" + outcome.text  # type: ignore[attr-defined]


@pytest.mark.parametrize("entry", ENTRIES)
def test_r5_s1_nan_in_evidence(scenes, entry: str) -> None:
    """Requirement: 非有限数值按畸形行处理
    Scenario: evidence 含 NaN

    派生库例外: the evidence of m-pub->m-sh (lexical) becomes ``{"weight": NaN}``
    (column dependency: related_edges.evidence).
    """

    scene = scenes.nan_evidence()
    outcomes, _ = observe(scene, entry, [Request("m-pub")])
    assert_unavailable(outcomes[0], paths=[scene.vault, scene.db])
    assert "NaN" not in _everything(outcomes[0])


@pytest.mark.parametrize("entry", ENTRIES)
def test_r5_s2_infinite_score(scenes, entry: str) -> None:
    """Requirement: 非有限数值按畸形行处理
    Scenario: score 为 Infinity

    派生库例外: the score of m-pub->m-sh (lexical) is set with the SQL literal
    ``9e999``, which reads back as +Infinity (column dependency:
    related_edges.score).
    """

    scene = scenes.inf_score()
    outcomes, _ = observe(scene, entry, [Request("m-pub")])
    assert_unavailable(outcomes[0], paths=[scene.vault, scene.db])
    assert "Infinity" not in _everything(outcomes[0])


def test_r5_s3_finite_values_print_strict_json(scenes) -> None:
    """Requirement: 非有限数值按畸形行处理
    Scenario: 有限数值照常输出
    """

    scene = scenes.standard()
    vault = scene.reset()
    run = related_cli("m-pub", vault=vault)
    assert run.returncode == 0, run.describe()
    payload = strict_json(run.stdout)
    assert [row["id"] for row in payload["related"]] == ["m-sh"], payload


@pytest.mark.parametrize("entry", ["native", "fleet"])
def test_r5_extra_mcp_success_is_strict_json(scenes, entry: str) -> None:
    """Requirement: 非有限数值按畸形行处理
    Clause: 判定路径的成功输出 SHALL 是 RFC 8259 合法 JSON (MCP entries).
    """

    scene = scenes.standard()
    outcomes, _ = observe(scene, entry, [Request("m-pub")])
    reply = outcomes[0]
    assert not reply.is_error, reply.raw
    strict_json(reply.raw)
    assert [row["id"] for row in strict_json(reply.text)["related"]] == ["m-sh"], reply.text

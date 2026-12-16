"""Requirement: metadata 回滚开关 (ADDED).

`runtime.recall.memory_metadata_deadline` turns the metadata deadline off
only for the YAML boolean `false`; a missing key, `true` and any other value
keep it on without `config_error`.  It is read per request and does not change
`memory_status`.
"""

from __future__ import annotations

from typing import Any

import pytest
from _g5f_support import (
    LARGE_RECALL,
    RETRIES,
    TOKEN,
    configure,
    degraded,
    describe,
    is_busy,
    is_tool_error,
    payload,
    small_library,
    tool_text,
)


def _series(session: Any) -> list[Any]:
    return session.immediate_series("recall", {"query": TOKEN, "limit": 20}, RETRIES)


def _busy_count(answers: list[Any]) -> int:
    return sum(1 for answer in answers if is_busy(payload(answer.raw)))


def _no_errors(answers: list[Any]) -> None:
    for answer in answers:
        assert not is_tool_error(answer.raw), answer.raw[:2000]
        value = payload(answer.raw)
        assert value.get("ok") is True, tool_text(answer.raw)[:2000]
        assert "config_error" not in tool_text(answer.raw), degraded(value)


@pytest.mark.load_sensitive
def test_s6_1_switching_the_deadline_off_brings_back_the_v082_behaviour(
    large_vault: Any, mcp: Any
) -> None:
    """Requirement: metadata 回滚开关
    Scenario: 关闭后回到 v0.8.2 行为
    """
    configure(large_vault, recall=LARGE_RECALL, metadata_deadline=False)
    with mcp(large_vault) as session:
        session.call("recall", {"query": "zzzwarmupnohit", "limit": 20})
        answers = _series(session)

    context = describe(answers)
    _no_errors(answers)
    assert _busy_count(answers) >= 1, context


@pytest.mark.load_sensitive
@pytest.mark.parametrize("value", ["false", 0, None], ids=["quoted-false", "zero", "null"])
def test_s6_2_non_boolean_values_keep_the_deadline_on(
    large_vault: Any, mcp: Any, value: Any
) -> None:
    """Requirement: metadata 回滚开关
    Scenario: 非布尔值按开
    """
    configure(large_vault, recall=LARGE_RECALL, metadata_deadline=value)
    written = (large_vault / "vault.yaml").read_text(encoding="utf-8")
    assert "memory_metadata_deadline:" in written, written
    with mcp(large_vault) as session:
        session.call("recall", {"query": "zzzwarmupnohit", "limit": 20})
        answers = _series(session)

    context = repr(value) + " " + describe(answers)
    _no_errors(answers)
    assert _busy_count(answers) == 0, context


def test_s6_3_memory_status_does_not_change_with_the_key(make_vault: Any, mcp: Any) -> None:
    """Requirement: metadata 回滚开关
    Scenario: memory_status 不变
    """
    vault = make_vault(small_library())
    outputs = {}
    for name, value in (("absent", ...), ("true", True), ("false", False), ("x", "x")):
        if value is ...:
            configure(vault)
        else:
            configure(vault, metadata_deadline=value)
        with mcp(vault) as session:
            raw = session.call("memory_status", {})
        assert not is_tool_error(raw), raw[:2000]
        outputs[name] = tool_text(raw)

    assert '"info"' in outputs["absent"], outputs["absent"][:2000]
    for name, text in outputs.items():
        assert text == outputs["absent"], (name, text, outputs["absent"])


@pytest.mark.load_sensitive
def test_s6_4_the_switch_takes_effect_without_a_restart(large_vault: Any, mcp: Any) -> None:
    """Requirement: metadata 回滚开关
    Scenario: 不重启生效
    """
    configure(large_vault, recall=LARGE_RECALL)
    with mcp(large_vault) as session:
        session.call("recall", {"query": "zzzwarmupnohit", "limit": 20})
        before = _series(session)
        configure(large_vault, recall=LARGE_RECALL, metadata_deadline=False)
        after = _series(session)

    context = "before: " + describe(before) + "\nafter: " + describe(after)
    _no_errors(before)
    _no_errors(after)
    assert _busy_count(before) == 0, context
    assert _busy_count(after) >= 1, context

"""R3 / M4, M5, M6: the operator doc states the window, the prices, and one YAML."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = (ROOT / "docs" / "conversations-share.md").read_text(encoding="utf-8")
CHANGELOG = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
EXAMPLE = (ROOT / "docs" / "examples" / "conversations-deepseek.example.yaml").read_text(
    encoding="utf-8"
)


def _deepseek_yaml() -> str:
    start = DOC.index("## DeepSeek tagging adapter")
    fence = re.search(r"```yaml\n(.*?)```", DOC[start:], re.DOTALL)
    assert fence is not None
    return fence.group(1)


def test_m4_truncation_rate_names_the_window_and_an_empty_denominator() -> None:
    assert "started_at DESC LIMIT" in DOC
    assert "runs.report" in DOC
    assert "n/a" in DOC
    window = DOC[DOC.index("**Truncation.**") : DOC.index("**Re-runs, no silent backfill.**")]
    assert "jobs" in window
    assert "n/a" in window
    assert "started_at DESC LIMIT" in window


def test_m5_cost_note_names_both_comparison_groups_and_the_blind_arm() -> None:
    for text in (DOC, CHANGELOG):
        assert "21.76%" in text
        assert "36.33%" in text
        assert "1024/off" in text
        assert "1024/on" in text
        assert "512/on" in text
        assert "4000/off" in text


def test_m6_copyable_yaml_matches_the_deploy_example() -> None:
    block = _deepseek_yaml()
    assert "deepseek-chat" not in block
    assert "model: deepseek-flash" in block
    assert "reasoning: disabled" in block
    assert "max_output_tokens: 1024" in block
    assert "model: deepseek-flash" in EXAMPLE
    assert "reasoning: disabled" in EXAMPLE
    assert "max_output_tokens: 1024" in EXAMPLE

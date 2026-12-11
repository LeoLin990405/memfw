"""With the switch off, the delivery commit is the baseline, byte for byte.

Requirement: 关闭开关回到基线
Scenario: 关闭态逐字节一致
Requirement: residue 检查范围
Scenario: 关闭态 residue 与基线一致

This is the golden (rollback) comparison, not a red-green case: it must be
green on the baseline and on the delivery commit alike.  The comparison is
against closed-state-golden.json, which was produced by running
closed_state_capture.py on the baseline commit.
"""

from __future__ import annotations

import json
from pathlib import Path

from delete_cascade_support import Sandbox
from closed_state_capture import capture_closed_state

GOLDEN = Path(__file__).with_name("closed-state-golden.json")


def test_the_closed_state_capture_is_stable_within_one_ref(tmp_path: Path) -> None:
    """Requirement: 关闭开关回到基线
    Scenario: 关闭态逐字节一致

    Two independent sandboxes on the same commit must produce the same
    capture.  This is what makes the golden comparison meaningful: it shows
    that everything the capture masks really is volatile, and that nothing
    else moves between two runs of the same code.
    """

    first = capture_closed_state(Sandbox(tmp_path / "one"))
    second = capture_closed_state(Sandbox(tmp_path / "two"))

    assert first == second, (
        "同一提交上两次独立捕获应当完全一致；差异：\n"
        + json.dumps({"first": first, "second": second}, ensure_ascii=False, indent=2)[:6000]
    )


def test_the_closed_state_matches_the_baseline_golden(sandbox: Sandbox) -> None:
    """Requirement: 关闭开关回到基线
    Scenario: 关闭态逐字节一致

    GIVEN a vault with delete.cascade_derived false, the three derived stores
    built and one candidate referencing the target.
    WHEN memory-related-build, catalog build, the delete, memfw candidates and
    forget residue (with the three path arguments) run in that order.
    THEN the recorded stdout, stderr and exit codes equal the baseline golden,
    the related, catalog and bm25s stores have the same digest as before the
    delete, the candidate files are byte-identical, and no derived-store
    registry directory exists.
    """

    assert GOLDEN.is_file(), (
        f"缺少金样文件 {GOLDEN}；在基线提交上运行 closed_state_capture.py 生成它"
    )
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    capture = capture_closed_state(sandbox)

    assert capture["related_unchanged"] is True, (
        f"关闭态下 related 文件在删除前后应当逐字节相同：{capture}"
    )
    assert capture["catalog_unchanged"] is True, (
        f"关闭态下 catalog 文件在删除前后应当逐字节相同：{capture}"
    )
    assert capture["bm25s_unchanged"] is True, (
        f"关闭态下 bm25s 构建目录在删除前后应当逐字节相同：{capture}"
    )
    assert capture["candidate_bytes_unchanged"] is True, (
        f"关闭态下候选文件字节不应改变：{capture}"
    )
    assert capture["derived_dir_exists"] is False, (
        f"关闭态下不得写派生库登记目录：{capture}"
    )

    if capture != golden:
        expected = {step["step"]: step for step in golden["steps"]}
        actual = {step["step"]: step for step in capture["steps"]}
        lines = []
        for name in sorted(set(expected) | set(actual)):
            if expected.get(name) != actual.get(name):
                lines.append(
                    f"--- {name} ---\n基线: {json.dumps(expected.get(name), ensure_ascii=False)}"
                    f"\n本次: {json.dumps(actual.get(name), ensure_ascii=False)}"
                )
        raise AssertionError(
            "关闭态与基线金样不一致：\n" + "\n".join(lines)
        )

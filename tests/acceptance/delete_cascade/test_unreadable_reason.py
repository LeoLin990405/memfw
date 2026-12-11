"""Explicitly given paths and unreadable content: unreadable, with a reason code.

Requirement: 读取统一与原因码（开关开启）
Scenario: 显式参数与内容读不出时报 unreadable 加原因码

A path the caller passes explicitly, and content that can be located but not
read, are reported as `error: unreadable` with a reason code; the reason code
is what tells a caller why.  This is the shape the r4 review ratified (it is not
changed to `unverified`), and r5 added the reason code to it.
"""

from __future__ import annotations

import os

from delete_cascade_support import (
    TARGET_ID,
    Sandbox,
    checks_by_store,
)
from other_key_support import summary_line


def test_explicit_parameters_and_unreadable_content_are_reported_as_unreadable_with_a_reason(
    vault: Sandbox,
) -> None:
    """Requirement: 读取统一与原因码（开关开启）
    Scenario: 显式参数与内容读不出时报 unreadable 加原因码

    GIVEN three inputs: `--catalog-db` pointing at a regular file of random
    bytes, `--handoff-dir` pointing at a listable directory that holds one
    subdirectory of mode 0000, and a default bm25s build whose `docs.json`
    holds `{not json`.
    WHEN the target is deleted and residue runs with those parameters.
    THEN the three items are `error: unreadable` with reason `parse_error`,
    `permission_denied` and `parse_error`, each counts as residue, the command
    exits 1, and stderr is exactly one summary line naming all three.

    New behaviour: on r2 the three items carried no reason code.

    Spec r6 replaced the earlier `--worker-state` variant (a path under a
    mode-0000 parent) with the `--handoff-dir` one: an explicit path parameter
    that itself cannot be read is stopped by the command-line check first
    (exit 2, a known limitation), so it never reaches the reason-code mapping.
    """

    assert vault.build_bm25s().rc == 0, "默认 bm25s 建库失败"
    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    # The cascade removes the build that listed the target, so the broken
    # manifest belongs to a build made after the delete.
    assert vault.build_bm25s().rc == 0, "删除后重建 bm25s 失败"
    docs = vault.bm25s_docs()
    assert len(docs) == 1, f"应当恰好一个构建目录：{docs}"
    docs[0].write_text("{not json", encoding="utf-8")

    random_file = vault.root / "outside" / "random.bin"
    random_file.parent.mkdir(parents=True, exist_ok=True)
    random_file.write_bytes(bytes(range(256)) * 8)
    handoff_dir = vault.root / "handoff-dir"
    locked = handoff_dir / "locked-pack"
    locked.mkdir(parents=True, exist_ok=True)
    os.chmod(locked, 0o000)
    try:
        assert os.listdir(handoff_dir) == ["locked-pack"], "前置条件：handoff 目录本身应可列出"
        assert not os.access(locked, os.R_OK), "前置条件：子目录应当不可读（测试须以非 root 用户运行）"
        run = vault.residue(
            TARGET_ID,
            "--catalog-db",
            str(random_file),
            "--handoff-dir",
            str(handoff_dir),
        )
    finally:
        os.chmod(locked, 0o700)

    assert not run.timed_out, f"residue 没有在限时内返回：{run}"
    assert run.rc == 1, f"读不出的项按残留处理，应以 1 退出，实际 {run.rc}：{run.out[:800]}"
    report = run.json()
    assert report["clean"] is False, f"clean 应为假：{report}"
    grouped = checks_by_store(report)

    expected = {
        "catalog": ("flag", "parse_error"),
        "handoff": (None, "permission_denied"),
        "bm25s": ("default", "parse_error"),
    }
    for store, (origin, reason) in expected.items():
        checks = grouped.get(store, [])
        assert len(checks) == 1, f"{store} 应当恰好一项检查：{checks}"
        check = checks[0]
        assert check["error"] == "unreadable", f"{store} 应报 unreadable：{check}"
        assert check["reason"] == reason, f"{store} 的原因码应为 {reason}：{check}"
        assert check["residue"] is True, f"{store} 读不出即残留：{check}"
        if origin is not None:
            assert check.get("origin") == origin, f"{store} 的 origin 应为 {origin}：{check}"

    line = summary_line(run, vault)
    for pair in (
        "catalog: parse_error",
        "handoff: permission_denied",
        "bm25s: parse_error",
    ):
        assert pair in line, f"汇总行应含 {pair}：{line!r}"

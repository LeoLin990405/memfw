"""memory-delete spec, Requirement: 候选扫描跳过非记忆候选目录.

With the switch on, the cascade's candidate step skips, under
``<vault>/_candidates/``: every directory named ``_trash`` at any depth, and
every directory that directly holds an entry named ``ledger.jsonl`` (of any
type) together with its whole subtree.  Files there are not read, rewritten or
counted as failures.  Other candidates are judged as in G3.  A directory that
cannot be listed keeps the G3 behaviour (the candidate step fails, nothing
under it changes).

Question Q3 (ruled 2026-12-15 as recommended): "any depth" includes memfw's
own top-level ``<vault>/_candidates/_trash/``.
"""

from __future__ import annotations

import os

import pytest
from cascade_followups_capture import add_ocr_root, add_pending_1
from cascade_followups_support import (
    TARGET,
    Sandbox,
    assert_one_delete_warning,
    frontmatter,
    sha256_file,
    tree_digest,
    write_pending,
)


def _assert_marked(path) -> None:
    """G3 behaviour: a pending Markdown candidate that references m-del is marked."""

    mapping = frontmatter(path)
    assert mapping.get("status") == "target-deleted", (
        f"{path.name} 的 status 应变为 target-deleted：{mapping}"
    )
    assert TARGET in (mapping.get("target_deleted") or []), (
        f"{path.name} 的 target_deleted 应含 m-del：{mapping}"
    )


def test_md_r2_s1_an_ocr_candidate_root_inside_the_vault_is_not_marked(
    built_world: Sandbox,
) -> None:
    """Requirement: 候选扫描跳过非记忆候选目录
    Scenario: vault 内 OCR 候选根不被标记

    GIVEN the 通用约定 vault after graph rebuild; ``_candidates/ocr/`` holds
    ``ledger.jsonl``, ``a1b2c3d4e5f60718/note.md`` (body cites mem:m-del, no
    ``status`` in its frontmatter), ``a1b2c3d4e5f60718/candidate.json`` (cites
    mem:m-del) and ``_trash/0f0e0d0c0b0a0908-20261201T000000Z/note.md`` (cites
    mem:m-del); ``_candidates/pending-1.md`` is a plain memory candidate
    (``status: pending``, references m-del).
    WHEN m-del is deleted.
    THEN every file under the OCR root keeps its sha256, ``pending-1.md`` is
    marked ``target-deleted`` with m-del in ``target_deleted`` (G3 unchanged),
    exit code 0 and stderr empty (the candidate step did not fail).

    New behaviour (release audit M-9): v0.8.2 rewrites the OCR note.md and the
    trashed note and fails the step on candidate.json.
    """

    ocr = add_ocr_root(built_world)
    pending = add_pending_1(built_world)
    before = tree_digest(ocr)
    assert len(before) == 4, f"前置条件：OCR 根下应有 4 个文件：{before}"

    run = built_world.delete()

    assert tree_digest(ocr) == before, "OCR 候选根下的文件字节不应改变"
    _assert_marked(pending)
    assert run.rc == 0, f"删除应成功：{run}"
    assert run.err == "", f"stderr 应为空（候选步骤没有失败）：{run.err!r}"


@pytest.mark.parametrize(
    "parent",
    ["batch", "", "deep/er"],
    ids=["spec_batch_trash", "q3_top_level_trash", "deeper_trash"],
)
def test_md_r2_s2_a_trash_directory_at_any_depth_is_skipped(
    built_world: Sandbox, parent: str
) -> None:
    """Requirement: 候选扫描跳过非记忆候选目录
    Scenario: 任意深度的 _trash 被跳过

    GIVEN ``<vault>/_candidates/<parent>/_trash/old.md`` (``status: pending``,
    references m-del) in a directory without ``ledger.jsonl``; ``<parent>`` is
    ``batch`` (the spec's example), empty (memfw's own top-level
    ``_candidates/_trash/``, question Q3) or two levels deep.  A plain
    ``pending-1.md`` sits at the top of ``_candidates/`` as the positive
    control that the candidate step ran.
    WHEN m-del is deleted.
    THEN ``old.md`` keeps its sha256 (and the control is marked as in G3).

    New behaviour: v0.8.2 marks every ``_trash`` candidate.
    """

    base = built_world.vault / "_candidates"
    trash = (base / parent / "_trash") if parent else (base / "_trash")
    old = write_pending(trash / "old.md", "Synthetic trashed candidate", "An older staged note.")
    pending = add_pending_1(built_world)
    before = sha256_file(old)

    run = built_world.delete()

    assert run.rc == 0, f"删除应成功：{run}"
    assert sha256_file(old) == before, f"{old.relative_to(built_world.vault)} 的字节不应改变"
    _assert_marked(pending)


@pytest.mark.parametrize("kind", ["dangling_symlink", "empty_directory"])
def test_md_r2_s3_a_ledger_that_is_a_symlink_or_a_directory_still_marks_an_ocr_root(
    built_world: Sandbox, kind: str
) -> None:
    """Requirement: 候选扫描跳过非记忆候选目录
    Scenario: ledger.jsonl 是符号链接或目录也算 OCR 根

    GIVEN ``<vault>/_candidates/ocr/ledger.jsonl`` is a dangling symlink, or an
    empty directory (one vault each); ``_candidates/ocr/pending-2.md`` is
    ``status: pending`` and references m-del.  A plain ``pending-1.md`` at the
    top of ``_candidates/`` is the positive control.
    WHEN m-del is deleted.
    THEN ``pending-2.md`` keeps its sha256 and stderr is empty (and the
    control is marked as in G3).

    New behaviour: v0.8.2 marks pending-2.md.
    """

    ocr = built_world.vault / "_candidates" / "ocr"
    ocr.mkdir(parents=True)
    ledger = ocr / "ledger.jsonl"
    if kind == "dangling_symlink":
        ledger.symlink_to("missing-ledger-target.jsonl")
    else:
        ledger.mkdir()
    pending_2 = write_pending(ocr / "pending-2.md", "Synthetic OCR-root candidate", "A note.")
    pending_1 = add_pending_1(built_world)
    before = sha256_file(pending_2)

    run = built_world.delete()

    assert run.rc == 0, f"删除应成功：{run}"
    assert sha256_file(pending_2) == before, f"[{kind}] pending-2.md 的字节不应改变"
    assert run.err == "", f"[{kind}] stderr 应为空：{run.err!r}"
    assert os.path.lexists(ledger), f"[{kind}] ledger.jsonl 条目应原样保留"
    _assert_marked(pending_1)


def test_md_r2_s4_an_unlistable_candidate_subdirectory_still_fails_closed(
    built_world: Sandbox,
) -> None:
    """Requirement: 候选扫描跳过非记忆候选目录
    Scenario: 列不出的候选子目录仍失败关闭

    GIVEN the OCR root of「vault 内 OCR 候选根不被标记」at
    ``<vault>/_candidates/ocr/`` with mode 0000 (whether it holds
    ``ledger.jsonl`` cannot be known).
    WHEN m-del is deleted.
    THEN the delete succeeds, stderr is exactly the one G3 warning line and its
    parenthesised step names include ``candidates``; once the mode is restored
    every file under the directory has its old sha256.

    Regression guard: v0.8.2 already fails this step closed.
    """

    ocr = add_ocr_root(built_world)
    before = tree_digest(ocr)
    os.chmod(ocr, 0)
    try:
        run = built_world.delete()
    finally:
        os.chmod(ocr, 0o755)

    assert not built_world.memory_file(TARGET).exists(), f"m-del 应已被删除：{run}"
    assert run.rc == 0, f"删除应成功：{run}"
    names = assert_one_delete_warning(run, built_world)
    assert "candidates" in names, f"警告行括号内的步骤名应含 candidates：{run.err!r}"
    assert tree_digest(ocr) == before, "恢复权限后该目录下文件的字节应与删除前相同"

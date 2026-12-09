# ruff: noqa: E501
"""Acceptance tests -- r4/r5 regression: every catalog path form invalidates the
admission cache when a tombstone is added **or** removed.

Normative documents:

* `specs/notes-fts-cjk-ranking/spec.md`, Requirement「准入 id 缓存」: "任一记忆文件
  被编辑、新增、删除或原子替换，或 catalog 任一项变化后，下一次查询 SHALL 重新计算
  准入";
* design「同源复审 #3 裁定」1: "准入缓存的代际计算和 catalog 的打开必须走同一个路径
  解析器（展开 `~`、取 realpath），保证缓存所认的 catalog 就是实际打开的那一个。
  回归：`~` 路径、相对路径、符号链接三种情况下，tombstone 增删都会让缓存失效";
* design「同源定向复审 #4 裁定」1: the regression covers "I1 原触发（~、相对路径、
  符号链接、WAL）";
* design「r4 交付裁定」1 and「minimax r3 验收 REJECT 的裁定」Q11/Q13: `~`、相对路径、
  符号链接都按 r4 的统一解析器处理，**在 r5 上验证**；注册侧不展开 `~` 的已知问题
  照旧，以「`MEMFW_CATALOG_DB` 只支持绝对路径」为准。

This module is the r4/r5 regression the acceptance card asks for: **red on r3,
green on r5**.  On r3 the generation and the visibility rule resolved the
catalog differently for the `~` form, so a tombstone change left the admitted-id
set stale (r3 acceptance report, Important 1).  r4/r5 route both through
`catalog_database_path()`.

What is asserted, for each of the four forms (`~`, relative, symlink, and a write
that lands only in `-wal`) and for both ordinary index states:

1. the cache is really warm: the generation has settled past the 2 second racy
   window and two consecutive answers are identical, so "recomputed" and
   "served from the cache" are distinguishable;
2. adding a tombstone changes what the *same* process answers, and that answer
   is byte-identical to a fresh process on the changed state;
3. removing it changes the answer back, again byte-identical to a fresh process;
4. the tombstone really changes visibility in both directions, so the comparison
   is not vacuous; where the joint scoring ran, the order is the formula-derived
   one (`STATS_TOMBSTONED_ORDER` / `STATS_EXPECTED_ORDER`), which does not
   depend on what a new process writes into the catalogue;
5. an answer that is not joint-scored says so in `errors` -- an unsupported path
   form may degrade (design「r4 交付裁定」1), but it may never degrade *silently*.

The tests deliberately do **not** require the joint scoring to run for the
non-absolute forms: Q11 makes "只支持绝对路径" the criterion.  The「不降级」
criterion of「同源复审 #3 裁定」1 stays in
`test_admission_cache.py::test_a_catalog_change_invalidates_the_cache` for six of
its eight cells; r5b (design「minimax r5 验收 REJECT 的裁定」) turned its two
non-absolute "built-with-the-catalog" cells into「响亮降级」(reason code,
original ordering, not stale, no leak).  The degraded answers this module
accepts are still held to loudness, freshness and visibility.

So that tolerating a degradation here is not a green light for it, two things
are explicit:

* the **first** call of a process is not discarded: it must be loud when it
  degrades, and its pattern is recorded (on r5 the symlink form degrades exactly
  once, on the first call of the process that still has to build the notes
  index);
* a *measured* answer may only be degraded in the one cell that is the known
  defect (`TOLERATED_DEGRADATION`).  Every other cell fails loudly when it
  degrades, so "the symlink form now degrades on every call" cannot pass here.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

import _cjk_env as cjk_env
import _cjk_surface as surface
import _cjk_vault as cjk_vault
import pytest

QUERY = cjk_vault.STATS_QUERY
#: The order the spec formula gives for the three visible rows alone.
EXPECTED = cjk_vault.STATS_EXPECTED_ORDER
#: The order the spec formula gives once st-a is not admitted.  A *stale*
#: admitted set (one that still counts st-a) cannot produce it.
TOMBSTONED = cjk_vault.STATS_TOMBSTONED_ORDER
CLEARANCE = "public,shared"
#: Long enough for the generation to leave the 2 second racy window, so the
#: admitted-id set is really written into the in-process cache.
SETTLE_SECONDS = 3.0
#: The four shapes the card names: three path forms and a write that lands only
#: in the write-ahead log.
FORMS = ("tilde", "relative", "symlink", "wal")
#: Whether the notes index is created by the first call that already has the
#: catalog configured, or already exists when the catalog is configured.  Both
#: are ordinary states of a deployment.
INDEX_STATES = ("built-with-the-catalog", "already-built")
#: The one cell where a **measured** answer may be degraded: a notes index that
#: was built while a `~` catalog was configured degrades on *every* call.  That
#: is the r5 behaviour the r5 ruling accepts as a loud degradation (README §12);
#: `test_admission_cache.py` holds that cell to「响亮降级」.  Degradation of a
#: measured answer in any other cell fails this module.
TOLERATED_DEGRADATION = frozenset({"tilde/built-with-the-catalog"})
#: An error that names the path that is unavailable.  Substring matching is not
#: enough: any error that merely contains "unavailable" would pass, including
#: one that does not say which path is unavailable.
LOUD_PREFIXES = (
    "fts index unavailable:",
    "cjk_short_scoring_failed",
    "cjk_short_scoring_skipped:",
)
#: Where the per-cell degradation pattern is appended when the runner asks for
#: a record (never a product variable; the runner passes it through).
RECORD_ENV = "MEMFW_FORMS_RECORD"


def _arguments() -> dict[str, Any]:
    return {"query": QUERY, "limit": 10, "mode": "hybrid"}


def _call(instance: Any) -> surface.ToolCall:
    return surface.call_tool(instance, "memory_search", _arguments())


def _fresh(vault: Path) -> surface.ToolCall:
    return surface.fresh_process_call(
        vault, "memory_search", _arguments(), clearance=CLEARANCE
    )


def _build(tmp_path: Path, name: str) -> tuple[Path, Path]:
    """The statistics fixture (aged, `bm25`) and a catalogue built over it."""
    env = cjk_env.child_env(cjk_env.fake_home(tmp_path))
    vault = cjk_vault.build_vault(
        tmp_path / name, cjk_vault.stats_memories_hidden(None), env=env
    )
    cjk_vault.age_memory_mtimes(vault)
    cjk_vault.set_setting(vault, '"bm25"')
    database = tmp_path / f"{name}.db"
    surface.catalog_build(vault, database, env=env)
    return vault, database


def _catalog_form(form: str, database: Path, tmp_path: Path) -> tuple[str, Path]:
    """(the value of `MEMFW_CATALOG_DB`, the file the tombstone is written to).

    The second element is the file the product actually opens for this form --
    for `~` that is the copy inside the fake HOME, not the original.
    """
    if form == "tilde":
        target = Path(os.path.expanduser("~")) / database.name
        shutil.copy2(database, target)
        return f"~/{target.name}", target
    if form == "relative":
        return os.path.relpath(database, os.getcwd()), database
    if form == "symlink":
        link = tmp_path / f"link-{database.name}"
        link.symlink_to(database)
        return str(link), database
    return str(database), database


def _joint_scoring_ran(call: surface.ToolCall) -> bool:
    """True when the answer is not a degraded fallback.

    It cannot tell "joint scoring ran" from "the plain ranking was served"
    (on the 0.8.1 baseline, where the setting does not exist, it is true for an
    answer that never ran the joint scoring -- which is why the baseline fails
    the order assertion below, as it should).
    """
    if any("unavailable" in item for item in call.errors):
        return False
    if any(reason.startswith("source_error") for reason in call.reasons):
        return False
    scores = call.scores
    return bool(scores) and all(score > 0.0 for score in scores)


def _assert_loud(call: surface.ToolCall, what: str) -> None:
    """An answer that is not joint-scored must say so in `errors`."""
    assert not call.is_error, f"{what}: 调用报错: {call.text[:300]!r}"
    if not _joint_scoring_ran(call):
        assert call.errors, (
            f"{what}: 分数全是 {call.scores} 但 errors 是空的——"
            f"检索路径降级了却没有告诉调用方；reasons={call.reasons}"
        )
        assert any(item.startswith(LOUD_PREFIXES) for item in call.errors), (
            f"{what}: errors 里没有说明哪条检索路径不可用"
            f"（只接受以 {LOUD_PREFIXES} 开头的码）: {call.errors}"
        )


def _assert_fresh(call: surface.ToolCall, fresh: surface.ToolCall, what: str) -> None:
    """The same process answers exactly what a cold process answers."""
    _assert_loud(call, what)
    _assert_loud(fresh, f"{what}（新进程）")
    assert call.text == fresh.text, (
        f"{what}: 同进程读到了旧准入（catalog 的变化没有让缓存失效）\n"
        f"同进程 ids={call.ids} scores={call.scores} errors={call.errors}\n"
        f"新进程 ids={fresh.ids} scores={fresh.scores} errors={fresh.errors}"
    )


def _assert_order(call: surface.ToolCall, expected: tuple[str, ...], what: str) -> None:
    """The formula-derived order, when the joint scoring actually ran.

    A degraded answer falls back to the original ordering, where the formula
    does not apply, so only the visible set is asserted there; which cells may
    degrade at all is pinned by `_assert_degradation_is_tolerated`, and the
    「不降级」criterion itself lives in `test_admission_cache.py`.
    """
    if _joint_scoring_ran(call):
        assert list(call.ids) == list(expected), (
            f"{what}: 顺序是 {call.ids}，按公式应为 {list(expected)}"
        )
    else:
        assert sorted(call.ids) == sorted(expected), (
            f"{what}: 降级回答的可见集合是 {call.ids}，应为 {sorted(expected)}"
        )


def _assert_degradation_is_tolerated(call: surface.ToolCall, what: str, cell: str) -> None:
    """A measured answer may only be degraded in the one known-defect cell.

    Without this, "the symlink form now degrades on every call" would still pass
    this module: a degraded answer is loud, its visible set is right, and the
    same-process answer still equals the fresh-process one.
    """
    if _joint_scoring_ran(call):
        return
    assert cell in TOLERATED_DEGRADATION, (
        f"{what}: 检索路径降级了（errors={call.errors}），但这一格不在已知降级清单里 "
        f"{sorted(TOLERATED_DEGRADATION)}——「不降级」判据见 "
        f"test_admission_cache.py::test_a_catalog_change_invalidates_the_cache"
    )


def _record(payload: dict[str, Any]) -> None:
    """Append one JSON line when the runner asks for a degradation record."""
    target = os.environ.get(RECORD_ENV)
    if not target:
        return
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


@pytest.mark.parametrize("index_state", INDEX_STATES)
@pytest.mark.parametrize("form", FORMS)
def test_a_tombstone_add_and_delete_invalidate_a_warm_cache(
    form: str, index_state: str, tmp_path: Path, monkeypatch
) -> None:
    """Requirement: 准入 id 缓存
    Scenario: catalog 变化后准入更新 (every path form, both directions)

    GIVEN 原生模式、设置为 bm25、MEMFW_CATALOG_ADMIT_HYBRID=1、MEMFW_CATALOG_DB 指向
         合成 catalog（`~` / 相对路径 / 符号链接 / 写入只落在 `-wal`），已调用到
         缓存静置（代际离开 2 秒窗口）
    WHEN 通过 catalog 给 `mem:st-a` 加 tombstone，再删掉
    THEN 每次变化后，同进程的回答与新进程对变化后状态的回答逐字节相同
    AND 加 tombstone 后 st-a 不可见，删掉后 st-a 重新可见（比较不是空的）
    AND 联合打分真跑时，顺序是公式给出的那一个
    AND 没有联合打分的回答必须在 `errors` 里说明（不静默降级）
    """
    label = f"{form}/{index_state}"
    vault, database = _build(tmp_path, f"forms-{form}-{index_state}")
    value, write_to = _catalog_form(form, database, tmp_path)
    if index_state == "already-built":
        _call(surface.gateway(vault, clearance=CLEARANCE))
        assert surface.notes_index(vault).exists(), f"{label}: 预建 notes 索引失败"
    monkeypatch.setenv(cjk_env.CATALOG_HYBRID_ENV, "1")
    monkeypatch.setenv(cjk_env.CATALOG_DB_ENV, value)

    instance = surface.gateway(vault, clearance=CLEARANCE)
    # The first call of a process may degrade once (the symlink form does).  It
    # is not discarded: it has to be loud, and its pattern is recorded.  The
    # settled answer is still the baseline, so "recomputed" and "cached" stay
    # distinguishable from here on.
    first = _call(instance)
    _assert_loud(first, f"{label} 第一次调用")
    warm = _call(instance)
    _assert_loud(warm, f"{label} 变更前")
    _assert_degradation_is_tolerated(warm, f"{label} 变更前", label)
    _assert_order(warm, EXPECTED, f"{label} 变更前")
    _record(
        {
            "cell": label,
            "stage": "before",
            "first_call_degraded": not _joint_scoring_ran(first),
            "first_call_errors": list(first.errors),
            "warm_degraded": not _joint_scoring_ran(warm),
            "warm_errors": list(warm.errors),
        }
    )

    time.sleep(SETTLE_SECONDS)
    warm_again = _call(instance)
    assert warm_again.text == warm.text, (
        f"{label}: 静置后两次回答不同，缓存没有稳定下来\n"
        f"静置前 errors={warm.errors} ids={warm.ids}\n"
        f"静置后 errors={warm_again.errors} ids={warm_again.ids}"
    )

    handles: list[Any] = []
    wal = form == "wal"
    try:
        handle = surface.catalog_tombstone(write_to, "mem:st-a", add=True, wal=wal)
        if handle is not None:
            handles.append(handle)
        if wal:
            sidecars = sorted(path.name for path in write_to.parent.glob(f"{write_to.name}*"))
            assert any(name.endswith("-wal") for name in sidecars), (
                f"{label}: 写入没有落到 -wal: {sidecars}"
            )
            wal_file = write_to.parent / f"{write_to.name}-wal"
            assert wal_file.stat().st_size > 0, (
                f"{label}: -wal 是空的，写入已经 checkpoint 回主库"
            )
        after = _call(instance)
        _assert_fresh(after, _fresh(vault), f"{label} 加 tombstone 之后")
        _assert_degradation_is_tolerated(after, f"{label} 加 tombstone 之后", label)
        assert "st-a" not in after.ids, (
            f"{label}: tombstone 没有让 st-a 不可见: {after.ids}"
        )
        _assert_order(after, TOMBSTONED, f"{label} 加 tombstone 之后")
        assert after.text != warm.text, (
            f"{label}: 加 tombstone 前后回答没有变化，这个比较是空的"
        )

        handle = surface.catalog_tombstone(write_to, "mem:st-a", add=False, wal=wal)
        if handle is not None:
            handles.append(handle)
        back = _call(instance)
        _assert_fresh(back, _fresh(vault), f"{label} 删 tombstone 之后")
        _assert_degradation_is_tolerated(back, f"{label} 删 tombstone 之后", label)
        _record(
            {
                "cell": label,
                "stage": "after",
                "after_tombstone_degraded": not _joint_scoring_ran(after),
                "after_delete_degraded": not _joint_scoring_ran(back),
                "errors": list(after.errors) + list(back.errors),
            }
        )
        assert "st-a" in back.ids, (
            f"{label}: 删掉 tombstone 后 st-a 没有回来: {back.ids}"
        )
        _assert_order(back, EXPECTED, f"{label} 删 tombstone 之后")
        assert back.text != after.text, (
            f"{label}: 删 tombstone 前后回答没有变化，这个比较是空的"
        )
    finally:
        for handle in handles:
            handle.close()

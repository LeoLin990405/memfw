# ruff: noqa: E501
"""Acceptance tests -- Requirement: 准入 id 缓存, and the freshness contract.

Spec (`specs/notes-fts-cjk-ranking/spec.md`, quoted):

    原生路径的联合打分准入结果（已准入记忆 id 集合）MAY 在进程内按「vault 代际 +
    准入参数（tenant、clearance、sources、history/as_of、事件范围）」缓存。若缓存：
    代际 SHALL 由每个 memories/*.md 的文件名与文件签名（dev、ino、mode、size、
    mtime_ns、ctime_ns），加 catalog 状态（环境变量 MEMFW_CATALOG_ADMIT_HYBRID、
    MEMFW_CATALOG_DB 的值，以及 catalog 库文件与其 -wal 的签名）组成；任一记忆文件
    被编辑、新增、删除或原子替换，或 catalog 任一项变化后，下一次查询 SHALL 重新
    计算准入；... 缓存值 SHALL 只含记忆 id ... 不同准入参数 SHALL 分开存放；缓存
    SHALL NOT 写盘或跨进程共享。

    缓存命中与否 SHALL NOT 改变响应：同一 vault 状态与请求，冷缓存与热缓存的响应
    逐字节相同。

Scenarios: 冷热缓存响应相同 / 记忆文件变化后准入立即更新 / catalog 变化后准入更新 /
2 秒窗口内的修改不会读到旧准入 / pending 事务时准入为空集且不缓存.

The acceptance task adds: the three call paths (native MCP, Fleet compatibility,
the `memfw search --mode hybrid` command line) and two kinds of hidden memory
(a `local-private` one the clearance hides, and one of another source the caller
filters out).

Every freshness assertion compares the answer of the process that already
answered once with the answer of a **new process** on the changed vault
(`_cjk_surface.fresh_process_call`), which is exactly what the spec's scenarios
ask for.  The statistics fixture is built so that a stale admitted set is
visible in the answer: counting the hidden row in N / avgdl / df flips the order
of the visible rows (README §5).

Every response that is compared is first checked to be a **joint-scored** answer
(no `cjk_short_scoring_*` code, no "unavailable" error, no `source_error` reason,
scores above zero).  Without that guard a degraded answer -- one where the joint
scoring never ran -- would make "same process == new process" true for the wrong
reason.
"""

from __future__ import annotations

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
HIDDEN_ID = cjk_vault.STATS_PRIVATE_MEMORY.id
#: The remote default of the read-only service (docs/v1-integration.md) and the
#: clearance that admits every level.
CLEARANCE_PUBLIC_SHARED = "public,shared"
CLEARANCE_ALL = "public,shared,local-private"
SOURCE_FILTER = "manual"
PATHS = ("native", "fleet", "cli")
HIDDEN_KINDS = ("privacy", "source")


# --------------------------------------------------------------------------- #
# The three call paths
# --------------------------------------------------------------------------- #
def _arguments(**extra: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {"query": QUERY, "limit": 10, "mode": "hybrid"}
    arguments.update({key: value for key, value in extra.items() if value is not None})
    return arguments


def _gateway(vault: Path, *, clearance: str | None = None, fleet: bool = False, tenant: str | None = None):
    return surface.gateway(vault, clearance=clearance, fleet_compat=fleet, tenant=tenant)


def _call(instance: Any, **extra: Any) -> surface.ToolCall:
    return surface.call_tool(instance, "memory_search", _arguments(**extra))


def _fresh(vault: Path, *, clearance: str | None = None, fleet: bool = False, tenant: str | None = None, **extra: Any):
    return surface.fresh_process_call(
        vault,
        "memory_search",
        _arguments(**extra),
        clearance=clearance,
        fleet_compat=fleet,
        tenant=tenant,
    )


def _cli(vault: Path, *, extra: tuple[str, ...] = (), env_extra: dict[str, str] | None = None) -> surface.ToolCall:
    env = cjk_env.child_env()
    if env_extra:
        env.update(env_extra)
    proc = surface.run_cli(
        "search", QUERY, "-r", str(vault), "--mode", "hybrid", "--json", "-n", "10", *extra,
        env=env, check=False,
    )
    assert proc.returncode == 0, (
        f"memfw search 退出码 {proc.returncode}\nstdout:\n{proc.stdout[-600:]}\nstderr:\n{proc.stderr[-600:]}"
    )
    return surface.ToolCall(is_error=False, text=proc.stdout.strip())


def _rows(call: surface.ToolCall) -> list[tuple[str, Any]]:
    return [(str(row.get("id")), row.get("score")) for row in call.json().get("results") or []]


def _assert_joint_scoring_ran(call: surface.ToolCall, what: str) -> None:
    """The answer is a joint-scored one, not a degraded fallback."""
    codes = [code for code in call.errors if code.startswith("cjk_short_scoring")]
    assert not codes, f"{what}: 联合打分被跳过或失败: {codes}"
    unavailable = [item for item in call.errors if "unavailable" in item]
    assert not unavailable, f"{what}: 检索路径降级，联合打分没有真正运行: {unavailable}"
    source_errors = [reason for reason in call.reasons if reason.startswith("source_error")]
    assert not source_errors, f"{what}: retrieval_health 报了 {source_errors}"
    scores = call.scores
    assert scores and all(score > 0.0 for score in scores), (
        f"{what}: 分数不是联合打分的结果（{scores}），联合打分没有真正运行"
    )


def _build_stats_vault(root: Path, kind: str | None, *, name: str) -> Path:
    """The statistics fixture, aged so the admitted-id set may be cached."""
    env = cjk_env.child_env(cjk_env.fake_home(root))
    vault = cjk_vault.build_vault(root / name, cjk_vault.stats_memories_hidden(kind), env=env)
    cjk_vault.age_memory_mtimes(vault)
    cjk_vault.set_setting(vault, '"bm25"')
    return vault


def _home_copy(source: Path) -> Path:
    """A copy of `source` inside the fake HOME, for the `~` form of a path."""
    target = Path(os.path.expanduser("~")) / source.name
    shutil.copy2(source, target)
    return target


# --------------------------------------------------------------------------- #
# 冷热缓存响应相同 -- the hidden id is not in the statistics of a cached
# admission either (the acceptance task's first added case)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("kind", HIDDEN_KINDS)
def test_a_hidden_memory_is_never_counted_in_the_statistics(path: str, kind: str, tmp_path: Path) -> None:
    """Requirement: 不可见行不影响可见行的分数 + 准入 id 缓存
    Scenario: 冷热缓存响应相同

    GIVEN 合成 trigram vault，设置为 bm25，一条隐藏记忆（local-private，或另一个
         source 的记忆）与三条可见记忆
    WHEN 在同一进程里连续调用两次（第二次命中已准入 id 集合）、把一个记忆文件的
         mtime 放进 2 秒窗口后再调用（只算不存）、并在新进程里调用
    THEN 四次回应逐字节相同，可见顺序是只算可见行的顺序
    AND 隐藏记忆不出现在结果里，errors 里没有 cjk_short_scoring_* 码
    AND 作为对照：让隐藏记忆可见时顺序确实不同（否则本测试是空的）
    """
    vault = _build_stats_vault(tmp_path, kind, name=f"{path}-{kind}")
    clearance = CLEARANCE_PUBLIC_SHARED if kind == "privacy" else CLEARANCE_ALL
    source = None if kind == "privacy" else SOURCE_FILTER

    if path == "cli":
        env_extra = {"MEMFW_MCP_CLEARANCE": clearance}
        extra = ("--source", SOURCE_FILTER) if source else ()
        # Every `memfw search` is a new process, so the in-process admitted-id set
        # cannot be hit from the command line at all: this arm verifies the
        # statistics property (the hidden id is not counted) and that two
        # independent processes answer identically.  It does **not** claim a cache
        # hit -- the task card's "覆盖 CLI" for a cache *hit* is not satisfiable
        # from the public surface (see the report's QUESTION).
        first = _cli(vault, extra=extra, env_extra=env_extra)
        second = _cli(vault, extra=extra, env_extra=env_extra)
        labelled = (("第一次", first), ("第二次（另一个进程）", second))
        control = _cli(vault, env_extra={"MEMFW_MCP_CLEARANCE": CLEARANCE_ALL})
    else:
        fleet = path == "fleet"
        instance = _gateway(vault, clearance=clearance, fleet=fleet)
        first = _call(instance, source=source)
        second = _call(instance, source=source)
        cjk_vault.touch_memory(vault, "st-c")
        racy = _call(instance, source=source)
        fresh = _fresh(vault, clearance=clearance, fleet=fleet, source=source)
        labelled = (
            ("第一次", first),
            ("第二次（缓存命中）", second),
            ("2 秒窗口内（只算不存）", racy),
            ("新进程", fresh),
        )
        control = _call(_gateway(vault, clearance=CLEARANCE_ALL, fleet=fleet))

    for label, call in labelled:
        _assert_joint_scoring_ran(call, f"{path}/{kind} {label}")
        assert list(call.ids) == list(EXPECTED), (
            f"{path}/{kind} {label}: 可见顺序不是只算可见行的顺序: {call.ids}，期望 {list(EXPECTED)}"
        )
        assert HIDDEN_ID not in call.ids, f"{path}/{kind} {label}: 隐藏记忆出现在结果里: {call.ids}"
    if path == "cli":
        assert first.text == second.text, f"{path}/{kind}: 两次独立进程的回答不同"
    else:
        assert first.text == second.text, f"{path}/{kind}: 冷缓存与热缓存的回应不同"
        assert first.text == racy.text, f"{path}/{kind}: 缓存命中与重算的回应不同"
        assert first.text == fresh.text, f"{path}/{kind}: 同进程与新进程的回应不同"

    # The control: with the hidden memory visible the order really does change,
    # so "the hidden row is not counted" is not vacuous.
    _assert_joint_scoring_ran(control, f"{path}/{kind} 对照")
    assert HIDDEN_ID in control.ids, f"{path}/{kind} 对照: 隐藏记忆应当可见: {control.ids}"
    visible_in_control = [memory_id for memory_id in control.ids if memory_id != HIDDEN_ID]
    assert visible_in_control != list(EXPECTED), (
        f"{path}/{kind} 对照: 隐藏记忆可见时可见顺序没有变化（{visible_in_control}），"
        f"本测试无法区分「没计入统计」与「计入也不影响」"
    )
    assert control.ids.index("st-a") < control.ids.index("st-b"), (
        f"{path}/{kind} 对照: 隐藏记忆可见时 st-a 应排在 st-b 之前（统计被它改变）: {control.ids}"
    )


# --------------------------------------------------------------------------- #
# 记忆文件变化后准入立即更新 (Scenario Outline)
# --------------------------------------------------------------------------- #
FILE_CHANGES = (
    "privacy-in-place",
    "atomic-replace",
    "delete",
    "add",
    "same-size-same-mtime",
)


@pytest.mark.parametrize("change", FILE_CHANGES)
def test_a_memory_file_change_invalidates_the_cache(change: str, tmp_path: Path) -> None:
    """Requirement: 准入 id 缓存
    Scenario: 记忆文件变化后准入立即更新

    GIVEN 同上，已调用一次使缓存变热；记忆 M 原为 public，可见
    WHEN <变化> 后立即用相同请求再调用（不重启进程）
    THEN 响应与在新进程中对变化后 vault 调用的响应逐字节相同
    """
    vault = _build_stats_vault(tmp_path, None, name=f"file-{change}")
    instance = _gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    warm_first = _call(instance)
    warm_second = _call(instance)
    _assert_joint_scoring_ran(warm_first, f"{change} 变更前")
    assert warm_first.text == warm_second.text, "缓存变热后两次回应不同"
    assert list(warm_first.ids) == list(EXPECTED), f"变更前的可见顺序不对: {warm_first.ids}"
    assert warm_first.text == _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED).text, (
        "变更前同进程与新进程不一致，测试环境不对称"
    )

    if change == "privacy-in-place":
        cjk_vault.rewrite_memory(vault, "st-a", privacy="local-private")
        after = _call(instance)
    elif change == "atomic-replace":
        cjk_vault.atomic_replace_memory(vault, "st-a", privacy="local-private")
        after = _call(instance)
    elif change == "delete":
        cjk_vault.remove_memory(vault, "st-a")
        after = _call(instance)
    elif change == "add":
        cjk_vault.write_memory(
            vault,
            cjk_vault.Memory("st-new", "合成记忆 st-new", cjk_vault.padded_terms(["备份", "迁移"], 120)),
        )
        cjk_vault.rebuild_notes_index(vault)
        # A new gateway of the same process: the admitted-id set is per process,
        # and a new gateway cannot be holding the deleted projection open.
        after = _call(_gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED))
    else:
        cjk_vault.rewrite_memory_keeping_size_and_mtime(
            vault, "st-a", privacy="local-private", must_keep=("备份",)
        )
        after = _call(instance)

    fresh_after = _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    _assert_joint_scoring_ran(after, f"{change} 变更后")
    assert after.text == fresh_after.text, (
        f"{change}: 同进程读到了旧准入\n同进程 ids={after.ids} errors={after.errors}\n"
        f"新进程 ids={fresh_after.ids} errors={fresh_after.errors}"
    )
    assert after.text != warm_first.text, f"{change}: 变更后回应没有变化，测试是空的"
    if change == "add":
        assert "st-new" in after.ids, f"新增的 public 记忆没有出现: {after.ids}"
    else:
        assert "st-a" not in after.ids, f"st-a 已经不可见，却仍在结果里: {after.ids}"


#: Long enough for the generation to leave the 2 second racy window, so the
#: admitted-id set is really written into the in-process cache.  The product
#: refreshes the ctime of the catalogue database on the first search, so a
#: test that changes the vault right after the first call never has a warm
#: cache at all -- "recomputed" and "served from the cache" are then
#: indistinguishable, which is why the mutation run could not see them.
SETTLE_SECONDS = 3.0


def test_a_same_size_same_mtime_change_invalidates_a_warm_cache(tmp_path: Path) -> None:
    """Requirement: 准入 id 缓存
    Scenario: 记忆文件变化后准入立即更新 (the cache is really warm)

    The test above changes the file right after the first call, while the
    generation is still inside the 2 second racy window: the admitted-id set is
    never stored, so the next call recomputes it and a stale cache cannot show.
    This one waits for the generation to settle first, so the set really is in
    the cache, and then makes the one change that keeps both `st_size` and
    `st_mtime_ns`: only `st_ctime_ns` moves.

    Mutation evidence: a generation that ignores `st_ctime_ns` survives the test
    above and is killed by this one.
    """
    vault = _build_stats_vault(tmp_path, None, name="warm-file")
    instance = _gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    warm = _call(instance)
    _assert_joint_scoring_ran(warm, "warm-file 变更前")
    assert list(warm.ids) == list(EXPECTED), f"变更前的可见顺序不对: {warm.ids}"

    time.sleep(SETTLE_SECONDS)
    warm_again = _call(instance)
    _assert_joint_scoring_ran(warm_again, "warm-file 静置后")
    assert warm_again.text == warm.text, "静置后两次回应不同"

    cjk_vault.rewrite_memory_keeping_size_and_mtime(
        vault, "st-a", privacy="local-private", must_keep=("备份",)
    )
    after = _call(instance)
    fresh_after = _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    _assert_joint_scoring_ran(after, "warm-file 变更后")
    assert "st-a" not in after.ids, (
        f"同尺寸同 mtime 的改写没有让缓存失效，st-a 仍在结果里: {after.ids}"
    )
    assert after.text == fresh_after.text, (
        f"warm-file: 同进程读到了旧准入\n同进程 ids={after.ids} errors={after.errors}\n"
        f"新进程 ids={fresh_after.ids} errors={fresh_after.errors}"
    )


# --------------------------------------------------------------------------- #
# catalog 变化后准入更新
# --------------------------------------------------------------------------- #
CATALOG_FORMS = ("absolute", "tilde", "relative", "symlink")

#: Whether the notes index is created by the first call that already has the
#: catalog configured, or already exists when the catalog is configured.  Both
#: are ordinary states of a deployment (a fresh vault, and a vault that has been
#: searched before the catalog was pointed at it).
INDEX_STATES = ("built-with-the-catalog", "already-built")

#: r5b (design「minimax r5 验收 REJECT 的裁定」): `MEMFW_CATALOG_DB` is only
#: supported as an absolute path (r4 交付裁定 1).  An unsupported form may
#: degrade, and that is a correct fail-closed, provided the degradation is
#: **loud**: a reason code, the original (setting-off) ordering, no stale
#: answer and no leak.  These are the two cells the r5 round measured
#: degrading (`~` on every call, the symlink on the call that builds the notes
#: index); every other cell keeps the zero-tolerance criterion below.
LOUD_DEGRADATION_CELLS = frozenset(
    {"tilde/built-with-the-catalog", "symlink/built-with-the-catalog"}
)
#: An error that names the path that is unavailable (the same whitelist as
#: `test_catalog_path_forms.LOUD_PREFIXES`; prefix, not substring).
LOUD_PREFIXES = (
    "fts index unavailable:",
    "cjk_short_scoring_failed",
    "cjk_short_scoring_skipped:",
)
#: Where the per-call degradation pattern of the two loud cells is appended
#: when the runner asks for it (never a product variable).
ADMCACHE_RECORD_ENV = "MEMFW_ADMCACHE_RECORD"


def _catalog_form(
    form: str, database: Path, tmp_path: Path, *, link_name: str = "catalog-link.db"
) -> tuple[str, Path]:
    """(the value of MEMFW_CATALOG_DB, the file the tombstone is written to)."""
    if form == "absolute":
        return str(database), database
    if form == "tilde":
        copy = _home_copy(database)
        return f"~/{copy.name}", copy
    if form == "relative":
        return os.path.relpath(database, os.getcwd()), database
    link = tmp_path / link_name
    if not link.exists():
        link.symlink_to(database)
    return str(link), database


@pytest.mark.parametrize("index_state", INDEX_STATES)
@pytest.mark.parametrize("form", CATALOG_FORMS)
def test_a_catalog_change_invalidates_the_cache(
    form: str, index_state: str, tmp_path: Path, monkeypatch
) -> None:
    """Requirement: 准入 id 缓存
    Scenario: catalog 变化后准入更新

    GIVEN 原生模式、设置为 bm25、MEMFW_CATALOG_ADMIT_HYBRID=1、MEMFW_CATALOG_DB
         指向合成 catalog，已调用一次
    WHEN 通过 catalog 改变一条记忆的准入结果（写入落在主库），再改回去
    THEN 下一次调用的响应与在新进程中对变化后状态调用的响应逐字节相同

    The four forms are the path shapes a deployment may use; design「同源复审 #3
    裁定」1 names `~`、相对路径、符号链接 as the regression cases, because the
    generation has to resolve the same file the visibility rule opens.

    This is the **zero-tolerance** test for degradation in six of the eight
    cells: every call there has to have run the joint scoring.  The two cells
    in `LOUD_DEGRADATION_CELLS` (an unsupported, non-absolute path configured
    while the notes index is built) follow the r5 ruling instead and are held
    to「响亮降级」by `_loud_degradation_cell`.  The r4/r5 cache-invalidation regression
    `test_catalog_path_forms.py` deliberately accepts a *loud* degradation in
    one known cell (`TOLERATED_DEGRADATION`), so its green must not be read as
    "no degradation" -- the two modules answer different questions.
    """
    if f"{form}/{index_state}" in LOUD_DEGRADATION_CELLS:
        _loud_degradation_cell(form, index_state, tmp_path, monkeypatch)
        return
    vault = _build_stats_vault(tmp_path, None, name=f"catalog-{form}")
    database = tmp_path / f"catalog-{form}-{index_state}.db"
    surface.catalog_build(vault, database, env=cjk_env.child_env(cjk_env.fake_home(tmp_path)))
    value, write_to = _catalog_form(form, database, tmp_path)
    if index_state == "already-built":
        _call(_gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED))
        assert surface.notes_index(vault).exists(), "预建 notes 索引失败"
    monkeypatch.setenv(cjk_env.CATALOG_HYBRID_ENV, "1")
    monkeypatch.setenv(cjk_env.CATALOG_DB_ENV, value)

    instance = _gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    warm_first = _call(instance)
    warm_second = _call(instance)
    for label, call in (("第一次", warm_first), ("第二次", warm_second)):
        _assert_joint_scoring_ran(call, f"{form}/{index_state} {label}")
        assert list(call.ids) == list(EXPECTED), f"{form}/{index_state} {label}: 可见顺序不对: {call.ids}"
    assert warm_first.text == warm_second.text, (
        f"{form}/{index_state}: 冷缓存与热缓存的回应不同"
        f"\n第一次 errors={warm_first.errors} reasons={warm_first.reasons}"
        f"\n第二次 errors={warm_second.errors} reasons={warm_second.reasons}"
    )
    assert warm_first.text == _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED).text, (
        f"{form}/{index_state}: 变更前同进程与新进程不一致，测试环境不对称"
    )

    surface.catalog_tombstone(write_to, "mem:st-a", add=True)
    after = _call(instance)
    fresh_after = _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    _assert_joint_scoring_ran(after, f"{form}/{index_state} 加 tombstone 之后")
    assert "st-a" not in after.ids, f"{form}/{index_state}: tombstone 没有让 st-a 不可见: {after.ids}"
    # The formula-derived order for the two admitted rows.  It does not depend on
    # what a new process does to the catalogue, so it pins the staleness in the
    # direction the fresh-process comparison might miss.
    assert list(after.ids) == list(cjk_vault.STATS_TOMBSTONED_ORDER), (
        f"{form}/{index_state}: 加 tombstone 后同进程的顺序是 {after.ids}，"
        f"按公式只算 st-b、st-c 应为 {list(cjk_vault.STATS_TOMBSTONED_ORDER)}"
        f"（st-a 仍被计入语料统计）"
    )
    assert after.text == fresh_after.text, (
        f"{form}/{index_state}: 同进程读到了旧准入（catalog 变化没有让缓存失效）\n"
        f"同进程 ids={after.ids} scores={after.scores}\n"
        f"新进程 ids={fresh_after.ids} scores={fresh_after.scores}"
    )

    surface.catalog_tombstone(write_to, "mem:st-a", add=False)
    back = _call(instance)
    fresh_back = _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    assert list(back.ids) == list(EXPECTED), (
        f"{form}/{index_state}: 删除 tombstone 后同进程的顺序是 {back.ids}，"
        f"应为 {list(EXPECTED)}（st-a 应当回来）"
    )
    assert back.text == fresh_back.text, (
        f"{form}/{index_state}: 删除 tombstone 后同进程仍与新进程不同\n"
        f"同进程 ids={back.ids} scores={back.scores}\n"
        f"新进程 ids={fresh_back.ids} scores={fresh_back.scores}"
    )


def _joint_scoring_ran(call: surface.ToolCall) -> bool:
    """The predicate form of `_assert_joint_scoring_ran`."""
    if any(code.startswith("cjk_short_scoring") for code in call.errors):
        return False
    if any("unavailable" in item for item in call.errors):
        return False
    if any(reason.startswith("source_error") for reason in call.reasons):
        return False
    scores = call.scores
    return bool(scores) and all(score > 0.0 for score in scores)


def _assert_loud_step(
    call: surface.ToolCall,
    off: surface.ToolCall | None,
    expected: tuple[str, ...],
    what: str,
) -> str:
    """One answer of a loud-degradation cell; returns "joint" or the codes.

    A joint-scored answer must have the formula order.  A degraded one must
    (1) carry a reason code that names the unavailable path, (2) fall back to
    the original ordering -- the answer the setting-off twin vault gives in the
    same state, same step -- and (3) still show exactly the visible set (no
    leaked tombstoned row, no missing admitted row).
    """
    assert not call.is_error, f"{what}: 调用报错: {call.text[:300]!r}"
    if _joint_scoring_ran(call):
        assert list(call.ids) == list(expected), (
            f"{what}: 联合打分跑了，但顺序是 {call.ids}，按公式应为 {list(expected)}"
        )
        return "joint"
    loud = [item for item in call.errors if item.startswith(LOUD_PREFIXES)]
    assert loud, (
        f"{what}: 降级了但没有理由码（只接受以 {LOUD_PREFIXES} 开头的码）: "
        f"errors={call.errors} reasons={call.reasons} scores={call.scores}"
    )
    assert sorted(call.ids) == sorted(expected), (
        f"{what}: 降级回答的可见集合是 {call.ids}，应为 {sorted(expected)}（泄漏或缺行）"
    )
    if off is not None:
        assert not off.is_error, f"{what}: off 孪生库调用报错: {off.text[:300]!r}"
        assert _rows(call) == _rows(off), (
            f"{what}: 降级没有退回原排序（off 孪生库同一步的回答）\n"
            f"bm25 降级 rows={_rows(call)} errors={call.errors}\n"
            f"off      rows={_rows(off)} errors={off.errors}"
        )
    return "degraded:" + ",".join(loud)


def _assert_no_leak(call: surface.ToolCall, what: str) -> None:
    """The tombstoned memory appears nowhere in the answer, not only not in ids."""
    assert "st-a" not in call.ids, f"{what}: tombstone 之后 st-a 仍可见: {call.ids}"
    assert "st-a" not in call.text, f"{what}: tombstone 之后回应文本里仍出现 st-a: {call.text[:600]!r}"


def _loud_degradation_cell(form: str, index_state: str, tmp_path: Path, monkeypatch) -> None:
    """Scenario: catalog 变化后准入更新, for an unsupported catalog path form.

    r5 ruling: the form may degrade, but only loudly --

    * 有理由码: every degraded answer carries a code naming the unavailable path;
    * 退回原排序: a degraded answer equals the answer of a twin vault whose
      setting is `off`, built and called in lock step with the same catalog form;
    * 不陈旧: after the tombstone is added, and after it is removed, the same
      process answers byte for byte what a new process answers;
    * 不泄漏: the tombstoned row is absent from the answer (ids and text) of
      both processes, and a joint-scored answer has the two-row formula order
      (the hidden row is not in the statistics).

    Whether a call degrades is recorded, not required: R5-Q3 says the
    unsupported forms *may* degrade.
    """
    cell = f"{form}/{index_state}"
    env = cjk_env.child_env(cjk_env.fake_home(tmp_path))
    vault = _build_stats_vault(tmp_path, None, name=f"catalog-{form}")
    twin = _build_stats_vault(tmp_path, None, name=f"catalog-{form}-off")
    cjk_vault.set_setting(twin, '"off"')
    database = tmp_path / f"catalog-{form}-{index_state}.db"
    twin_database = tmp_path / f"catalog-{form}-{index_state}-off.db"
    surface.catalog_build(vault, database, env=env)
    surface.catalog_build(twin, twin_database, env=env)
    value, write_to = _catalog_form(form, database, tmp_path)
    twin_value, twin_write_to = _catalog_form(
        form, twin_database, tmp_path, link_name="catalog-link-off.db"
    )
    assert index_state == "built-with-the-catalog", cell
    assert not surface.notes_index(vault).exists(), f"{cell}: notes 索引不应预先存在"

    pattern: dict[str, str] = {}

    def both(label: str) -> tuple[surface.ToolCall, surface.ToolCall]:
        monkeypatch.setenv(cjk_env.CATALOG_DB_ENV, value)
        call = _call(instance)
        monkeypatch.setenv(cjk_env.CATALOG_DB_ENV, twin_value)
        off = _call(twin_instance)
        monkeypatch.setenv(cjk_env.CATALOG_DB_ENV, value)
        return call, off

    monkeypatch.setenv(cjk_env.CATALOG_HYBRID_ENV, "1")
    monkeypatch.setenv(cjk_env.CATALOG_DB_ENV, value)
    instance = _gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    twin_instance = _gateway(twin, clearance=CLEARANCE_PUBLIC_SHARED)

    first, first_off = both("第一次")
    pattern["第一次"] = _assert_loud_step(first, first_off, EXPECTED, f"{cell} 第一次")
    second, second_off = both("第二次")
    pattern["第二次"] = _assert_loud_step(second, second_off, EXPECTED, f"{cell} 第二次")
    if pattern["第一次"] == "joint" and pattern["第二次"] == "joint":
        assert first.text == second.text, f"{cell}: 冷缓存与热缓存的回应不同"
    fresh_before = _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    pattern["新进程-变更前"] = _assert_loud_step(fresh_before, None, EXPECTED, f"{cell} 新进程变更前")
    assert second.text == fresh_before.text, (
        f"{cell}: 变更前同进程（第二次）与新进程不一致\n"
        f"同进程 ids={second.ids} errors={second.errors}\n新进程 ids={fresh_before.ids} errors={fresh_before.errors}"
    )

    surface.catalog_tombstone(write_to, "mem:st-a", add=True)
    surface.catalog_tombstone(twin_write_to, "mem:st-a", add=True)
    after, after_off = both("加 tombstone")
    fresh_after = _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    tomb = cjk_vault.STATS_TOMBSTONED_ORDER
    pattern["加 tombstone"] = _assert_loud_step(after, after_off, tomb, f"{cell} 加 tombstone 之后")
    pattern["新进程-加 tombstone"] = _assert_loud_step(fresh_after, None, tomb, f"{cell} 新进程加 tombstone 之后")
    _assert_no_leak(after, f"{cell} 加 tombstone 之后（同进程）")
    _assert_no_leak(fresh_after, f"{cell} 加 tombstone 之后（新进程）")
    assert after.text == fresh_after.text, (
        f"{cell}: 加 tombstone 后同进程读到了旧准入（陈旧）\n"
        f"同进程 ids={after.ids} scores={after.scores} errors={after.errors}\n"
        f"新进程 ids={fresh_after.ids} scores={fresh_after.scores} errors={fresh_after.errors}"
    )

    surface.catalog_tombstone(write_to, "mem:st-a", add=False)
    surface.catalog_tombstone(twin_write_to, "mem:st-a", add=False)
    back, back_off = both("删 tombstone")
    fresh_back = _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    pattern["删 tombstone"] = _assert_loud_step(back, back_off, EXPECTED, f"{cell} 删 tombstone 之后")
    pattern["新进程-删 tombstone"] = _assert_loud_step(fresh_back, None, EXPECTED, f"{cell} 新进程删 tombstone 之后")
    assert back.text == fresh_back.text, (
        f"{cell}: 删 tombstone 后同进程仍与新进程不同（陈旧）\n"
        f"同进程 ids={back.ids} errors={back.errors}\n新进程 ids={fresh_back.ids} errors={fresh_back.errors}"
    )

    target = os.environ.get(ADMCACHE_RECORD_ENV)
    if target:
        import json

        with open(target, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"cell": cell, "pattern": pattern}, ensure_ascii=False) + "\n")


def test_a_catalog_change_invalidates_a_warm_cache(tmp_path: Path, monkeypatch) -> None:
    """Requirement: 准入 id 缓存
    Scenario: catalog 变化后准入更新 (the cache is really warm)

    The product writes the catalogue database itself on the first search (the
    projection registration), which refreshes its ctime and keeps the generation
    inside the 2 second racy window -- so the test above never has a warm cache
    and cannot tell "recomputed" from "served from the cache".  This one waits
    for the generation to settle before the tombstone is written.

    Mutation evidence: a generation that drops the signature of the catalogue
    database survives the test above and is killed by this one.
    """
    vault = _build_stats_vault(tmp_path, None, name="warm-catalog")
    database = tmp_path / "catalog-warm.db"
    surface.catalog_build(vault, database, env=cjk_env.child_env(cjk_env.fake_home(tmp_path)))
    monkeypatch.setenv(cjk_env.CATALOG_HYBRID_ENV, "1")
    monkeypatch.setenv(cjk_env.CATALOG_DB_ENV, str(database))

    instance = _gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    warm = _call(instance)
    _assert_joint_scoring_ran(warm, "warm-catalog 变更前")
    assert list(warm.ids) == list(EXPECTED), f"变更前的可见顺序不对: {warm.ids}"

    time.sleep(SETTLE_SECONDS)
    warm_again = _call(instance)
    _assert_joint_scoring_ran(warm_again, "warm-catalog 静置后")
    assert warm_again.text == warm.text, "静置后两次回应不同"

    surface.catalog_tombstone(database, "mem:st-a", add=True)
    after = _call(instance)
    fresh_after = _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    _assert_joint_scoring_ran(after, "warm-catalog 加 tombstone 之后")
    assert "st-a" not in after.ids, (
        f"缓存变热后 tombstone 没有让 st-a 不可见: {after.ids}"
    )
    assert list(after.ids) == list(cjk_vault.STATS_TOMBSTONED_ORDER), (
        f"warm-catalog: 加 tombstone 后同进程的顺序是 {after.ids}，"
        f"按公式只算 st-b、st-c 应为 {list(cjk_vault.STATS_TOMBSTONED_ORDER)}"
    )
    assert after.text == fresh_after.text, (
        f"warm-catalog: 加 tombstone 后同进程仍与新进程不同\n"
        f"同进程 ids={after.ids} scores={after.scores}\n"
        f"新进程 ids={fresh_after.ids} scores={fresh_after.scores}"
    )


def test_a_catalog_change_in_the_wal_invalidates_the_cache(tmp_path: Path, monkeypatch) -> None:
    """Requirement: 准入 id 缓存
    Scenario: catalog 变化后准入更新 (写入落在 -wal)

    The generation names "catalog 库文件与其 -wal 的签名", so a change that only
    reaches the write-ahead log must invalidate the admitted set as well.
    """
    vault = _build_stats_vault(tmp_path, None, name="catalog-wal")
    database = tmp_path / "catalog-wal.db"
    surface.catalog_build(vault, database, env=cjk_env.child_env(cjk_env.fake_home(tmp_path)))
    monkeypatch.setenv(cjk_env.CATALOG_HYBRID_ENV, "1")
    monkeypatch.setenv(cjk_env.CATALOG_DB_ENV, str(database))

    instance = _gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    warm = _call(instance)
    _assert_joint_scoring_ran(warm, "catalog-wal 变更前")
    assert list(warm.ids) == list(EXPECTED), f"变更前的可见顺序不对: {warm.ids}"

    # The handle stays open: closing the last connection checkpoints the log
    # into the main database, and the change would no longer be WAL-only.
    handle = surface.catalog_tombstone(database, "mem:st-a", add=True, wal=True)
    try:
        sidecars = sorted(path.name for path in tmp_path.glob("catalog-wal.db*"))
        assert any(name.endswith("-wal") for name in sidecars), f"写入没有落到 -wal: {sidecars}"
        wal_file = tmp_path / "catalog-wal.db-wal"
        assert wal_file.stat().st_size > 0, "-wal 是空文件，写入已经 checkpoint 回主库"
        after = _call(instance)
        fresh_after = _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED)
        _assert_joint_scoring_ran(after, "catalog-wal 加 tombstone 之后")
        assert "st-a" not in after.ids, f"tombstone 没有让 st-a 不可见: {after.ids}"
        assert after.text == fresh_after.text, (
            f"-wal 里的变化没有让缓存失效\n同进程 ids={after.ids} scores={after.scores}\n"
            f"新进程 ids={fresh_after.ids} scores={fresh_after.scores}"
        )
    finally:
        assert handle is not None
        handle.close()


def test_a_catalog_environment_change_invalidates_the_cache(tmp_path: Path, monkeypatch) -> None:
    """Requirement: 准入 id 缓存
    Scenario: catalog 变化后准入更新 (修改 MEMFW_CATALOG_ADMIT_HYBRID / MEMFW_CATALOG_DB 的值)

    The generation carries the two environment values, so switching the catalog
    (or turning the hybrid admission off) must not be served from the set that
    was computed for the previous values.
    """
    vault = _build_stats_vault(tmp_path, None, name="catalog-env")
    plain = tmp_path / "catalog-plain.db"
    marked = tmp_path / "catalog-marked.db"
    env = cjk_env.child_env(cjk_env.fake_home(tmp_path))
    surface.catalog_build(vault, plain, env=env)
    surface.catalog_build(vault, marked, env=env)
    surface.catalog_tombstone(marked, "mem:st-a", add=True)

    monkeypatch.setenv(cjk_env.CATALOG_HYBRID_ENV, "1")
    monkeypatch.setenv(cjk_env.CATALOG_DB_ENV, str(plain))
    first = _call(_gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED))
    second = _call(_gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED))
    _assert_joint_scoring_ran(first, "catalog-env 无 tombstone")
    assert first.text == second.text
    assert list(first.ids) == list(EXPECTED), f"无 tombstone 的 catalog 下顺序不对: {first.ids}"

    monkeypatch.setenv(cjk_env.CATALOG_DB_ENV, str(marked))
    switched = _call(_gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED))
    fresh_switched = _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    assert "st-a" not in switched.ids, f"换了 catalog 之后 st-a 仍然可见: {switched.ids}"
    assert switched.text == fresh_switched.text, "换 catalog 后同进程与新进程不同"

    monkeypatch.setenv(cjk_env.CATALOG_HYBRID_ENV, "0")
    off_hybrid = _call(_gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED))
    fresh_off_hybrid = _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    assert list(off_hybrid.ids) == list(EXPECTED), f"关掉 hybrid 之后 st-a 应当回来: {off_hybrid.ids}"
    assert off_hybrid.text == fresh_off_hybrid.text, "关掉 hybrid 后同进程与新进程不同"


# --------------------------------------------------------------------------- #
# 不同准入参数 SHALL 分开存放
# --------------------------------------------------------------------------- #
def test_two_clearances_do_not_share_one_admitted_set(tmp_path: Path) -> None:
    """Requirement: 准入 id 缓存 (不同准入参数 SHALL 分开存放)
    Scenario: 冷热缓存响应相同

    The remote default clearance hides the local-private memory, the local one
    admits every level; alternating between them in one process must answer each
    request from its own admitted set.
    """
    vault = _build_stats_vault(tmp_path, "privacy", name="keys-clearance")
    remote = _gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    local = _gateway(vault, clearance=CLEARANCE_ALL)

    remote_first = _call(remote)
    local_first = _call(local)
    remote_second = _call(remote)
    local_second = _call(local)

    assert remote_first.text == remote_second.text == _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED).text
    assert local_first.text == local_second.text == _fresh(vault, clearance=CLEARANCE_ALL).text
    assert remote_first.text != local_first.text, "两种 clearance 的回应相同，测试是空的"
    assert HIDDEN_ID not in remote_first.ids and HIDDEN_ID in local_first.ids


def test_two_as_of_values_do_not_share_one_admitted_set(tmp_path: Path) -> None:
    """Requirement: 准入 id 缓存 (history / as_of 是缓存键的一部分)
    Scenario: 冷热缓存响应相同

    `as_of` is not in the tool schema but the retriever honours it (the command
    line documents `--as-of`); ASSUMPTION A8.  A memory created after the
    point in time must not be counted for that request, and the two requests
    must not share one admitted set.
    """
    env = cjk_env.child_env(cjk_env.fake_home(tmp_path))
    memories = list(cjk_vault.STATS_VISIBLE_MEMORIES) + [
        cjk_vault.Memory(
            "st-late",
            "合成记忆 st-late",
            cjk_vault.padded_terms(["备份"], 60),
            created_at="2026-06-01T00:00:00.000000Z",
            recorded_at="2026-06-01T00:00:00.000000Z",
        )
    ]
    vault = cjk_vault.build_vault(tmp_path / "keys-as-of", memories, env=env)
    cjk_vault.age_memory_mtimes(vault)
    cjk_vault.set_setting(vault, '"bm25"')

    instance = _gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    early = _call(instance, as_of="2026-03-01T00:00:00Z")
    late = _call(instance, as_of="2026-12-01T00:00:00Z")
    early_again = _call(instance, as_of="2026-03-01T00:00:00Z")

    assert "st-late" not in early.ids, f"as_of 之前的记忆出现在结果里: {early.ids}"
    assert "st-late" in late.ids, f"as_of 之后的记忆没有出现: {late.ids}"
    assert early.text == early_again.text == _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED, as_of="2026-03-01T00:00:00Z").text
    assert late.text == _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED, as_of="2026-12-01T00:00:00Z").text
    assert early.text != late.text, "两个 as_of 的回应相同，测试是空的"


def test_source_and_tenant_do_not_share_one_admitted_set(tmp_path: Path) -> None:
    """Requirement: 准入 id 缓存 (sources 与 tenant 是缓存键的一部分)
    Scenario: 冷热缓存响应相同
    """
    vault = _build_stats_vault(tmp_path, "source", name="keys-source")
    instance = _gateway(vault, clearance=CLEARANCE_ALL)
    filtered = _call(instance, source=SOURCE_FILTER)
    unfiltered = _call(instance)
    filtered_again = _call(instance, source=SOURCE_FILTER)
    assert HIDDEN_ID not in filtered.ids and HIDDEN_ID in unfiltered.ids
    assert filtered.text == filtered_again.text == _fresh(vault, clearance=CLEARANCE_ALL, source=SOURCE_FILTER).text
    assert unfiltered.text == _fresh(vault, clearance=CLEARANCE_ALL).text
    assert filtered.text != unfiltered.text, "source 过滤没有改变回应，测试是空的"

    plain = _call(_gateway(vault, clearance=CLEARANCE_ALL))
    scoped = _call(_gateway(vault, clearance=CLEARANCE_ALL, tenant="t-alpha"))
    scoped_again = _call(_gateway(vault, clearance=CLEARANCE_ALL, tenant="t-alpha"))
    assert scoped.ids == [], f"另一个租户的记忆不应出现: {scoped.ids}"
    assert scoped.text == scoped_again.text == _fresh(vault, clearance=CLEARANCE_ALL, tenant="t-alpha").text
    assert scoped.text != plain.text, "租户没有改变回应，测试是空的"


def _parameter_sets(count: int) -> list[dict[str, Any]]:
    """`count` distinct admission-parameter combinations."""
    combinations: list[dict[str, Any]] = []
    for index in range(count):
        combinations.append(
            {
                "clearance": CLEARANCE_PUBLIC_SHARED if index % 2 == 0 else CLEARANCE_ALL,
                "source": SOURCE_FILTER if index % 3 == 0 else None,
                "tenant": "t-alpha" if index % 5 == 0 else None,
                "as_of": "2025-01-01T00:00:00Z" if index % 7 == 0 else "2026-03-01T00:00:00Z",
            }
        )
    return combinations


def test_more_than_thirty_two_parameter_sets_stay_separate(tmp_path: Path) -> None:
    """Requirement: 准入 id 缓存 (条目数有上限，超出按最久未用淘汰)

    The cap (32 entries) is an implementation limit of a MAY-cache; what the
    caller can observe is that eviction never hands one request the answer of
    another.  Forty combinations are asked twice each, interleaved, so the
    least-recently-used entries have been evicted by the time they are asked
    again.  The vault carries both flavours of hidden row, so clearance and
    source each change the answer.
    """
    env = cjk_env.child_env(cjk_env.fake_home(tmp_path))
    vault = cjk_vault.build_vault(
        tmp_path / "keys-many", cjk_vault.stats_memories_both_hidden(), env=env
    )
    cjk_vault.age_memory_mtimes(vault)
    cjk_vault.set_setting(vault, '"bm25"')
    combinations = _parameter_sets(40)
    answers: dict[int, str] = {}
    for index, combination in enumerate(combinations):
        instance = _gateway(
            vault, clearance=combination["clearance"], tenant=combination["tenant"]
        )
        answers[index] = _call(
            instance, source=combination["source"], as_of=combination["as_of"]
        ).text
    for index, combination in enumerate(combinations):
        instance = _gateway(
            vault, clearance=combination["clearance"], tenant=combination["tenant"]
        )
        again = _call(instance, source=combination["source"], as_of=combination["as_of"]).text
        assert again == answers[index], (
            f"第 {index} 组参数 {combination} 的第二次回答与第一次不同："
            f"缓存条目被淘汰后答错了请求"
        )
    distinct = {text for text in answers.values()}
    assert len(distinct) >= 4, (
        f"40 组参数只产生 {len(distinct)} 种回答，参数没有真正分开存放: {sorted(distinct)[:2]}"
    )


# --------------------------------------------------------------------------- #
# 缓存 SHALL NOT 写盘
# --------------------------------------------------------------------------- #
#: The only files a search may touch: every call appends an access event to
#: the vault's event log (pre-existing behaviour, identical on the baseline).
EVENT_LOG_FILES = ("events.jsonl", "events.state.json")


def _vault_digests(vault: Path) -> dict[str, str]:
    return {
        str(path.relative_to(vault)): surface.index_sha256(path)
        for path in sorted(vault.rglob("*"))
        if path.is_file()
    }


def test_the_admission_cache_is_never_written_to_disk(tmp_path: Path) -> None:
    """Requirement: 准入 id 缓存 (缓存 SHALL NOT 写盘或跨进程共享)

    The admitted-id set is a per-process value.  Warming it must not add a file
    to the vault, must not change the notes index, and must not change anything
    but the access-event log the product appends to on every call.
    """
    vault = _build_stats_vault(tmp_path, "privacy", name="no-disk")
    instance = _gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    _call(instance)
    before = _vault_digests(vault)
    index_before = surface.index_sha256(surface.notes_index(vault))

    for _ in range(3):
        _call(instance)
    _call(_gateway(vault, clearance=CLEARANCE_ALL))

    after = _vault_digests(vault)
    assert set(after) == set(before), (
        f"调用后 vault 里多出或少了文件: {sorted(set(after) ^ set(before))}"
    )
    changed = {key for key in before if before[key] != after[key]}
    assert changed <= set(EVENT_LOG_FILES), (
        f"调用后这些文件被改写（准入缓存不得写盘）: {sorted(changed - set(EVENT_LOG_FILES))}"
    )
    assert surface.index_sha256(surface.notes_index(vault)) == index_before, (
        "notes 索引在缓存变热后被改写了"
    )


# --------------------------------------------------------------------------- #
# 2 秒窗口内的修改不会读到旧准入
# --------------------------------------------------------------------------- #
def test_a_change_inside_the_two_second_window_is_not_served_from_the_cache(tmp_path: Path) -> None:
    """Requirement: 准入 id 缓存
    Scenario: 2 秒窗口内的修改不会读到旧准入

    GIVEN 原生模式、设置为 bm25，记忆 M 刚在 2 秒内写入（public）
    WHEN 调用一次后，在同一 2 秒窗口内把 M 改为 local-private，并保持 size 与
         mtime_ns 不变，再调用一次
    THEN 第二次响应中不含 M，且与新进程中的响应逐字节相同
    """
    env = cjk_env.child_env(cjk_env.fake_home(tmp_path))
    vault = cjk_vault.build_vault(tmp_path / "racy", list(cjk_vault.STATS_VISIBLE_MEMORIES), env=env)
    cjk_vault.set_setting(vault, '"bm25"')
    for memory in cjk_vault.STATS_VISIBLE_MEMORIES:
        cjk_vault.touch_memory(vault, memory.id)

    instance = _gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    warm = _call(instance)
    _assert_joint_scoring_ran(warm, "2 秒窗口 变更前")
    assert list(warm.ids) == list(EXPECTED), f"变更前的可见顺序不对: {warm.ids}"

    cjk_vault.rewrite_memory_keeping_size_and_mtime(
        vault, "st-a", privacy="local-private", must_keep=("备份",)
    )
    after = _call(instance)
    fresh_after = _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    _assert_joint_scoring_ran(after, "2 秒窗口 变更后")
    assert "st-a" not in after.ids, f"2 秒窗口内的修改没有生效: {after.ids}"
    assert after.text == fresh_after.text, "2 秒窗口内的修改被旧准入盖住了"


# --------------------------------------------------------------------------- #
# pending 事务时准入为空集且不缓存
# --------------------------------------------------------------------------- #
def test_a_pending_transaction_does_not_leave_an_empty_admission_set_in_the_cache(
    tmp_path: Path,
) -> None:
    """Requirement: 准入 id 缓存
    Scenario: pending 事务时准入为空集且不缓存 (the half that is observable)

    GIVEN 原生模式、设置为 bm25，仓库处于一次未完成写事务（pending）中
    WHEN 用含 CJK 短词的查询调用 memory_search
    THEN 联合打分不返回任何记忆（结果与准入拒绝全部记忆时相同）
    WHEN 事务完成（不改任何记忆文件）后再调用
    THEN 结果与新进程中对同一 vault 调用的结果逐字节相同（说明 pending 时的空集没有被缓存）

    Only the second half is asserted here.  The first half is not constructible
    from a public entry in the shape the spec describes: a vault that carries the
    pending-transaction marker is refused by the whole call ("A pending
    transaction needs explicit `memfw recover`") instead of answering with an
    empty joint result, so there is no response to compare with "admission
    rejected everything".  What is asserted instead is that the pending state is
    never served from the warm cache, and that nothing of it survives.
    See the report (QUESTION) and README "未决问题".
    """
    vault = _build_stats_vault(tmp_path, None, name="pending")
    instance = _gateway(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    warm = _call(instance)
    _assert_joint_scoring_ran(warm, "pending 之前")
    assert list(warm.ids) == list(EXPECTED), f"pending 之前的可见顺序不对: {warm.ids}"

    markers = [vault / name for name in cjk_env.PENDING_MARKERS]
    for marker in markers:
        marker.write_text("{}", encoding="utf-8")
    try:
        pending = _call(instance)
        assert pending.text != warm.text, "pending 事务期间仍然返回了缓存里的答案"
    finally:
        for marker in markers:
            marker.unlink(missing_ok=True)

    after = _call(instance)
    fresh_after = _fresh(vault, clearance=CLEARANCE_PUBLIC_SHARED)
    _assert_joint_scoring_ran(after, "pending 之后")
    assert list(after.ids) == list(EXPECTED), (
        f"pending 时的空准入集被缓存了: {after.ids}（期望 {list(EXPECTED)}）"
    )
    assert after.text == fresh_after.text, "事务完成后同进程与新进程不同"


@pytest.mark.skip(
    reason=(
        "Q12（design「minimax r3 验收 REJECT 的裁定」）：带 pending 标记的 vault 会被整个调用"
        "拒绝，没有可比对的回应，这一半由开发单测覆盖；可观察的那一半见上一条测试。"
    )
)
def test_a_pending_transaction_leaves_the_joint_result_empty(tmp_path: Path) -> None:
    """Requirement: 准入 id 缓存
    Scenario: pending 事务时准入为空集且不缓存 (the first half)

    GIVEN 原生模式、设置为 bm25，仓库处于一次未完成写事务（pending）中
    WHEN 用含 CJK 短词的查询调用 memory_search
    THEN 联合打分不返回任何记忆（结果与准入拒绝全部记忆时相同）

    Skipped on purpose: the scenario needs a response to compare with "admission
    rejected everything", and a vault that carries the pending marker is refused
    by the whole call instead of answering with an empty joint result.  The
    observable half -- that nothing of the pending state is cached -- is asserted
    by
    `test_a_pending_transaction_does_not_leave_an_empty_admission_set_in_the_cache`.
    """
    raise AssertionError("此测试按 Q12 标注跳过；若它被执行，说明 skip 标记被移除了")

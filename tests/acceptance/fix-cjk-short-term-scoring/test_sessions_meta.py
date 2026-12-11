# ruff: noqa: E501
"""Acceptance tests -- r4/r5 regression: a hand-edited conversation-store meta
never makes every sync recompute the whole session summary.

Normative documents:

* design「同源定向复审 #4 裁定」1: "I1 必修，不降级。修法只要一行，而且不修会留下
  一个不会自愈的 30 多秒 ingest 性能坑。按审计给的修法：整表重算这个分支加前提
  `version==VERSION and WRITE_GEN_KEY in meta`；其他状态保持 stale，提示 rebuild。
  补回归测试，覆盖审计列出的两种手改状态。";
* design「r4 交付裁定」3: "M3 全量重算在写事务里完成，接受。只有触发器缺失或代际
  被人手改时才会走到这条路径";
* docs/history.md: `sessions status` reports `absent` / `ok` / `stale`, and a
  stale table also reports `repair`: `sync` or `rebuild`.

This module is the r4/r5 regression the acceptance card asks for: **red on r3,
green on r5**.  The two hand-edited states are the ones the audit named:

* `write_gen_missing` -- the `sessions_write_gen` meta key is gone;
* `version_2_gens_differ` -- `sessions_version` is no longer `"1"` **and** the
  two generations differ.

What is asserted for each state, after a healthy store has been built and the
summary table exists:

1. an ingest that changes one session and leaves the others untouched does
   **not** recompute the whole table: a marker row that only a whole-table
   recompute could repair survives, while the *changed* session's row is still
   refreshed (the dirty-key path keeps working -- the table is stale, not
   frozen);
2. `sessions status` reports `stale` **and** `repair: rebuild`, which is the
   "提示 rebuild" the ruling asks for.  r3 has no `repair` field at all, so on r3
   this is the **only** assertion that fails -- a *proxy* red, because r3 never
   had the defect.  The ref that actually had it is **r4 `094031b5`**, where the
   structural assertion of item 1 fails first (a *behaviour* red: r4 recomputed
   the whole table on every sync).  The card asks for r3-red / r5-green and that
   holds; r4 is in the matrix as well so the two reds are told apart;
3. the public read path stays correct while the table is stale: `conversations
   list` groups the turns instead of serving the stale row;
4. a second ingest with no change at all behaves the same way, so the cost is
   not paid on *every* sync;
5. the ingest in the hand-edited state is not slower than a healthy ingest by
   more than a factor (the card's "ingest 时间与 r3 同一量级"); the measured
   seconds are recorded next to the assertion and, when
   `MEMFW_SESSIONS_META_RECORD` is set, appended to that file as JSON;
6. `sessions rebuild` restores `ok`, repairs the marker row and drops the
   `repair` field, and a later ingest keeps it `ok`.

The ingestion entry point is the shipped Python API
(`memfw.history.conversations.ConversationStore.ingest` with a synthetic reader
registered in `memfw.history.sources.READERS`): there is no command line that
ingests arbitrary agent sources.  Everything that is *observed* is public: the
`memfw conversations sessions status|rebuild` and `memfw conversations list`
commands, plus read-only SQLite introspection of the store the product wrote.
The hand edits themselves are SQLite fault injection, the same technique the
rest of the suite uses.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterator

import _cjk_env as cjk_env
import _cjk_surface as surface
import pytest
from memfw.history import conversations as history
from memfw.history import sources
from memfw.history.sources import base

#: The synthetic agent whose reader this module registers.
AGENT = "acceptance-fake"
#: How many sessions the store holds.  Every session is one `_sync_sessions` per
#: ingest, so this is also the number of syncs a regression would pay for.
SESSIONS = 40
#: Turns per session.
TURNS = 100
#: The session whose source file gains one turn before the measured ingest.
CHANGED = "sess-7"
#: The session whose summary row is corrupted as the "a whole-table recompute
#: would repair this" marker.  It must not be the changed session: that row is
#: legitimately refreshed through the dirty-key path.
MARKER = "sess-3"
#: The impossible turn count written into the marker row.
MARKER_TURNS = 999999
#: The two hand-edited states the audit named.
STATES = ("write_gen_missing", "version_2_gens_differ")
#: Where the measured seconds are appended when the runner asks for a record.
RECORD_ENV = "MEMFW_SESSIONS_META_RECORD"

META_WRITE_GEN = "sessions_write_gen"
META_SYNCED_GEN = "sessions_synced_gen"
META_VERSION = "sessions_version"


class _Reader:
    """A synthetic agent reader over `.acceptance-fake/sessions/*.jsonl`."""

    agent = AGENT
    default_roots = [".acceptance-fake/sessions"]

    def sessions(self, root_path: Path) -> Iterator[Any]:
        for path in sorted(Path(root_path).glob("*.jsonl")):
            raw = json.loads(path.read_text(encoding="utf-8"))
            yield base.SessionLocator(
                agent=self.agent,
                path=path,
                key=f"{self.agent}:{raw['session_id']}",
                session_id=raw["session_id"],
                fingerprint=hashlib.sha256(path.read_bytes()).hexdigest(),
            )

    def read(self, locator: Any, *, after: int = -1) -> Iterator[Any]:
        raw = json.loads(Path(locator.path).read_text(encoding="utf-8"))
        for offset, turn in enumerate(raw["turns"]):
            if offset <= after:
                continue
            yield base.ConversationRecord(
                agent=self.agent,
                session_id=raw["session_id"],
                offset=offset,
                turn=offset,
                role=turn["role"],
                text=turn["text"],
                timestamp=turn["ts"],
                cwd="/synthetic",
                project="synthetic",
                model="fake",
                origin="interactive",
                parent_session="",
            )


@pytest.fixture(autouse=True)
def _registered_reader() -> Iterator[None]:
    """The synthetic reader is registered for the duration of one test."""
    previous = sources.READERS.get(AGENT)
    sources.READERS[AGENT] = _Reader
    try:
        yield
    finally:
        if previous is None:
            sources.READERS.pop(AGENT, None)
        else:
            sources.READERS[AGENT] = previous


def _write_source(source_root: Path, session_id: str, turns: int) -> None:
    payload = {
        "session_id": session_id,
        "turns": [
            {
                "role": "user" if index % 2 == 0 else "assistant",
                "text": f"zephyr turn {session_id}-{index}",
                "ts": "2026-01-01T00:00:00Z",
            }
            for index in range(turns)
        ],
    }
    (source_root / f"{session_id}.jsonl").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def _build(tmp_path: Path, name: str) -> tuple[Path, Path, Path, float]:
    """A vault, a store with `SESSIONS` sessions, its sources and a healthy ingest time.

    The last element is the seconds of an incremental ingest of exactly the
    shape the hand-edited one has -- one changed session, the rest untouched --
    measured while the meta is still clean, so the timing comparison is
    apples to apples.
    """
    home = cjk_env.fake_home(tmp_path / name)
    source_root = Path(home["HOME"]) / ".acceptance-fake" / "sessions"
    source_root.mkdir(parents=True, exist_ok=True)
    vault = Path(home["HOME"]) / "vault"
    vault.mkdir(parents=True, exist_ok=True)
    (vault / "vault.yaml").write_text(
        "schema_version: 1\nconversation_share:\n  enabled: true\n", encoding="utf-8"
    )
    store = Path(home["HOME"]) / "store.sqlite3"
    for index in range(SESSIONS):
        _write_source(source_root, f"sess-{index}", TURNS)
    _ingest(store, source_root)
    _cli(vault, store, "sessions", "rebuild")
    status = _status(vault, store)
    assert status.get("state") == "ok", f"{name}: 预置的会话库不是 ok: {status}"
    _write_source(source_root, CHANGED, TURNS + 1)
    _, healthy_seconds = _ingest(store, source_root)
    return vault, store, source_root, healthy_seconds


def _ingest(store: Path, source_root: Path) -> tuple[dict[str, Any], float]:
    """One ingest through the shipped API; returns its counts and its seconds."""
    handle = history.ConversationStore(store)
    started = time.monotonic()
    try:
        counts = handle.ingest(_Reader(), [base.StoreRoot(path=source_root, origin="interactive")])
    finally:
        elapsed = time.monotonic() - started
        close = getattr(handle, "close", None)
        if callable(close):
            close()
    try:
        summary: dict[str, Any] = dict(counts or {})
    except TypeError:  # a counts object that is not a mapping
        summary = {"repr": repr(counts)[:200]}
    return summary, elapsed


def _cli(vault: Path, store: Path, *args: str) -> dict[str, Any]:
    proc = surface.run_cli(
        "conversations", *args, "--root", str(vault), "--store", str(store), check=False
    )
    assert proc.returncode == 0, (
        f"memfw conversations {' '.join(args)} 退出码 {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-1500:]}\nstderr:\n{proc.stderr[-1500:]}"
    )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:  # pragma: no cover - a shape change
        raise AssertionError(
            f"memfw conversations {' '.join(args)} 的输出不是 JSON: {exc}\n{proc.stdout[-800:]}"
        ) from exc


def _status(vault: Path, store: Path) -> dict[str, Any]:
    return _cli(vault, store, "sessions", "status")


def _listed_turns(vault: Path, store: Path, session_id: str) -> int:
    """The turn count the public `conversations list` reports for one session."""
    payload = _cli(vault, store, "list", "--limit", str(SESSIONS + 5))
    for row in payload.get("sessions") or []:
        if row.get("session_id") == session_id:
            return int(row["turns"])
    raise AssertionError(
        f"conversations list 没有返回 {session_id}: "
        f"{[row.get('session_id') for row in payload.get('sessions') or []]}"
    )


def _summary_turns(store: Path, session_id: str) -> int:
    with surface.sqlite_readonly(store) as connection:
        row = connection.execute(
            "SELECT turns FROM conversation_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
    assert row is not None, f"汇总表里没有 {session_id}"
    return int(row[0])


def _meta(store: Path) -> dict[str, str]:
    with surface.sqlite_readonly(store) as connection:
        return {str(key): str(value) for key, value in connection.execute("SELECT key, value FROM conversation_meta")}


def _hand_edit(store: Path, state: str) -> None:
    """The audit's two hand-edited states, written straight into the store."""
    connection = sqlite3.connect(str(store))
    try:
        if state == "write_gen_missing":
            connection.execute("DELETE FROM conversation_meta WHERE key = ?", (META_WRITE_GEN,))
        elif state == "version_2_gens_differ":
            connection.execute(
                "UPDATE conversation_meta SET value = '2' WHERE key = ?", (META_VERSION,)
            )
            connection.execute(
                "UPDATE conversation_meta SET value = '7' WHERE key = ?", (META_WRITE_GEN,)
            )
        else:  # pragma: no cover - the parametrisation is closed
            raise AssertionError(f"未知的手改状态: {state}")
        connection.commit()
    finally:
        connection.close()


def _corrupt_marker(store: Path) -> None:
    connection = sqlite3.connect(str(store))
    try:
        connection.execute(
            "UPDATE conversation_sessions SET turns = ? WHERE session_id = ?",
            (MARKER_TURNS, MARKER),
        )
        connection.commit()
    finally:
        connection.close()


def _record(state: str, measurements: dict[str, Any]) -> None:
    target = os.environ.get(RECORD_ENV)
    if not target:
        return
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"state": state, **measurements}, ensure_ascii=False) + "\n")


@pytest.mark.parametrize("state", STATES)
def test_a_hand_edited_meta_never_recomputes_the_whole_table(
    state: str, tmp_path: Path
) -> None:
    """Requirement: 会话汇总表（conversation_sessions）的代际记账
    Scenario: meta 被人手改后不整表重算，status 提示 rebuild，rebuild 后恢复

    GIVEN 一个健康的会话库（SESSIONS 个会话、汇总表已建、status 为 ok）
    WHEN meta 被手改成审计点名的两种状态之一，且某个**未变化**会话的汇总行被写坏
    THEN 一次 ingest（1 个会话变化、其余未变）不做整表重算：坏行仍在，
         而变化会话的那一行仍被脏键路径刷新
    AND `sessions status` 报 `stale` 且 `repair: rebuild`
    AND `conversations list` 仍给出真实 turn 数（读方回退分组 SQL）
    AND 第二次无变化 ingest 行为相同（代价不是每次 sync 都付）
    AND 手改状态下的 ingest 耗时与健康 ingest 同一量级
    AND `sessions rebuild` 后 status 回到 ok、坏行被修好、`repair` 字段消失
    """
    vault, store, source_root, healthy_seconds = _build(tmp_path, f"sessions-{state}")
    _write_source(source_root, CHANGED, TURNS + 2)
    _hand_edit(store, state)
    _corrupt_marker(store)
    assert _summary_turns(store, MARKER) == MARKER_TURNS, "标记行没有写坏，测试是空的"
    assert _meta(store).get(META_VERSION) != "1" or META_WRITE_GEN not in _meta(store), (
        f"{state}: 手改没有生效: {_meta(store)}"
    )

    counts, bad_seconds = _ingest(store, source_root)
    status = _status(vault, store)
    measurements = {
        "sessions": SESSIONS,
        "turns_per_session": TURNS,
        "healthy_ingest_seconds": round(healthy_seconds, 3),
        "bad_ingest_seconds": round(bad_seconds, 3),
        "counts": counts,
        "status": status,
    }
    # Recorded before the assertions, so a ref that fails them still leaves the
    # measured seconds behind for the report's "同一量级" comparison.
    _record(state, measurements)

    assert status.get("state") == "stale", (
        f"{state}: 手改 meta 后 status 应为 stale（表保持 stale、提示 rebuild），实际 {status}"
    )
    # The structural assertions come first: they are the ones that fail on the
    # ref that actually had the defect (r4 `094031b5`, which recomputed the whole
    # table on every sync).  The `repair` hint below is an r5 addition, so on r3 --
    # which never had the defect -- it is the only red assertion.
    assert _summary_turns(store, MARKER) == MARKER_TURNS, (
        f"{state}: 整表重算发生了——未变化会话的坏行被修好了，"
        f"说明每次 sync 都在重算整张表（{bad_seconds:.3f} s）"
    )
    assert _summary_turns(store, CHANGED) == TURNS + 2, (
        f"{state}: 变化会话的那一行没有被脏键路径刷新，表被冻住了: "
        f"{_summary_turns(store, CHANGED)}"
    )
    assert _listed_turns(vault, store, MARKER) == TURNS, (
        f"{state}: stale 时公开读路径应回退分组 SQL，list 给出的却是坏行: "
        f"{_listed_turns(vault, store, MARKER)}"
    )
    assert status.get("repair") == "rebuild", (
        f"{state}: stale 的会话汇总表应提示 repair: rebuild（只有 rebuild 能修），实际 {status}"
    )

    # The cost is not paid on every sync: an ingest with no change at all keeps
    # the table stale and the marker row untouched.
    _, repeat_seconds = _ingest(store, source_root)
    measurements["repeat_bad_ingest_seconds"] = round(repeat_seconds, 3)
    status_again = _status(vault, store)
    assert _summary_turns(store, MARKER) == MARKER_TURNS, (
        f"{state}: 第二次 ingest 又整表重算了"
    )
    assert status_again.get("state") == "stale" and status_again.get("repair") == "rebuild", (
        f"{state}: 第二次 ingest 后 status 变了: {status_again}"
    )

    # The card's timing criterion, measured against a healthy ingest of the same
    # shape on the same store (clean meta, one changed session).  The structural
    # assertions above carry the verdict; this one only has to catch a regression
    # that is orders of magnitude slower.
    _record(state, measurements)
    assert bad_seconds <= 5 * healthy_seconds + 0.5, (
        f"{state}: 手改状态下的 ingest {bad_seconds:.3f} s，健康 ingest "
        f"{healthy_seconds:.3f} s——不在同一量级"
    )
    assert repeat_seconds <= 5 * healthy_seconds + 0.5, (
        f"{state}: 第二次手改态 ingest {repeat_seconds:.3f} s，健康 ingest "
        f"{healthy_seconds:.3f} s——不在同一量级"
    )

    rebuilt = _cli(vault, store, "sessions", "rebuild")
    assert rebuilt.get("state") == "ok", f"{state}: rebuild 没有恢复: {rebuilt}"
    status_after = _status(vault, store)
    assert status_after.get("state") == "ok", f"{state}: rebuild 后 status 不是 ok: {status_after}"
    assert "repair" not in status_after, (
        f"{state}: ok 的状态不应再带 repair 字段: {status_after}"
    )
    assert _summary_turns(store, MARKER) == TURNS, (
        f"{state}: rebuild 之后坏行还在: {_summary_turns(store, MARKER)}"
    )
    assert _listed_turns(vault, store, MARKER) == TURNS, (
        f"{state}: rebuild 之后 list 仍不是真实 turn 数"
    )

    _, after_seconds = _ingest(store, source_root)
    measurements["after_rebuild_ingest_seconds"] = round(after_seconds, 3)
    _record(state, measurements)
    assert _status(vault, store).get("state") == "ok", (
        f"{state}: rebuild 之后的下一次 ingest 又把表弄成了 stale"
    )

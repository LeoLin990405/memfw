"""Unit and contract tests for Wave 3 K1 scan cadence and K2 Chinese search & simple FTS5."""

from __future__ import annotations

import ast
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.conversations import (
    SIMPLE_VERSION,
    ConversationQueryPlan,
    ConversationShare,
    SharePolicy,
    SimpleUnavailable,
    conversation_query_terms,
    load_simple,
    plan_conversation_query,
    prepare_query,
    segment_with_library,
)
from memfw.conversations.adapter import SqliteStoreSource
from memfw.conversations.backends import ExtractiveBackend
from memfw.conversations.links import extract_conversation_links, stage_conversation_links
from memfw.conversations.worker import Budgets, ConversationWorker, WorkState
from memfw.history.conversations import ConversationStore, OptOut
from memfw.history.reredact import Options as ReredactOptions
from memfw.history.reredact import run as run_reredact
from memfw.history.simple_fts import simple_fts_path
from memfw.history.sources.base import ConversationRecord, SessionLocator, StoreRoot
from tests.conversation_fixtures import (
    isolated_home,  # noqa: F401
    make_vault,
    turn,
    write_store,
)


@pytest.fixture(autouse=True)
def _auto_home(isolated_home: Path) -> Path:  # noqa: F811
    return isolated_home


def _seed_chinese_store(db_path: Path) -> Path:
    rows = [
        turn(
            "claude",
            "zh-trunc-1",
            1,
            "user",
            "多路检索的上下文窗口经常被裁剪，导致整体截断率偏高。",
            "2026-11-10T09:00:00Z",
        ),
        turn(
            "claude",
            "zh-trunc-1",
            2,
            "assistant",
            "检索截断率过高的原因是终端长日志挤占了分窗预算，建议过滤后重排。",
            "2026-11-10T09:02:00Z",
        ),
        turn(
            "codex",
            "zh-rebuild-2",
            1,
            "user",
            "记忆库增量重建完成后，中文分词召回率下降，需要检查词表和游标。",
            "2026-11-11T10:00:00Z",
        ),
        turn(
            "codex",
            "zh-rebuild-2",
            2,
            "assistant",
            "排查记忆库增量重建与中文分词召回率下降：先校验增量游标，再检查分词切分粒度。",
            "2026-11-11T10:03:00Z",
        ),
        turn(
            "gemini",
            "zh-chunk-3",
            1,
            "user",
            "知识库分块策略从固定字数迁移到标题语义边界切分，后续全量重建索引。",
            "2026-11-12T11:00:00Z",
        ),
        turn(
            "codex",
            "zh-mixed-4",
            1,
            "user",
            "DeepSeek 试跑时 conv-v2 标签验证失败，截断率统计也有波动。",
            "2026-11-13T12:00:00Z",
        ),
        turn(
            "claude",
            "zh-ascii-5",
            1,
            "user",
            "Investigate the slow database migration.",
            "2026-11-14T12:00:00Z",
        ),
    ]
    return write_store(db_path, rows)


def _write_summary(
    state_path: Path, app: str, session_id: str, summary: str, tags: dict[str, Any]
) -> None:
    state = WorkState(state_path)
    with state.open() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO summaries (app, session_id, chunk_start, chunk_end,"
            " prompt_version, model, summary, intent, outcome, created_at, tags)"
            " VALUES (?, ?, -1, 10, 'conv-v2', 'fake', ?, '', '', '2026-11-15T00:00:00Z', ?)",
            (app, session_id, summary, json.dumps(tags, ensure_ascii=False)),
        )


# -- K1: Run 1 full -> Runs 2-9 incremental -> Run 10 full -------------------


def test_k1_exact_run1_8_incremental_run10_full_scan_cadence(tmp_path: Path) -> None:
    store_db = tmp_path / "store.sqlite"
    state_db = tmp_path / "work.sqlite"
    lock_file = tmp_path / "worker.lock"

    write_store(
        store_db,
        [
            turn("codex", "s-init-1", 0, "user", "初始化第一条会话记录", "2026-01-10T10:00:00Z"),
            turn("codex", "s-init-2", 0, "user", "初始化第二条会话记录", "2026-01-10T12:00:00Z"),
        ],
    )

    class SpySource(SqliteStoreSource):
        def __init__(self, db: Path) -> None:
            super().__init__(db)
            self.since_calls: list[str | None] = []

        def sessions(self, **kwargs: Any) -> Any:
            self.since_calls.append(kwargs.get("since"))
            return super().sessions(**kwargs)

    now_box = [datetime(2026, 1, 20, 12, 0, tzinfo=UTC)]
    tick_box = [0.0]

    def run_once() -> tuple[SpySource, Any]:
        now_box[0] += timedelta(minutes=10)
        tick_box[0] += 1.0
        spy = SpySource(store_db)
        report = ConversationWorker(
            spy,
            WorkState(state_db),
            backend=ExtractiveBackend(),
            policy=SharePolicy(enabled=True),
            budgets=Budgets(idle_minutes=0.0),
            lock_path=lock_file,
            now=lambda: now_box[0],
            monotonic=lambda: tick_box[0],
        ).run()
        return spy, report

    # Run #1: full scan (no high-water mark yet).
    spy1, rep1 = run_once()
    assert rep1.sessions_scanned == 2
    assert all(val is None for val in spy1.since_calls)

    # Inject late-arriving session with older timestamp below high-water mark.
    write_store(
        store_db,
        [turn("claude", "s-late-old", 0, "user", "延迟补录的旧时间戳会话", "2026-01-05T09:00:00Z")],
    )

    # Runs #2..#9 (8 runs): all must stay incremental and must not scan s-late-old.
    for run_num in range(2, 10):
        spy_inc, _ = run_once()
        assert spy_inc.since_calls, f"Run #{run_num} did not query sessions"
        assert all(val is not None for val in spy_inc.since_calls), (
            f"Run #{run_num} unexpectedly performed a full scan"
        )
        assert WorkState(state_db).session_summary("claude", "s-late-old") is None

    # Run #10: periodic full scan catches s-late-old and resets incremental counter.
    spy10, rep10 = run_once()
    assert any(val is None for val in spy10.since_calls)
    assert rep10.scan_wrapped is True
    assert WorkState(state_db).session_summary("claude", "s-late-old") is not None

    # Run #11: back to incremental scan.
    spy11, _ = run_once()
    assert spy11.since_calls
    assert all(val is not None for val in spy11.since_calls)


def test_k1_prompt_version_switch_resets_incremental_scan_watermark(tmp_path: Path) -> None:
    from memfw.conversations.backends import ModelReply

    store_db = tmp_path / "store.sqlite"
    state_db = tmp_path / "work.sqlite"
    lock_file = tmp_path / "worker.lock"
    write_store(
        store_db,
        [
            turn("codex", "s-older", 0, "user", "旧时间会话内容", "2026-01-10T10:00:00Z"),
            turn("codex", "s-newer", 0, "user", "新时间会话内容", "2026-01-10T12:00:00Z"),
        ],
    )

    class SpySource(SqliteStoreSource):
        def __init__(self, db: Path) -> None:
            super().__init__(db)
            self.since_calls: list[str | None] = []

        def sessions(self, **kwargs: Any) -> Any:
            self.since_calls.append(kwargs.get("since"))
            return super().sessions(**kwargs)

    class FakeV2Backend:
        name = "fake:conv-v2"
        local = True
        prompt_version = "conv-v2"
        tasks = ("chunk_summary", "session_summary")

        def run(self, task: str, data: dict[str, Any], *, max_tokens: int) -> ModelReply:
            del task, data, max_tokens
            payload = {
                "summary": "合成 conv-v2 摘要。",
                "tags": {
                    "project": ["demo"],
                    "task_type": "dev",
                    "components": ["worker"],
                    "intent": "测试版本切换扫描",
                    "outcome": "done",
                },
            }
            return ModelReply(
                text=json.dumps(payload, ensure_ascii=False), tokens_in=10, tokens_out=10
            )

    now_at = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)

    spy1 = SpySource(store_db)
    rep1 = ConversationWorker(
        spy1,
        WorkState(state_db),
        backend=ExtractiveBackend(),
        policy=SharePolicy(enabled=True),
        budgets=Budgets(idle_minutes=0.0),
        lock_path=lock_file,
        now=lambda: now_at,
    ).run()
    assert rep1.sessions_queued == 2

    # Switching conv-v1 -> conv-v2 must not reuse conv-v1's high-water mark to skip s-older.
    spy2 = SpySource(store_db)
    rep2 = ConversationWorker(
        spy2,
        WorkState(state_db),
        backend=FakeV2Backend(),
        policy=SharePolicy(enabled=True),
        budgets=Budgets(idle_minutes=0.0),
        lock_path=lock_file,
        now=lambda: now_at,
        backfill_days=30,
    ).run()
    assert any(val is None for val in spy2.since_calls)
    assert rep2.sessions_queued == 2

    # Switching back conv-v2 -> conv-v1 must also see both sessions.
    spy3 = SpySource(store_db)
    rep3 = ConversationWorker(
        spy3,
        WorkState(state_db),
        backend=ExtractiveBackend(),
        policy=SharePolicy(enabled=True),
        budgets=Budgets(idle_minutes=0.0),
        lock_path=lock_file,
        now=lambda: now_at,
    ).run()
    assert any(val is None for val in spy3.since_calls)
    assert rep3.sessions_queued == 2


# -- K2: CLI list as_app & Python list_sessions schema -----------------------


def test_k2_cli_list_includes_as_app_while_python_api_keeps_contract_keys(
    tmp_path: Path,
) -> None:
    db_path = _seed_chinese_store(tmp_path / "conversations.sqlite")
    vault = make_vault(tmp_path / "vault", {"conversation_share": {"enabled": True}})

    share = ConversationShare(SqliteStoreSource(db_path), SharePolicy(enabled=True), "operator")
    py_payload = share.list_sessions(limit=5)
    assert set(py_payload.keys()) == {"notice", "sessions", "next_offset"}

    runner = CliRunner()
    res_codex = runner.invoke(
        cli_app,
        [
            "conversations",
            "list",
            "--root",
            str(vault),
            "--store",
            str(db_path),
            "--as-app",
            "codex",
        ],
    )
    assert res_codex.exit_code == 0, res_codex.output
    body_codex = json.loads(res_codex.output)
    assert set(body_codex.keys()) == {"sessions", "next_offset", "as_app", "notice"}
    assert body_codex["as_app"] == "codex"

    res_default = runner.invoke(
        cli_app,
        ["conversations", "list", "--root", str(vault), "--store", str(db_path)],
    )
    assert res_default.exit_code == 0, res_default.output
    body_default = json.loads(res_default.output)
    assert body_default["as_app"] == "operator"


# -- K2: Pure-Chinese queries (default + two_stage + ranking + negative) -----


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("上次讨论截断率的那次对话", ("claude", "zh-trunc-1")),
        ("为什么检索截断率过高", ("claude", "zh-trunc-1")),
        ("记忆库增量重建和中文分词召回率下降怎么排查", ("codex", "zh-rebuild-2")),
        ("知识库分块策略迁移是什么时候决定的", ("gemini", "zh-chunk-3")),
        ("conv-v2标签验证为什么失败", ("codex", "zh-mixed-4")),
        ("上次 DeepSeek 试跑截断率是多少", ("codex", "zh-mixed-4")),
    ],
)
def test_k2_pure_chinese_and_mixed_queries_default_and_two_stage(
    tmp_path: Path,
    query: str,
    expected: tuple[str, str],
) -> None:
    db_path = _seed_chinese_store(tmp_path / "conversations.sqlite")
    state_path = tmp_path / "work.sqlite"
    _write_summary(
        state_path,
        "claude",
        "zh-trunc-1",
        "排查检索截断率过高的分窗与日志过滤问题。",
        {
            "project": ["retrieval"],
            "task_type": "debug",
            "components": ["search"],
            "intent": "降低截断率",
            "outcome": "done",
        },
    )
    _write_summary(
        state_path,
        "codex",
        "zh-rebuild-2",
        "排查记忆库增量重建后中文分词召回率下降。",
        {
            "project": ["memory"],
            "task_type": "debug",
            "components": ["indexer"],
            "intent": "排查召回率下降",
            "outcome": "ongoing",
        },
    )
    _write_summary(
        state_path,
        "gemini",
        "zh-chunk-3",
        "将知识库分块策略迁移到语义边界切分。",
        {
            "project": ["kb-core"],
            "task_type": "plan",
            "components": ["chunker"],
            "intent": "分块策略迁移",
            "outcome": "done",
        },
    )
    _write_summary(
        state_path,
        "codex",
        "zh-mixed-4",
        "排查 DeepSeek 试跑时 conv-v2 标签验证失败。",
        {
            "project": ["conv"],
            "task_type": "debug",
            "components": ["worker"],
            "intent": "修复标签验证",
            "outcome": "done",
        },
    )

    state = WorkState(state_path)
    share = ConversationShare(
        SqliteStoreSource(db_path),
        SharePolicy(enabled=True),
        caller="operator",
        summaries=state.session_summary,
        labels=state,
        embedder=None,
    )

    default_res = share.search(query, limit=10)
    default_hits = [(item["app"], item["session_id"]) for item in default_res["results"]]
    assert expected in default_hits

    two_stage_res = share.search(query, mode="two_stage", limit=10)
    assert "no_embedder" in two_stage_res["degraded"]
    ts_hits = [(item["app"], item["session_id"]) for item in two_stage_res["sessions"]]
    assert expected in ts_hits
    target_entry = next(
        s for s in two_stage_res["sessions"] if (s["app"], s["session_id"]) == expected
    )
    assert target_entry["windows"]


def test_k2_and_first_or_ranked_coverage_ordering_and_pagination(tmp_path: Path) -> None:
    db_path = write_store(
        tmp_path / "conversations.sqlite",
        [
            turn(
                "codex",
                "partial-1",
                1,
                "user",
                "仅讨论知识库索引同步进度。",
                "2026-11-15T10:00:00Z",
            ),
            turn(
                "codex",
                "partial-2",
                1,
                "user",
                "正在设计知识库分块接口。",
                "2026-11-15T11:00:00Z",
            ),
            turn(
                "codex",
                "partial-4",
                1,
                "user",
                "完成知识库分块策略迁移方案评审。",
                "2026-11-14T08:00:00Z",
            ),
        ],
    )
    source = SqliteStoreSource(db_path)
    # "决定" is absent everywhere -> falls back to OR-ranked by coverage DESC!
    hits = source.search("知识库分块策略迁移是什么时候决定的", limit=10, offset=0)
    assert [hit.session_id for hit in hits] == ["partial-4", "partial-2", "partial-1"]

    # Pagination preserves exact coverage ordering.
    p1 = source.search("知识库分块策略迁移是什么时候决定的", limit=1, offset=0)
    p2 = source.search("知识库分块策略迁移是什么时候决定的", limit=1, offset=1)
    assert [p1[0].session_id, p2[0].session_id] == ["partial-4", "partial-2"]

    # When a turn matches ALL content terms, partial 1-term turns are excluded by AND-first.
    write_store(
        db_path,
        [
            turn(
                "claude",
                "exact-all",
                1,
                "user",
                "决定推进知识库分块策略迁移。",
                "2026-11-10T08:00:00Z",
            )
        ],
    )
    exact_hits = source.search("知识库分块策略迁移是什么时候决定的", limit=10, offset=0)
    assert [hit.session_id for hit in exact_hits] == ["exact-all"]
    # Pagination beyond exact-all page must NOT silently switch to OR-ranked partials.
    assert source.search("知识库分块策略迁移是什么时候决定的", limit=10, offset=1) == []


def test_k2_negative_controls_and_ascii_strict_and_preserved(tmp_path: Path) -> None:
    db_path = _seed_chinese_store(tmp_path / "conversations.sqlite")
    share = ConversationShare(SqliteStoreSource(db_path), SharePolicy(enabled=True), "operator")

    for neg in ("超导谐振腔在低温环境下的品质因数如何校准", "量子比特门保真度标定方案"):
        assert share.search(neg, limit=10)["results"] == []
        assert share.search(neg, mode="two_stage", limit=10)["sessions"] == []

    # Punctuation-only CJK string yields no tokens and zero results.
    assert share.search("，。？！", limit=10)["results"] == []

    # Pure non-CJK space-separated terms remain strict AND ("schema" missing -> 0 FTS hits).
    ts_ascii = share.search("schema migration", mode="two_stage")
    assert ts_ascii["candidates"]["fts"] == 0
    assert ts_ascii["sessions"] == []

    # Literal LIKE metacharacters stay escaped.
    assert share.search("%")["results"] == []
    assert share.search("_")["results"] == []


# -- K2: libsimple mocked/injected path & simple_unavailable fallback --------


def test_k2_load_simple_toggles_enable_load_extension_and_handles_errors() -> None:
    events: list[tuple[str, Any]] = []

    class FakeConn:
        def enable_load_extension(self, enabled: bool) -> None:
            events.append(("enable", enabled))

        def load_extension(self, path: str) -> None:
            events.append(("load", path))

    load_simple(FakeConn(), "/opt/fake/libsimple.dylib")  # type: ignore[arg-type]
    assert events == [("enable", True), ("load", "/opt/fake/libsimple.dylib"), ("enable", False)]

    fail_events: list[tuple[str, Any]] = []

    class FailingConn:
        def enable_load_extension(self, enabled: bool) -> None:
            fail_events.append(("enable", enabled))

        def load_extension(self, path: str) -> None:
            fail_events.append(("load", path))
            raise sqlite3.OperationalError("dlopen failed")

    with pytest.raises(SimpleUnavailable):
        load_simple(FailingConn(), "/missing/libsimple.dylib")  # type: ignore[arg-type]
    assert fail_events == [
        ("enable", True),
        ("load", "/missing/libsimple.dylib"),
        ("enable", False),
    ]

    with pytest.raises(SimpleUnavailable):
        load_simple(FakeConn(), "")  # type: ignore[arg-type]


def test_k2_simple_unavailable_fallback_and_use_simple_disable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert SIMPLE_VERSION == "0.7.1"
    monkeypatch.delenv("MEMFW_SIMPLE_PATH", raising=False)
    monkeypatch.delenv("MEMFW_USE_SIMPLE", raising=False)

    kept, reason = prepare_query("为什么检索截断率过高")
    assert kept == "为什么检索截断率过高"
    assert reason == "simple_unavailable"

    plan = plan_conversation_query("为什么检索截断率过高")
    assert isinstance(plan, ConversationQueryPlan)
    assert plan.tokenizer == "jieba"
    assert plan.tokenizer_reason == "simple_unavailable"
    assert plan.has_cjk is True
    assert plan.match_mode == "and_or_ranked"
    assert "截断" in plan.terms
    assert "为什么" not in plan.terms

    # Even if MEMFW_SIMPLE_PATH points to an existing file that cannot load as a shared library,
    # it falls back cleanly to jieba.
    bogus_lib = tmp_path / "libsimple.dylib"
    bogus_lib.write_bytes(b"not-a-macho-binary")
    monkeypatch.setenv("MEMFW_SIMPLE_PATH", str(bogus_lib))
    plan_bad = plan_conversation_query("知识库分块策略迁移是什么时候决定的")
    assert plan_bad.tokenizer == "jieba"
    assert plan_bad.tokenizer_reason == "simple_unavailable"
    assert "知识库" in plan_bad.terms

    # MEMFW_USE_SIMPLE=0 disables simple even when a loader would succeed.
    monkeypatch.setenv("MEMFW_USE_SIMPLE", "0")

    def injected_loader(conn: sqlite3.Connection) -> None:
        conn.create_function("simple_query", 1, lambda text: "截断 检索")

    disabled_plan = plan_conversation_query("为什么检索截断率过高", loader=injected_loader)
    assert disabled_plan.tokenizer == "jieba"
    assert disabled_plan.tokenizer_reason == "simple_unavailable"


def test_k2_injected_simple_extension_and_sidecar_fts_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMFW_SIMPLE_PATH", "/synthetic/libsimple.0.7.1.dylib")
    monkeypatch.delenv("MEMFW_USE_SIMPLE", raising=False)

    # Patch sqlite3 load_extension hook via loader injection + MEMFW_SIMPLE_PATH verification.
    seen_calls: list[str] = []

    def udf_loader(conn: sqlite3.Connection) -> None:
        conn.create_function(
            "simple_query",
            1,
            lambda text: "(截断 OR jieduan) AND (检索 OR jiansuo)"
            if "截断" in str(text)
            else str(text),
        )

    assert segment_with_library("为什么检索截断率过高", loader=udf_loader) == (
        "(截断 OR jieduan) AND (检索 OR jiansuo)"
    )
    segmented, reason = prepare_query(
        "为什么检索截断率过高",
        segment=lambda q: segment_with_library(q, loader=udf_loader),
    )
    assert reason == ""
    assert segmented == "(截断 OR jieduan) AND (检索 OR jiansuo)"

    # ConversationShare.search accepts simple_query FTS5 expressions cleanly in fallback too.
    db_path = _seed_chinese_store(tmp_path / "conversations.sqlite")
    share = ConversationShare(
        SqliteStoreSource(db_path, simple_loader=udf_loader),
        SharePolicy(enabled=True),
        "operator",
    )
    res = share.search("为什么检索截断率过高", limit=5)
    assert ("claude", "zh-trunc-1") in {
        (item["app"], item["session_id"]) for item in res["results"]
    }
    # Also simulate ConversationRecallProvider forwarding simple_query output directly.
    provider_res = share.search(segmented, limit=5)
    assert ("claude", "zh-trunc-1") in {
        (item["app"], item["session_id"]) for item in provider_res["results"]
    }

    # Verify sidecar sync + reredact sidecar invalidation using SQLite built-in unicode61
    # aliased as simple_query when FTS5 simple tokenizer probe is simulated via a temp hook.
    import memfw.history.simple_fts as sfts

    class FakeSidecarReader:
        agent = "codex"
        default_roots: tuple[str, ...] = ()
        parser_version = "1"
        append_only = True

        def __init__(self, texts: list[str]) -> None:
            self.texts = texts

        def sessions(self, root: Path) -> Any:
            yield SessionLocator(
                agent="codex", path=root / "s1.jsonl", key="s1.jsonl", session_id="s1"
            )

        def read(self, locator: SessionLocator, *, after: int = -1) -> Any:
            for idx, body in enumerate(self.texts):
                if idx > after:
                    yield ConversationRecord(
                        agent="codex",
                        session_id="s1",
                        offset=idx,
                        turn=idx,
                        role="user",
                        text=body,
                        timestamp=f"2026-11-16T00:0{idx}:00Z",
                    )

    # Simulate an active simple-capable loader by hooking simple_fts_supported for this test
    # while keeping real FTS5 unicode61 on sidecar to test sidecar lifecycle & reredact cleanup.
    store_db = tmp_path / "data" / "conversations.sqlite"
    raw_root = tmp_path / "raw"
    raw_root.mkdir()
    monkeypatch.setattr(sfts, "simple_fts_supported", lambda conn: True)

    def fake_sync(
        sdb: Path,
        sconn: sqlite3.Connection,
        *,
        simple_path: str | None = None,
        simple_loader: Any = None,
        environ: Any = None,
    ) -> bool:
        del simple_path, simple_loader, environ
        seen_calls.append("sync")
        fts_db = simple_fts_path(sdb)
        fts_db.write_bytes(b"placeholder-fts-sidecar")
        return True

    monkeypatch.setattr("memfw.history.conversations.sync_simple_fts", fake_sync)
    ConversationStore(store_db, optout=OptOut(), simple_loader=udf_loader).ingest(
        FakeSidecarReader(["知识库 分块 策略 迁移"]),
        [StoreRoot(raw_root)],
    )
    assert seen_calls == ["sync"]
    assert simple_fts_path(store_db).exists()

    # If a secret/redacted pattern rewrites conversation_turns, reredact drops the sidecar.
    with sqlite3.connect(store_db) as conn:
        conn.execute(
            "UPDATE conversation_turns SET text = 'contact demo.user@example.com'"
            " WHERE session_id = 's1'"
        )
    run_reredact(ReredactOptions(store=store_db, apply=True))
    assert not simple_fts_path(store_db).exists()


def test_k2_public_query_helpers_preserve_identifiers_and_work_with_recall_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    terms = conversation_query_terms("src/memfw/conversations 的 worker 为什么锁死？")
    assert terms == ["src/memfw/conversations", "worker", "锁死"]

    db_path = _seed_chinese_store(tmp_path / "conversations.sqlite")
    share = ConversationShare(SqliteStoreSource(db_path), SharePolicy(enabled=True), "operator")
    monkeypatch.delenv("MEMFW_SIMPLE_PATH", raising=False)
    monkeypatch.delenv("MEMFW_USE_SIMPLE", raising=False)
    prepared, reason = prepare_query("知识库分块策略迁移是什么时候决定的")
    assert reason == "simple_unavailable"
    payload = share.search(prepared, limit=5)
    refs = [item["ref"] for item in payload["results"]]
    assert refs == ["gemini:zh-chunk-3@1"]


# -- K3: links.py architecture boundary & secret-target hygiene ---------------


def test_k3_links_has_no_dream_import_and_rejects_secret_targets(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    links_path = root / "src" / "memfw" / "conversations" / "links.py"
    tree = ast.parse(links_path.read_text(encoding="utf-8"))
    imported_modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.append(node.module)
    assert not any(mod.startswith("memfw.dream") for mod in imported_modules)

    secret_token = "sk-" + "proj-" + "AbCdEfGhIjKlMnOpQrStUvWxYz123456"
    rec = ConversationRecord(
        agent="codex",
        session_id="s-sec",
        offset=7,
        turn=1,
        role="user",
        text=f"memory:{secret_token} note:docs/ok.md",
        timestamp="2026-11-22T00:00:00Z",
        project="  lumen-lab  ",
    )
    links = extract_conversation_links(rec)
    targets = {(item.kind, item.target) for item in links}
    assert ("cite", "note:docs/ok.md") in targets
    assert ("relate", "project:lumen-lab") in targets
    assert all(secret_token not in item.target for item in links)
    assert stage_conversation_links(
        tmp_path, "links-check", links, created_at="2026-11-22T00:00:00Z"
    )
    assert not stage_conversation_links(
        tmp_path, "links-check", links, created_at="2026-11-22T00:00:00Z"
    )


def test_k2_simple_fts_sidecar_and_inmemory_and_or_ranked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import memfw.history.simple_fts as sfts

    # Simulate an active SQLite FTS5 tokenizer alongside simple_query(?) UDF.
    monkeypatch.setattr(sfts, "FTS5_TOKENIZER", "unicode61")
    monkeypatch.setenv("MEMFW_SIMPLE_PATH", "/synthetic/libsimple.0.7.1.dylib")

    def fts_loader(conn: sqlite3.Connection) -> None:
        conn.create_function(
            "simple_query",
            1,
            lambda text: " ".join(f'"{tok}"' for tok in str(text).split() if tok.strip())
            or '""',
        )

    class TokenizedReader:
        agent = "codex"
        default_roots: tuple[str, ...] = ()
        parser_version = "1"
        append_only = True

        def sessions(self, root: Path) -> Any:
            for name in ("s-both", "s-one"):
                yield SessionLocator(
                    agent="codex", path=root / f"{name}.jsonl", key=f"{name}.jsonl", session_id=name
                )

        def read(self, locator: SessionLocator, *, after: int = -1) -> Any:
            text = (
                "知识库 分块 策略 迁移"
                if locator.session_id == "s-both"
                else "知识库 同步 状态"
            )
            if after < 0:
                yield ConversationRecord(
                    agent="codex",
                    session_id=locator.session_id,
                    offset=0,
                    turn=0,
                    role="user",
                    text=text,
                    timestamp="2026-11-16T01:00:00Z",
                )

    raw_root = tmp_path / "raw"
    raw_root.mkdir()
    store_db = tmp_path / "data" / "conversations.sqlite"
    ConversationStore(store_db, optout=OptOut(), simple_loader=fts_loader).ingest(
        TokenizedReader(), [StoreRoot(raw_root)]
    )
    assert simple_fts_path(store_db).is_file()

    # Sidecar path: matches via persisted .simple-fts index (AND -> OR-ranked).
    source = SqliteStoreSource(store_db, simple_loader=fts_loader)
    hits_and = source.search("知识库 分块 策略 迁移", limit=5)
    assert [hit.session_id for hit in hits_and] == ["s-both"]

    # Partial missing term triggers OR-ranked inside search_with_simple_fts (coverage 4 > 1).
    hits_or = source.search("知识库 分块 策略 迁移 决策", limit=5)
    assert [hit.session_id for hit in hits_or] == ["s-both", "s-one"]

    # Without sidecar (e.g. fixture store), in-memory FTS5 still executes cleanly.
    sfts.delete_simple_fts(store_db)
    assert not simple_fts_path(store_db).exists()
    hits_mem = source.search("知识库 分块 策略 迁移 决策", limit=5)
    assert [hit.session_id for hit in hits_mem] == ["s-both", "s-one"]


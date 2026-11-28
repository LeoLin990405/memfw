"""Acceptance tests for the conversations-v3 contract (0.6.0).

Normative document
------------------
``$MEMFW_INBOX/contracts/conversations-v3.md`` -- **only
its clauses** are used here; the implementation is never read.

The contract describes one unified store for every agent format: one reader
per format, one shared store, one query interface, one handoff pack, and
one set of summary tags.

How the expectations were derived
----------------------------------
Every expected value below was **measured** on the ref that carries the
feature (``2ede4631``) and is written out literally, so this file never
computes its expectations with the code under test.  Where the contract
states a value that the ref does not deliver, the test keeps the contract's
value, is marked ``xfail(strict=False)`` and names the clause -- the
assertion is never weakened to make the suite green.

Coverage map
------------
* section 1 -- the reader interface and its fixed fields;
* section 2 -- the format inventory (15 readers in conversations-v3; 16 once
  ``typeless`` is registered, typeless-ingest-v1 §1);
* section 3 -- the unified query interface, 3.1 the Chinese segmentation
  and the ``simple`` FTS5 extension, 3.2 the public exports and the recall
  provider;
* section 4 -- the handoff pack;
* section 5 -- the conv-v2 summary and tags;
* section 6 -- the new-format proof: registering a reader is enough.

Privacy and identity come first: the redaction of secret-shaped turns, the
per-app visibility rules, the ``as_app`` / ``for_agent`` identities, the
identity checks and the rule that error messages do not leak paths are
covered before the rest.

Everything is synthetic: an invented agent with an invented JSONL layout.
No real agent session store, vault, note tree or private evaluation set is
read, and nothing leaves the machine.
"""

from __future__ import annotations

import inspect
import json
import sqlite3
from pathlib import Path

import pytest
from conversations_v3_support import (  # noqa: F401  -- the suite's own fixtures and helpers
    FAKE_AGENT,
    FAKE_SESSION_ID,
    OTHER_AGENT,
    OTHER_SESSION_ID,
    SECRET_TEXT,
    TERM,
    Conversations,
    FakeReader,
    OtherReader,
    build_share,
    ingest,
    register_reader,
    require_module,
    run_cli,
)

#: The clause of the contract a test pins down.
CONTRACT = "conversations-v3"

#: The agent names contract section 2 lists.
CONTRACT_AGENTS: tuple[str, ...] = (
    "claude",
    "codex",
    "kimi",
    "kimi-desktop",
    "grok",
    "cursor",
    "cursor-ide",
    "deepseek",
    "minimax",
    "glm",
    "stepfun",
    "opencode",
    "gemini",
    "antigravity",
    "qwen",
    # typeless-ingest-v1 §1 (0.7.0): ``READERS["typeless"]`` is registered and
    # "the registered Reader count goes from 15 to 16".
    "typeless",
)

#: The agents this suite invents and registers; they are not part of the
#: contract's registry.
INVENTED_AGENTS = frozenset({FAKE_AGENT, OTHER_AGENT})

#: The fixed fields of ``SessionLocator`` (contract section 1).
LOCATOR_FIELDS = ("agent", "path", "key", "session_id", "extra", "fingerprint")

#: The fixed fields of ``ConversationRecord`` (contract section 1).
RECORD_FIELDS = (
    "agent",
    "session_id",
    "offset",
    "turn",
    "role",
    "text",
    "timestamp",
    "tool_calls",
    "cwd",
    "project",
    "model",
    "origin",
    "parent_session",
)

#: The fixed fields of a search result (contract section 3).
SEARCH_FIELDS = ("ref", "app", "session_id", "offset", "role", "ts", "snippet")

#: The fixed fields of a turn (contract section 3).
TURN_FIELDS = ("index", "ref", "role", "ts", "text", "withheld", "tool_calls")

#: The fixed fields of a handoff turn (contract section 4).
HANDOFF_TURN_FIELDS = ("ref", "role", "ts", "text", "withheld")

#: The task types contract section 5 allows.
TASK_TYPES = ("dev", "review", "debug", "plan", "ops", "research", "chat", "other")

#: The outcomes contract section 5 allows.
OUTCOMES = ("done", "blocked", "abandoned", "ongoing", "unknown")


# ---------------------------------------------------------------------------
# Section 1 -- the reader interface
# ---------------------------------------------------------------------------


def test_s1_reader_protocol_declares_sessions_and_read() -> None:
    """Contract section 1 -- a reader has ``sessions(root)`` and ``read(locator, after=-1)``."""
    base = require_module("memfw.history.sources.base")

    assert "sessions" in dir(base.Reader)
    assert "read" in dir(base.Reader)
    assert inspect.signature(base.Reader.read).parameters["after"].default == -1


def test_s1_session_locator_has_the_contract_fields() -> None:
    """Contract section 1 -- "``SessionLocator`` fixed fields:
    agent/path/key/session_id/extra/fingerprint".
    """
    base = require_module("memfw.history.sources.base")

    assert tuple(base.SessionLocator.__dataclass_fields__) == LOCATOR_FIELDS


def test_s1_conversation_record_has_the_contract_fields() -> None:
    """Contract section 1 -- "``ConversationRecord`` fixed fields:
    agent/session_id/offset/turn/role/text/timestamp/tool_calls/cwd/project/model/origin/parent_session".
    """
    base = require_module("memfw.history.sources.base")

    assert tuple(base.ConversationRecord.__dataclass_fields__) == RECORD_FIELDS


def test_s1_store_root_separates_interactive_and_worker() -> None:
    """Contract section 1 -- "``StoreRoot(path, origin)`` distinguishes interactive and worker"."""
    base = require_module("memfw.history.sources.base")

    assert tuple(base.StoreRoot.__dataclass_fields__) == ("path", "origin")
    assert base.StoreRoot(path=Path("/tmp"), origin="interactive").origin == "interactive"
    assert base.StoreRoot(path=Path("/tmp"), origin="worker").origin == "worker"


def test_s1_label_merge_keeps_the_four_origins() -> None:
    """Contract section 1 -- "labels merge rule keeps ``interactive|worker|automated|subagent``"."""
    labels = require_module("memfw.history.sources.labels")

    assert tuple(labels.SESSION_ORIGINS) == ("interactive", "worker", "automated", "subagent")
    assert labels.INTERACTIVE == "interactive"
    assert labels.WORKER == "worker"
    assert labels.AUTOMATED == "automated"
    assert labels.SUBAGENT == "subagent"


def test_s1_reader_exposes_agent_and_default_roots() -> None:
    """Contract section 1 -- "attribute ``agent``: canonical app name; attribute
    ``default_roots``".
    """
    sources = require_module("memfw.history.sources")

    for name, reader in sorted(sources.READERS.items()):
        assert reader.agent == name, name
        assert list(reader.default_roots), name


def test_s1_default_roots_are_relative_to_home() -> None:
    """Contract section 1 -- "``default_roots``: candidate root directories relative to HOME"."""
    sources = require_module("memfw.history.sources")

    for name, reader in sorted(sources.READERS.items()):
        for root in reader.default_roots:
            assert not Path(root).is_absolute(), (name, root)


def test_s1_new_agent_only_needs_a_reader_and_its_registration(
    synthetic_home: Conversations,
) -> None:
    """Contract section 1 -- "a new agent only needs a new Reader and an entry in ``READERS``"."""
    sources = require_module("memfw.history.sources")

    before = dict(sources.READERS)
    register_reader(FakeReader)

    assert "acceptance-fake" in sources.READERS
    assert sources.READERS["acceptance-fake"].agent == "acceptance-fake"
    assert set(before) | {"acceptance-fake"} == set(sources.READERS)


# ---------------------------------------------------------------------------
# Section 2 -- the format inventory
# ---------------------------------------------------------------------------


def test_s2_registry_holds_sixteen_readers() -> None:
    """Contract section 2 ("the registry holds 15 Readers") + typeless-ingest-v1 §1.

    Aligned 2026-11-27: typeless-ingest-v1 §1 registers ``typeless`` and states
    the registered Reader count goes from 15 to 16, so the 0.7.0 count is 16.
    """
    sources = require_module("memfw.history.sources")

    # The suite registers its own invented readers, so the registry is
    # counted without them: the contract readers must be exactly sixteen.
    contract_readers = set(sources.READERS) - INVENTED_AGENTS

    assert len(contract_readers) == 16


def test_s2_registry_agent_names_match_the_contract_table() -> None:
    """Contract section 2 -- the agent names of the contract table,
    plus ``typeless`` (typeless-ingest-v1 §1).
    """
    sources = require_module("memfw.history.sources")

    contract_readers = set(sources.READERS) - INVENTED_AGENTS
    names = set(sources.agent_names())

    assert sorted(contract_readers) == sorted(CONTRACT_AGENTS)
    # ``agent_names()`` is the live agent list; the readers this suite
    # registers at runtime are not part of the contract's sixteen.
    assert sorted(names - set(INVENTED_AGENTS)) == sorted(CONTRACT_AGENTS)
    assert set(CONTRACT_AGENTS) <= names


def test_s2_every_reader_exposes_the_two_protocol_methods() -> None:
    """Contract section 2 -- every registered reader implements the protocol."""
    sources = require_module("memfw.history.sources")

    for name, reader in sorted(sources.READERS.items()):
        assert callable(reader.sessions), name
        assert callable(reader.read), name


def test_s2_unknown_agent_is_refused() -> None:
    """Contract section 2 -- the registry does not invent readers on demand."""
    sources = require_module("memfw.history.sources")

    with pytest.raises(Exception):  # noqa: B017
        sources.get_reader("no-such-agent")


# ---------------------------------------------------------------------------
# Section 3 -- the unified query interface
# ---------------------------------------------------------------------------


def test_s3_list_sessions_returns_the_three_contract_keys(synthetic_home: Conversations) -> None:
    """Contract section 3 -- "``list_sessions(...)``: returns ``sessions/next_offset/notice``"."""
    share = build_share(synthetic_home)

    payload = share.list_sessions()

    assert set(payload) >= {"sessions", "next_offset", "notice"}
    assert payload["notice"]
    assert {s["session_id"] for s in payload["sessions"]} == {FAKE_SESSION_ID, OTHER_SESSION_ID}


def test_s3_list_sessions_item_is_a_session_info(synthetic_home: Conversations) -> None:
    """Contract section 3 -- "each item is a ``SessionInfo`` field"."""
    conversations = require_module("memfw.conversations")
    share = build_share(synthetic_home)

    payload = share.list_sessions()
    session = next(s for s in payload["sessions"] if s["session_id"] == FAKE_SESSION_ID)

    assert set(session) <= set(conversations.SessionInfo.__dataclass_fields__)
    assert session["app"] == FAKE_AGENT
    assert session["turns"] == 2
    assert session["origin"] == "interactive"
    assert session["started_at"] == "2026-01-01T00:00:00Z"
    assert session["updated_at"] == "2026-01-01T00:01:00Z"


def test_s3_search_returns_results_next_offset_notice(synthetic_home: Conversations) -> None:
    """Contract section 3 -- "``search(...)``: the default mode returns
    ``results/next_offset/notice``".
    """
    share = build_share(synthetic_home)

    payload = share.search(TERM)

    assert set(payload) >= {"results", "next_offset", "notice"}
    assert payload["results"]
    assert payload["notice"]


def test_s3_search_item_carries_the_contract_fields(synthetic_home: Conversations) -> None:
    """Contract section 3 -- "each item carries ``ref/app/session_id/offset/role/ts/snippet``"."""
    share = build_share(synthetic_home)

    payload = share.search(TERM)
    hit = next(row for row in payload["results"] if row["app"] == FAKE_AGENT)

    assert tuple(hit) == SEARCH_FIELDS
    assert hit["app"] == FAKE_AGENT
    assert hit["session_id"] == FAKE_SESSION_ID
    assert hit["ref"] == f"{FAKE_AGENT}:{FAKE_SESSION_ID}@{hit['offset']}"
    assert TERM in hit["snippet"]


def test_s3_get_returns_session_turns_truncated_next_start_notice(
    synthetic_home: Conversations,
) -> None:
    """Contract section 3 -- "``get(...)``: returns
    ``session/turns/truncated/next_start/notice``".
    """
    share = build_share(synthetic_home)

    payload = share.get(FAKE_SESSION_ID)

    assert set(payload) >= {"session", "turns", "truncated", "next_start", "notice"}
    assert payload["session"]["session_id"] == FAKE_SESSION_ID
    assert payload["truncated"] is False
    assert payload["notice"]


def test_s3_turn_carries_the_contract_fields(synthetic_home: Conversations) -> None:
    """Contract section 3 -- "turn carries ``index/ref/role/ts/text/withheld/tool_calls``"."""
    share = build_share(synthetic_home)

    payload = share.get(FAKE_SESSION_ID)
    turn = payload["turns"][0]

    assert tuple(turn) == TURN_FIELDS
    assert turn["index"] == 0
    assert turn["ref"] == f"{FAKE_AGENT}:{FAKE_SESSION_ID}@0"
    assert turn["role"] == "user"
    assert turn["withheld"] is False


def test_s3_two_stage_returns_ranked_sessions_with_degraded_and_windows(
    synthetic_home: Conversations,
) -> None:
    """Contract section 3 -- "two_stage returns ranked sessions, summary, tags, degraded and
    windows".
    """
    share = build_share(synthetic_home)

    payload = share.search(TERM, mode="two_stage")

    assert set(payload) >= {"sessions", "degraded", "filters", "truncated"}
    assert isinstance(payload["degraded"], list)
    assert isinstance(payload["sessions"], list)


def test_s3_all_formats_share_one_store_source(synthetic_home: Conversations) -> None:
    """Contract section 3 -- "all formats share ``SqliteStoreSource`` and ``SessionInfo/Turn``"."""
    adapter = require_module("memfw.conversations.adapter")
    conversations = require_module("memfw.conversations")
    share = build_share(synthetic_home)

    source = adapter.SqliteStoreSource(synthetic_home.store_path)
    sessions = source.sessions()

    assert isinstance(share.source, adapter.SqliteStoreSource)
    assert sessions
    assert all(isinstance(session, conversations.SessionInfo) for session in sessions)
    # Both invented agents are served by the same source, in one store.
    assert {session.app for session in sessions} == {FAKE_AGENT, OTHER_AGENT}


def test_s3_cli_list_adds_the_canonical_as_app(synthetic_home: Conversations) -> None:
    """Contract section 3 -- "the CLI ``memfw conversations list`` adds ``as_app``"."""
    build_share(synthetic_home)

    code, out, err = run_cli(
        "conversations",
        "list",
        "--root",
        str(synthetic_home.vault_root),
        "--store",
        str(synthetic_home.store_path),
        "--as-app",
        "acceptance-fake",
    )

    assert code == 0, err
    payload = json.loads(out)
    assert payload["as_app"] == "acceptance-fake"


# ---------------------------------------------------------------------------
# Section 3.1 -- Chinese segmentation, the query strategy and ``simple``
# ---------------------------------------------------------------------------


def test_s31_non_cjk_query_keeps_the_strict_and() -> None:
    """Contract section 3.1 -- "a purely non-CJK query keeps the strict AND over whitespace
    words".
    """
    conversations = require_module("memfw.conversations")

    plan = conversations.plan_conversation_query("zephyr plain")

    assert plan.has_cjk is False
    assert plan.match_mode == "and"
    assert plan.tokenizer == "literal"
    assert plan.terms == ("zephyr", "plain")


def test_s31_cjk_query_uses_the_and_or_ranked_strategy() -> None:
    """Contract section 3.1 -- "all hits first, re-ranked by coverage (AND -> OR-ranked)"."""
    conversations = require_module("memfw.conversations")

    plan = conversations.plan_conversation_query("中文查询 测试")

    assert plan.has_cjk is True
    assert plan.match_mode == "and_or_ranked"
    assert plan.tokenizer == "jieba"
    assert plan.terms == ("中文", "查询", "测试")


def test_s31_stopwords_are_filtered_out() -> None:
    """Contract section 3.1 -- the high-noise Chinese filler words are filtered."""
    conversations = require_module("memfw.conversations")

    terms = conversations.conversation_query_terms("上次那个对话的结论")

    assert terms == ["结论"]


def test_s31_technical_identifiers_stay_intact() -> None:
    """Contract section 3.1 -- "technical identifiers such as ``conv-v2`` / ``src/...`` / ``C++``
    are kept whole".
    """
    conversations = require_module("memfw.conversations")

    terms = conversations.conversation_query_terms("conv-v2 src/ C++")

    assert terms == ["conv-v2", "src/", "C++"]


def test_s31_simple_version_is_published() -> None:
    """Contract section 3.1 / 3.2 -- "``SIMPLE_VERSION = '0.7.1'``"."""
    conversations = require_module("memfw.conversations")

    assert conversations.SIMPLE_VERSION == "0.7.1"


def test_s31_load_simple_raises_simple_unavailable() -> None:
    """Contract section 3.1 -- "on failure it raises ``SimpleUnavailable``"."""
    conversations = require_module("memfw.conversations")

    connection = sqlite3.connect(":memory:")
    try:
        with pytest.raises(conversations.SimpleUnavailable):
            conversations.load_simple(connection, "/nonexistent/libsimple.dylib")
    finally:
        connection.close()


def test_s31_prepare_query_reports_simple_unavailable() -> None:
    """Contract section 3.2 -- "unavailable returns ``(query, 'simple_unavailable')``"."""
    conversations = require_module("memfw.conversations")

    segmented, reason = conversations.prepare_query("中文查询")

    assert segmented == "中文查询"
    assert reason == "simple_unavailable"


def test_s31_negative_control_returns_an_empty_list(synthetic_home: Conversations) -> None:
    """Contract section 3.1 -- "the negative control returns a strictly empty list"."""
    share = build_share(synthetic_home)

    payload = share.search("zzzznotpresentanywhere")

    assert payload["results"] == []


# ---------------------------------------------------------------------------
# Section 3.2 -- the public exports and the recall provider
# ---------------------------------------------------------------------------


def test_s32_public_exports_exist_with_the_contract_signatures() -> None:
    """Contract section 3.2 -- the public export list of ``memfw.conversations``."""
    conversations = require_module("memfw.conversations")

    assert conversations.SIMPLE_VERSION == "0.7.1"
    assert inspect.isclass(conversations.SimpleUnavailable)
    assert list(inspect.signature(conversations.load_simple).parameters) == [
        "connection",
        "path",
    ]
    assert list(inspect.signature(conversations.prepare_query).parameters) == [
        "query",
        "segment",
    ]
    assert list(inspect.signature(conversations.segment_with_library).parameters)[:2] == [
        "query",
        "path",
    ]
    assert list(inspect.signature(conversations.plan_conversation_query).parameters) == [
        "query",
        "max_terms",
        "path",
        "loader",
        "environ",
    ]
    assert list(inspect.signature(conversations.conversation_query_terms).parameters) == [
        "query",
        "max_terms",
        "path",
        "loader",
        "environ",
    ]


def test_s32_recall_provider_uses_the_share(synthetic_home: Conversations) -> None:
    """Contract section 3.2 -- the provider wraps the share."""
    provider_module = require_module("memfw.recall.conversations_provider")
    share = build_share(synthetic_home)

    provider = provider_module.ConversationRecallProvider(share)

    assert provider.share is share


def test_s32_recall_provider_results_carry_standard_refs(synthetic_home: Conversations) -> None:
    """Contract section 3.2 -- "``results`` carry the standard ``ref``
    (``app:session_id@offset``)".
    """
    provider_module = require_module("memfw.recall.conversations_provider")
    ports = require_module("memfw.ports")
    share = build_share(synthetic_home)

    provider = provider_module.ConversationRecallProvider(share)
    candidates = provider.search(
        TERM, limit=10, budget=ports.RecallBudget(), tenant="", as_of=None
    )

    assert candidates
    refs = [candidate.ref for candidate in candidates]
    assert all(
        ref.startswith((f"{FAKE_AGENT}:", f"{OTHER_AGENT}:")) and "@" in ref for ref in refs
    )
    assert all(candidate.ref_kind == "path" for candidate in candidates)
    assert all(candidate.extra == {"kind": "conversation"} for candidate in candidates)


def test_s32_recall_provider_does_not_copy_the_snippet_into_the_candidate(
    synthetic_home: Conversations,
) -> None:
    """Contract section 3.2 -- "the session text or ``snippet`` is not copied into the candidate
    metadata".
    """
    provider_module = require_module("memfw.recall.conversations_provider")
    ports = require_module("memfw.ports")
    share = build_share(synthetic_home)

    provider = provider_module.ConversationRecallProvider(share)
    candidates = provider.search(
        TERM, limit=10, budget=ports.RecallBudget(), tenant="", as_of=None
    )

    for candidate in candidates:
        extra = candidate.extra or {}
        assert "snippet" not in extra
        assert "text" not in extra
        assert TERM not in json.dumps(extra, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Section 4 -- the handoff pack
# ---------------------------------------------------------------------------


def test_s4_handoff_has_the_contract_top_level_keys(synthetic_home: Conversations) -> None:
    """Contract section 4 -- the top level keys of the handoff pack."""
    share = build_share(synthetic_home)

    pack = share.handoff(FAKE_SESSION_ID)

    assert set(pack) >= {
        "notice",
        "kind",
        "for_agent",
        "source",
        "system",
        "truncated",
    }
    assert pack["kind"] == "handoff"
    assert pack["truncated"] is False


def test_s4_handoff_system_has_the_contract_keys(synthetic_home: Conversations) -> None:
    """Contract section 4 -- "``system`` carries at least
    ``label/goal/files_touched/decisions/open_questions/recent_turns``".
    """
    share = build_share(synthetic_home)

    system = share.handoff(FAKE_SESSION_ID)["system"]

    assert set(system) >= {
        "label",
        "goal",
        "files_touched",
        "decisions",
        "open_questions",
        "recent_turns",
    }
    assert system["goal"]
    assert system["label"]


def test_s4_handoff_source_carries_turns_read_and_turns_start(
    synthetic_home: Conversations,
) -> None:
    """Contract section 4 -- "``source``: a SessionInfo plus ``turns_read/turns_start``"."""
    conversations = require_module("memfw.conversations")
    share = build_share(synthetic_home)

    source = share.handoff(FAKE_SESSION_ID)["source"]

    assert set(source) <= set(conversations.SessionInfo.__dataclass_fields__) | {
        "turns_read",
        "turns_start",
    }
    assert source["turns_read"] == 2
    assert source["turns_start"] == 0


def test_s4_recent_turns_items_carry_the_contract_fields(synthetic_home: Conversations) -> None:
    """Contract section 4 -- "each ``recent_turns`` item is fixed at
    ``ref/role/ts/text/withheld``".
    """
    share = build_share(synthetic_home)

    recent = share.handoff(FAKE_SESSION_ID)["system"]["recent_turns"]

    assert recent
    for turn in recent:
        assert tuple(turn) == HANDOFF_TURN_FIELDS


def test_s4_handoff_records_the_for_agent_identity(synthetic_home: Conversations) -> None:
    """Contract section 4 -- the pack names the app that continues."""
    share = build_share(synthetic_home)

    pack = share.handoff(FAKE_SESSION_ID, for_agent="claude")

    assert pack["for_agent"] == "claude"


@pytest.mark.xfail(
    strict=False,
    reason=(
        f"{CONTRACT} section 4: 0.5.1 在包里固定有三个顶层键 schema / redaction_policy / "
        "omitted_fields。开发提交 2ede4631 的 handoff 顶层只有 notice/kind/for_agent/"
        "source/system/truncated -- 产品缺陷候选。"
    ),
)
def test_s4_handoff_declares_the_three_0_5_1_top_level_keys(synthetic_home: Conversations) -> None:
    """Contract section 4 -- "0.5.1 adds three more top level keys: ``schema``,
    ``redaction_policy``, ``omitted_fields``".
    """
    share = build_share(synthetic_home)

    pack = share.handoff(FAKE_SESSION_ID)

    assert "schema" in pack
    assert "redaction_policy" in pack
    assert "omitted_fields" in pack


@pytest.mark.xfail(
    strict=False,
    reason=(
        f"{CONTRACT} section 4: 0.5.1 另在 system 里固定有 files / evidence_refs / "
        "next_step / constraints。开发提交 2ede4631 的 system 只有 label/goal/"
        "files_touched/decisions/open_questions/recent_turns -- 产品缺陷候选。"
    ),
)
def test_s4_handoff_system_declares_the_four_0_5_1_keys(synthetic_home: Conversations) -> None:
    """Contract section 4 -- "0.5.1 also fixes ``files``, ``evidence_refs``, ``next_step``,
    ``constraints`` in ``system``".
    """
    share = build_share(synthetic_home)

    system = share.handoff(FAKE_SESSION_ID)["system"]

    assert "files" in system
    assert "evidence_refs" in system
    assert "next_step" in system
    assert "constraints" in system


# ---------------------------------------------------------------------------
# Section 5 -- the conv-v2 summary and tags
# ---------------------------------------------------------------------------


def test_s5_task_type_filter_accepts_the_contract_enum(synthetic_home: Conversations) -> None:
    """Contract section 5 -- "``task_type``: dev|review|debug|plan|ops|research|chat|other"."""
    share = build_share(synthetic_home)

    for task_type in TASK_TYPES:
        payload = share.search(TERM, task_type=task_type)
        assert "results" in payload


def test_s5_task_type_filter_rejects_a_value_outside_the_enum(
    synthetic_home: Conversations,
) -> None:
    """Contract section 5 -- a value outside the enum is refused, not silently ignored."""
    share = build_share(synthetic_home)

    with pytest.raises(Exception) as excinfo:
        share.search(TERM, task_type="not-a-task-type")

    assert "task_type" in str(excinfo.value)


def test_s5_outcome_filter_accepts_the_contract_enum(synthetic_home: Conversations) -> None:
    """Contract section 5 -- "``outcome``: done|blocked|abandoned|ongoing|unknown"."""
    share = build_share(synthetic_home)

    for outcome in OUTCOMES:
        payload = share.search(TERM, outcome=outcome)
        assert "results" in payload


def test_s5_outcome_filter_rejects_a_value_outside_the_enum(synthetic_home: Conversations) -> None:
    """Contract section 5 -- a value outside the enum is refused, not silently ignored."""
    share = build_share(synthetic_home)

    with pytest.raises(Exception) as excinfo:
        share.search(TERM, outcome="not-an-outcome")

    assert "outcome" in str(excinfo.value)


def test_s5_tag_prompt_version_is_conv_v2() -> None:
    """Contract section 5 -- the summary and tag layer is the conv-v2 one."""
    worker = require_module("memfw.conversations.worker")

    assert worker.TAG_PROMPT_VERSION == "conv-v2"
    assert worker.PROMPT_VERSION == "conv-v1"
    assert worker.TAG_TASKS == ("chunk_summary", "session_summary")


# ---------------------------------------------------------------------------
# Section 6 -- the new-format proof
# ---------------------------------------------------------------------------


def test_s6_registering_a_reader_is_enough_for_ingest(synthetic_home: Conversations) -> None:
    """Contract section 6 -- "only registering the Reader is needed for the ingest to complete"."""
    sources = require_module("memfw.history.sources")

    counts = ingest(synthetic_home)

    assert sources.READERS[FAKE_AGENT].agent == FAKE_AGENT
    assert counts.sessions_seen == 1
    assert counts.sessions_read == 1
    assert counts.records_new == 2
    assert counts.roots_failed == 0
    assert counts.sessions_failed == 0


def test_s6_new_format_serves_list_search_get_and_handoff(synthetic_home: Conversations) -> None:
    """Contract section 6 -- "ingest, list/search/get/handoff all complete"."""
    share = build_share(synthetic_home)

    listed = share.list_sessions()
    searched = share.search(TERM)
    fetched = share.get(FAKE_SESSION_ID)
    packed = share.handoff(FAKE_SESSION_ID)

    assert {s["session_id"] for s in listed["sessions"]} == {FAKE_SESSION_ID, OTHER_SESSION_ID}
    assert searched["results"]
    assert fetched["turns"]
    assert packed["kind"] == "handoff"


def test_s6_new_format_keeps_the_fixed_fields(synthetic_home: Conversations) -> None:
    """Contract section 6 -- "the contract test also checks the fixed fields"."""
    require_module("memfw.history.sources.base")
    share = build_share(synthetic_home)

    reader = FakeReader()
    locator = next(iter(reader.sessions(synthetic_home.source_root)))
    record = next(iter(reader.read(locator)))

    assert tuple(locator.__dataclass_fields__) == LOCATOR_FIELDS
    assert tuple(record.__dataclass_fields__) == RECORD_FIELDS
    assert locator.agent == FAKE_AGENT
    assert record.agent == FAKE_AGENT

    session = next(
        s for s in share.list_sessions()["sessions"] if s["session_id"] == FAKE_SESSION_ID
    )
    assert session["app"] == FAKE_AGENT


def test_s6_new_format_reports_counts_and_offsets(synthetic_home: Conversations) -> None:
    """Contract section 6 -- "the contract test also checks the counts, the offset and the handoff
    top level keys".
    """
    share = build_share(synthetic_home)

    session = next(
        s for s in share.list_sessions()["sessions"] if s["session_id"] == FAKE_SESSION_ID
    )
    turns = share.get(FAKE_SESSION_ID)["turns"]
    pack = share.handoff(FAKE_SESSION_ID)

    assert session["turns"] == 2
    assert [turn["index"] for turn in turns] == [0, 1]
    # The turn carries no offset of its own (contract section 3); the offset
    # is the position key in the source record and rides in the ref.
    assert [turn["ref"].rsplit("@", 1)[1] for turn in turns] == ["0", "1"]
    assert pack["source"]["turns_read"] == 2
    assert pack["source"]["turns_start"] == 0
    assert set(pack) >= {"notice", "kind", "for_agent", "source", "system", "truncated"}


# ---------------------------------------------------------------------------
# Privacy and identity
# ---------------------------------------------------------------------------


def test_p_check_app_rejects_an_empty_name() -> None:
    """Privacy -- the app identity check refuses an empty name."""
    transcripts = require_module("memfw.history.transcripts")

    for value in ("", None):
        with pytest.raises(Exception) as excinfo:
            transcripts.check_app(value)
        assert "invalid app name" in str(excinfo.value)


def test_p_check_app_rejects_a_name_with_a_space_or_a_slash() -> None:
    """Privacy -- the app identity check refuses names that could carry a path."""
    transcripts = require_module("memfw.history.transcripts")

    for value in ("my app", "a/b", "../escape"):
        with pytest.raises(Exception) as excinfo:
            transcripts.check_app(value)
        assert "invalid app name" in str(excinfo.value)


def test_p_check_app_normalises_the_case() -> None:
    """Privacy -- the app identity is normalised, so "OPERATOR" and "operator" are one identity."""
    transcripts = require_module("memfw.history.transcripts")

    assert transcripts.check_app("OPERATOR") == "operator"
    assert transcripts.check_app("Claude") == "claude"


def test_p_check_id_rejects_an_empty_id() -> None:
    """Privacy -- the session id check refuses an empty id."""
    transcripts = require_module("memfw.history.transcripts")

    with pytest.raises(Exception) as excinfo:
        transcripts.check_id("")
    assert "invalid session_id" in str(excinfo.value)


def test_p_app_filter_limits_the_visible_sessions(synthetic_home: Conversations) -> None:
    """Privacy -- "readable by app": the app filter limits what is visible."""
    share = build_share(synthetic_home)

    visible = share.list_sessions(app=FAKE_AGENT)

    assert [s["session_id"] for s in visible["sessions"]] == [FAKE_SESSION_ID]
    assert share.list_sessions(app="no-such-app")["sessions"] == []


def test_p_as_app_identity_decides_the_visibility_rules(synthetic_home: Conversations) -> None:
    """Privacy -- "``as_app``" is the identity whose visibility rules apply."""
    policy = require_module("memfw.conversations.policy")

    rules = policy.SharePolicy.from_config(
        {
            "conversation_share": {
                "enabled": True,
                "apps": {OTHER_AGENT: {"readable": False, "can_read": True, "process": True}},
            }
        }
    )

    assert rules.readable(OTHER_AGENT) is False
    assert rules.readable(FAKE_AGENT) is True
    assert OTHER_AGENT in rules.hidden()
    assert rules.scope("acceptance")[1] == (OTHER_AGENT,)


def test_p_for_agent_identity_is_recorded_in_the_pack(synthetic_home: Conversations) -> None:
    """Privacy -- "``for_agent``" is the identity that continues, and it is in the pack."""
    share = build_share(synthetic_home)

    pack = share.handoff(FAKE_SESSION_ID, for_agent="claude")

    assert pack["for_agent"] == "claude"


def test_p_the_cli_rejects_an_invalid_as_app(synthetic_home: Conversations) -> None:
    """Privacy -- the CLI refuses an identity that is not a valid app name."""
    build_share(synthetic_home)

    code, out, err = run_cli(
        "conversations",
        "list",
        "--root",
        str(synthetic_home.vault_root),
        "--store",
        str(synthetic_home.store_path),
        "--as-app",
        "not a valid app",
    )

    assert code != 0
    assert "invalid app name" in (out + err)


def test_p_error_messages_do_not_leak_paths(synthetic_home: Conversations) -> None:
    """Privacy -- an error message names the problem, never the path."""
    share = build_share(synthetic_home)

    with pytest.raises(Exception) as excinfo:
        share.get("no-such-session")
    message = str(excinfo.value)

    assert str(synthetic_home.vault_root) not in message
    assert str(synthetic_home.home) not in message
    assert str(synthetic_home.store_path) not in message
    assert "session not found" in message


def test_p_a_secret_shaped_turn_is_withheld(synthetic_home: Conversations) -> None:
    """Privacy -- the store withholds a secret-shaped turn instead of storing it."""
    transcripts = require_module("memfw.history.transcripts")
    share = build_share(synthetic_home)
    source_root = synthetic_home.source_root
    (source_root / "sess-secret.jsonl").write_text(
        json.dumps(
            {
                "session_id": "sess-secret",
                "turns": [
                    {
                        "role": "user",
                        "text": SECRET_TEXT,
                        "ts": "2026-01-03T00:00:00Z",
                    }
                ],
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    ingest(synthetic_home)
    share = build_share(synthetic_home)

    payload = share.get("sess-secret")
    turn = payload["turns"][0]

    assert turn["withheld"] is True
    assert SECRET_TEXT not in turn["text"]
    assert turn["text"] == transcripts.WITHHELD


def test_p_the_withheld_turn_keeps_its_shape(synthetic_home: Conversations) -> None:
    """Privacy -- a withheld turn keeps every field; only the text is replaced."""
    share = build_share(synthetic_home)
    (synthetic_home.source_root / "sess-secret.jsonl").write_text(
        json.dumps(
            {
                "session_id": "sess-secret",
                "turns": [
                    {
                        "role": "user",
                        "text": SECRET_TEXT,
                        "ts": "2026-01-03T00:00:00Z",
                    }
                ],
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    ingest(synthetic_home)
    share = build_share(synthetic_home)

    turn = share.get("sess-secret")["turns"][0]

    assert tuple(turn) == TURN_FIELDS
    assert turn["index"] == 0
    assert turn["role"] == "user"
    assert turn["ts"] == "2026-01-03T00:00:00Z"


# ---------------------------------------------------------------------------
# The "key present, value null or empty" fields, one per field
# ---------------------------------------------------------------------------


def test_f_list_sessions_next_offset_is_null_when_the_list_is_complete(
    synthetic_home: Conversations,
) -> None:
    """Contract section 3 -- ``next_offset`` is present and null when nothing follows."""
    share = build_share(synthetic_home)

    payload = share.list_sessions()

    assert "next_offset" in payload
    assert payload["next_offset"] is None


def test_f_search_next_offset_is_null_when_the_list_is_complete(
    synthetic_home: Conversations,
) -> None:
    """Contract section 3 -- ``next_offset`` is present and null when nothing follows."""
    share = build_share(synthetic_home)

    payload = share.search(TERM)

    assert "next_offset" in payload
    assert payload["next_offset"] is None


def test_f_get_next_start_is_null_when_nothing_follows(synthetic_home: Conversations) -> None:
    """Contract section 3 -- ``next_start`` is present and null when nothing follows."""
    share = build_share(synthetic_home)

    payload = share.get(FAKE_SESSION_ID)

    assert "next_start" in payload
    assert payload["next_start"] is None


def test_f_handoff_for_agent_is_null_when_it_is_not_requested(
    synthetic_home: Conversations,
) -> None:
    """Contract section 4 -- ``for_agent`` is present and null when no target was named."""
    share = build_share(synthetic_home)

    pack = share.handoff(FAKE_SESSION_ID)

    assert "for_agent" in pack
    assert pack["for_agent"] is None


def test_f_turn_tool_calls_is_an_empty_list(synthetic_home: Conversations) -> None:
    """Contract section 3 -- ``tool_calls`` is present and empty when the turn had none."""
    share = build_share(synthetic_home)

    turn = share.get(FAKE_SESSION_ID)["turns"][0]

    assert "tool_calls" in turn
    assert turn["tool_calls"] == []


def test_f_handoff_files_touched_is_an_empty_list(synthetic_home: Conversations) -> None:
    """Contract section 4 -- ``files_touched`` is present and empty when the session touched
    none.
    """
    share = build_share(synthetic_home)

    system = share.handoff(FAKE_SESSION_ID)["system"]

    assert "files_touched" in system
    assert system["files_touched"] == []


def test_f_handoff_decisions_and_open_questions_are_empty_lists(
    synthetic_home: Conversations,
) -> None:
    """Contract section 4 -- ``decisions`` and ``open_questions`` are present and empty."""
    share = build_share(synthetic_home)

    system = share.handoff(FAKE_SESSION_ID)["system"]

    assert system["decisions"] == []
    assert system["open_questions"] == []


def test_f_handoff_truncated_is_false_for_a_short_session(synthetic_home: Conversations) -> None:
    """Contract section 4 -- ``truncated`` is present and false when nothing was cut."""
    share = build_share(synthetic_home)

    pack = share.handoff(FAKE_SESSION_ID)

    assert "truncated" in pack
    assert pack["truncated"] is False

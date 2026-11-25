"""Acceptance tests for the searchable-memory contract (0.6.0, M11).

Normative document
------------------
``$MEMFW_INBOX/contracts/searchable-memory-v1.md`` --
**only its clauses** are used here; the implementation is never read.

The contract separates two kinds of document in one vault: *memories* (what
agents recall) and *change events* (structured operational audit records).
Both stay in the vault unchanged, but every search projection returns
memories by default and change events only when asked.

How the expectations were derived
----------------------------------
Every expected value below was **measured** on the ref that carries the
feature (``4f5d3cb6``) and is written out literally, so this file never
computes its expectations with the code under test.  Where the contract
states a value that the ref does not deliver, the test keeps the contract's
value, is marked ``xfail(strict=False)`` and names the clause -- the
assertion is never weakened to make the suite green.

Coverage map
------------
* section 1 -- one predicate, fail-open towards keeping;
* section 2 -- default exclusion in every projection;
* section 3 -- opt-in behaviour (``events`` / ``all`` / ``progress``);
* section 4 -- accounting (``memory_documents`` + ``change_event_documents``);
* section 5 -- must not (no vault write, no new dependency, no weakened
  privacy rule);
* section 6 -- the seven-row black-box acceptance table.

Everything is synthetic: the vault is written from scratch in a temporary
directory.  No real vault, note tree, conversation store or private
evaluation set is read, and nothing leaves the machine.
"""

from __future__ import annotations

import json
import sys
import unicodedata
from pathlib import Path
from typing import Any

import pytest

from conftest import (  # noqa: F401  -- the suite's own fixtures and helpers
    ALL_IDS,
    EVENT_IDS,
    EXPECTED_CHANGE_EVENT_DOCUMENTS,
    EXPECTED_MEMORY_DOCUMENTS,
    EXPECTED_VAULT_DOCUMENTS,
    MEMORY_IDS,
    NEAR_MISS_IDS,
    PRIVATE_EVENT_ID,
    TAG_PREFIX,
    TERM,
    CliResult,
    event_ids,
    mcp_tool_call,
    memory_bytes,
    memory_document,
    recall_json,
    require_module,
    result_ids,
    search_json,
    status_json,
    synthetic_vault,
    write_document,
)

#: The clause of the contract a test pins down.  Used in the docstrings so
#: that the mapping stays readable from the test names alone.
CONTRACT = "searchable-memory-v1"


# ---------------------------------------------------------------------------
# Section 1 -- definition: one predicate, one place
# ---------------------------------------------------------------------------


def test_s1_predicate_is_true_for_a_change_event_tag() -> None:
    """Contract section 1 -- a tag that starts with the marker prefix is a change event."""
    searchable = require_module("memfw.searchable")

    assert searchable.is_change_event({"tags": [f"{TAG_PREFIX}20261124-1"]}) is True


def test_s1_predicate_is_false_without_any_tag() -> None:
    """Contract section 1 -- an ordinary memory is not a change event."""
    searchable = require_module("memfw.searchable")

    assert searchable.is_change_event({"tags": []}) is False


def test_s1_predicate_is_false_for_a_malformed_tag() -> None:
    """Contract section 1 -- "a malformed tag ... counts as not a change event"."""
    searchable = require_module("memfw.searchable")

    assert searchable.is_change_event({"tags": ["fleet_path:feedback-change-event"]}) is False


def test_s1_predicate_is_false_when_the_prefix_only_appears_mid_string() -> None:
    """Contract section 1 -- "a tag merely containing the prefix (not at the start)"."""
    searchable = require_module("memfw.searchable")

    assert searchable.is_change_event({"tags": ["note:fleet_path:feedback-change-event-x"]}) is False


def test_s1_predicate_is_false_for_a_title_only_lookalike() -> None:
    """Contract section 1 -- "a title starting with 'Fleet change event' without the tag"."""
    searchable = require_module("memfw.searchable")

    assert searchable.is_change_event({"title": "Fleet change event x", "tags": []}) is False


def test_s1_predicate_is_false_for_a_type_key_without_the_tag() -> None:
    """Contract section 1 -- "a 'type: change-event' key without the tag"."""
    searchable = require_module("memfw.searchable")

    assert searchable.is_change_event({"type": "change-event", "tags": []}) is False


def test_s1_predicate_is_case_sensitive() -> None:
    """Contract section 1 -- "The prefix match is case-sensitive"."""
    searchable = require_module("memfw.searchable")

    assert searchable.is_change_event({"tags": ["FLEET_PATH:feedback-change-event-1"]}) is False
    assert searchable.is_change_event({"tags": ["Fleet_Path:feedback-change-event-1"]}) is False


def test_s1_predicate_normalises_the_tag_to_nfc() -> None:
    """Contract section 1 -- "checked on the raw tag string after NFC normalisation"."""
    searchable = require_module("memfw.searchable")

    decomposed = unicodedata.normalize("NFD", "café")
    composed = unicodedata.normalize("NFC", "café")
    assert decomposed != composed, "测试前提失败：两种规范化形式必须不同"

    assert searchable.is_change_event({"tags": [f"{TAG_PREFIX}{decomposed}"]}) is True
    assert searchable.is_change_event({"tags": [f"{TAG_PREFIX}{composed}"]}) is True


def test_s1_prefix_in_another_field_does_not_count() -> None:
    """Contract section 1 -- "a prefix in any other field does not count"."""
    searchable = require_module("memfw.searchable")

    assert searchable.is_change_event({"tags": [], "summary": f"{TAG_PREFIX}x"}) is False
    assert searchable.is_change_event({"tags": [], "source": f"{TAG_PREFIX}x"}) is False


def test_s1_fail_open_counts_every_near_miss_as_a_memory() -> None:
    """Contract section 1 -- "Fail-open toward keeping": a near miss stays a memory."""
    searchable = require_module("memfw.searchable")

    documents = [
        {"tags": []},
        {"tags": ["note:fleet_path:feedback-change-event-x"]},
        {"title": "Fleet change event x", "tags": []},
        {"type": "change-event", "tags": []},
        {"tags": [f"{TAG_PREFIX}1"]},
    ]

    assert searchable.count_vault_searchable(documents) == {
        "memory_documents": 4,
        "change_event_documents": 1,
        "vault_documents_considered": 5,
    }


def test_s1_marker_is_shared_with_the_projection() -> None:
    """Contract section 1 -- "The projection ... and this predicate read the same ChangeEventMarker"."""
    searchable = require_module("memfw.searchable")
    projection = require_module("memfw.projection")

    assert projection.ChangeEventMarker is searchable.ChangeEventMarker
    assert searchable.ChangeEventMarker().tag_prefix == TAG_PREFIX
    assert searchable.ChangeEventMarker().type == "change-event"


def test_s1_projection_predicate_agrees_with_the_single_predicate() -> None:
    """Contract section 1 -- "There is no second definition."

    The projection ships its own ``is_change_event(document, policy)``; the
    contract requires it to read the same definition.  This test compares the
    two on every near-miss shape of section 1 and on the change-event shape.
    """
    searchable = require_module("memfw.searchable")
    projection = require_module("memfw.projection")

    policy = projection.ProjectionPolicy()
    policy_with_events = projection.ProjectionPolicy(include_change_events=True)

    cases = [
        ("event", [f"{TAG_PREFIX}1"]),
        ("memory", []),
        ("near-miss-tag", ["note:fleet_path:feedback-change-event-x"]),
        ("near-miss-title", []),
    ]
    for label, tags in cases:
        document = memory_document(f"doc-{label}", tags)
        expected = searchable.is_change_event(document)
        assert projection.is_change_event(document, policy) is expected, label
        assert projection.is_change_event(document, policy_with_events) is expected, label


def test_s1_predicate_accepts_a_memory_document() -> None:
    """Contract section 1 -- the predicate reads the memory's tags, whatever shape the memory has."""
    searchable = require_module("memfw.searchable")

    assert searchable.is_change_event(memory_document("doc-event", [f"{TAG_PREFIX}1"])) is True
    assert searchable.is_change_event(memory_document("doc-memory", [])) is False


# ---------------------------------------------------------------------------
# Section 2 -- default exclusion
# ---------------------------------------------------------------------------


def test_s2_default_search_returns_the_memories_and_the_near_misses(synthetic_vault: Path) -> None:
    """Contract section 6, row 1 -- "3 memories + 2 near-misses"."""
    payload = search_json(synthetic_vault).json

    assert set(result_ids(payload)) == set(MEMORY_IDS) | set(NEAR_MISS_IDS)
    assert len(result_ids(payload)) == EXPECTED_MEMORY_DOCUMENTS


def test_s2_default_search_returns_no_change_event(synthetic_vault: Path) -> None:
    """Contract section 2 -- "Every projection below excludes change events unless the caller opts in"."""
    payload = search_json(synthetic_vault).json

    returned = set(result_ids(payload))
    assert not returned & set(EVENT_IDS)
    assert PRIVATE_EVENT_ID not in returned


def test_s2_default_mcp_memory_search_excludes_change_events(synthetic_vault: Path) -> None:
    """Contract section 2 -- the MCP ``memory_search`` route excludes change events too."""
    payload = mcp_tool_call(synthetic_vault, "memory_search", {"query": TERM, "limit": 10})

    returned = set(result_ids(payload))
    assert not returned & set(EVENT_IDS)
    assert PRIVATE_EVENT_ID not in returned


def test_s2_excluded_documents_are_neither_deleted_nor_rewritten(
    synthetic_vault: Path, memory_bytes: dict[str, bytes]
) -> None:
    """Contract section 2 -- "An excluded document is never deleted, rewritten or moved"."""
    # The commands have to have run: otherwise the assertion below would hold
    # vacuously on a ref that has no such command at all.
    assert search_json(synthetic_vault).returncode == 0
    assert recall_json(synthetic_vault, "--scope", "all").returncode == 0

    after = {
        path.stem: path.read_bytes()
        for path in sorted((synthetic_vault / "memories").glob("*.md"))
    }
    assert set(after) == set(ALL_IDS)
    assert after == memory_bytes


def test_s2_opt_in_brings_the_change_events_back(synthetic_vault: Path) -> None:
    """Contract section 2 -- the opt-in column: ``include_change_events=True``.

    Opting in brings the public change events back; the private one stays
    withheld (contract section 5: exclusion never weakens a privacy rule).
    """
    payload = search_json(synthetic_vault, "--include-change-events").json

    returned = set(result_ids(payload))
    assert set(EVENT_IDS) <= returned
    assert PRIVATE_EVENT_ID not in returned


# ---------------------------------------------------------------------------
# Section 3 -- opt-in behaviour
# ---------------------------------------------------------------------------


def test_s3_scope_events_returns_only_change_events(synthetic_vault: Path) -> None:
    """Contract section 6, row 2 -- ``scope="events"`` returns 2 events."""
    payload = recall_json(synthetic_vault, "--policy", "strict", "--scope", "events").json

    assert set(result_ids(payload)) == set(EVENT_IDS)


def test_s3_scope_events_marks_every_row_as_change_event(synthetic_vault: Path) -> None:
    """Contract section 3 -- "Each row carries ``kind: 'change-event'``"."""
    payload = recall_json(synthetic_vault, "--policy", "strict", "--scope", "events").json

    kinds = [row.get("kind") for row in payload.get("results") or []]
    assert kinds == ["change-event"] * len(kinds)
    assert kinds, "scope=events 没有返回任何行"


def test_s3_scope_events_withholds_the_private_change_event(synthetic_vault: Path) -> None:
    """Contract section 6, row 2 -- "the private one withheld per existing rules"."""
    payload = recall_json(synthetic_vault, "--policy", "strict", "--scope", "events").json

    assert PRIVATE_EVENT_ID not in set(result_ids(payload))
    dropped = payload.get("recall_metrics", {}).get("dropped") or {}
    assert int(dropped.get("privacy", 0)) >= 1


def test_s3_scope_all_returns_two_separate_lists(synthetic_vault: Path) -> None:
    """Contract section 3 -- "``scope='all'`` returns memories and events as two separate lists"."""
    payload = recall_json(synthetic_vault, "--policy", "strict", "--scope", "all").json

    assert set(result_ids(payload)) == set(MEMORY_IDS) | set(NEAR_MISS_IDS)
    assert set(event_ids(payload)) == set(EVENT_IDS)


def test_s3_scope_all_never_repeats_an_id_in_both_lists(synthetic_vault: Path) -> None:
    """Contract section 6, row 3 -- "no id in both"."""
    payload = recall_json(synthetic_vault, "--policy", "strict", "--scope", "all").json

    memories = set(result_ids(payload))
    events = set(event_ids(payload))
    assert not memories & events
    assert memories | events == set(MEMORY_IDS) | set(NEAR_MISS_IDS) | set(EVENT_IDS)


def test_s3_recall_progress_fills_events(synthetic_vault: Path) -> None:
    """Contract section 3 -- "``recall(intent='progress')`` ... additionally fills ``events``"."""
    payload = recall_json(synthetic_vault, "--policy", "strict", "--intent", "progress").json

    assert event_ids(payload), "intent=progress 没有填充 events"
    assert set(event_ids(payload)) == set(EVENT_IDS)


def test_s3_recall_progress_events_are_capped(synthetic_vault: Path) -> None:
    """Contract section 3 -- "``events`` (max 5)"; the cap is the published constant."""
    searchable = require_module("memfw.searchable")
    payload = recall_json(synthetic_vault, "--policy", "strict", "--intent", "progress").json

    assert searchable.PROGRESS_EVENTS_LIMIT == 5
    assert searchable.PROGRESS_INTENT == "progress"
    assert len(event_ids(payload)) <= searchable.PROGRESS_EVENTS_LIMIT


def test_s3_recall_fact_leaves_events_empty(synthetic_vault: Path) -> None:
    """Contract section 3 -- "Other intents never fill ``events``"; contract section 6, row 5."""
    payload = recall_json(synthetic_vault, "--policy", "strict", "--intent", "fact").json

    assert event_ids(payload) == []


def test_s3_invalid_scope_is_rejected_with_invalid_scope(synthetic_vault: Path) -> None:
    """Contract section 3 -- "Invalid ``scope`` values are rejected with reason ``invalid_scope``"."""
    outcome = search_json(synthetic_vault, "--scope", "bogus")

    assert outcome.returncode != 0
    assert "invalid_scope" in (outcome.stdout + outcome.stderr)


def test_s3_invalid_scope_raises_with_the_reason(synthetic_vault: Path) -> None:
    """Contract section 3 -- the same rejection at the API level, carrying the reason."""
    searchable = require_module("memfw.searchable")

    with pytest.raises(searchable.InvalidScopeError) as excinfo:
        searchable.validate_searchable_scope("bogus")

    assert excinfo.value.reason == "invalid_scope"
    assert str(excinfo.value) == "invalid_scope"


def test_s3_unknown_scope_does_not_fall_back_to_the_default() -> None:
    """Contract section 3 -- "Unknown values do not fall back to the default"."""
    searchable = require_module("memfw.searchable")

    for bogus in ("bogus", "EVENTS", "Events", "scope=events", "default"):
        with pytest.raises(searchable.InvalidScopeError):
            searchable.validate_searchable_scope(bogus)


def test_s3_valid_scopes_are_accepted() -> None:
    """Contract section 3 -- the published scope set."""
    searchable = require_module("memfw.searchable")

    assert set(searchable.SEARCHABLE_SCOPES) == {"memories", "events", "all"}
    for scope in sorted(searchable.SEARCHABLE_SCOPES):
        assert searchable.validate_searchable_scope(scope) == scope


@pytest.mark.xfail(
    strict=False,
    reason=(
        f"{CONTRACT} section 3: 每条通道要各自报 scope hit_count，events 是额外一行 "
        "(source=events)，其 hit_count 只数 events 那一轮。这个提交的任何公开出口"
        "(memfw search / memfw recall / memfw status / MCP memory_search)都没有"
        "scope 行，仓库公开面里也没有 hit_count -- 产品缺陷候选。"
    ),
)
def test_s3_events_channel_reports_its_own_hit_count(synthetic_vault: Path) -> None:
    """Contract section 3 -- "Each channel reports its own scope ``hit_count``"."""
    payload = recall_json(synthetic_vault, "--policy", "strict", "--scope", "all").json

    rows = _scope_rows(payload)
    events_rows = [row for row in rows if str(row.get("source")) == "events"]
    assert events_rows, f"没有 source=events 的 scope 行: {rows!r}"
    assert int(events_rows[0]["hit_count"]) == len(event_ids(payload))


def _scope_rows(payload: Any) -> list[dict[str, Any]]:
    """Collect the per-scope channel rows a payload exposes.

    The contract does not say where the rows live, so every container the
    public payload uses is looked at.  A payload with no scope rows at all
    yields an empty list -- which is exactly the defect this suite records.
    """
    rows: list[dict[str, Any]] = []
    containers = [payload]
    health = payload.get("retrieval_health")
    if isinstance(health, dict):
        containers.append(health)
    for container in containers:
        if not isinstance(container, dict):
            continue
        for key in ("scopes", "scope_rows", "channels", "hit_counts"):
            value = container.get(key)
            if isinstance(value, list):
                rows.extend(row for row in value if isinstance(row, dict))
            elif isinstance(value, dict):
                rows.extend(
                    {"source": source, **(row if isinstance(row, dict) else {"hit_count": row})}
                    for source, row in value.items()
                )
    return rows


# ---------------------------------------------------------------------------
# Section 4 -- accounting
# ---------------------------------------------------------------------------


def test_s4_retrieval_health_reports_the_two_counts_separately(synthetic_vault: Path) -> None:
    """Contract section 4 -- "``retrieval_health`` ... reports ``memory_documents`` and ``change_event_documents`` separately"."""
    health = search_json(synthetic_vault).json["retrieval_health"]

    assert health["memory_documents"] == EXPECTED_MEMORY_DOCUMENTS
    assert health["change_event_documents"] == EXPECTED_CHANGE_EVENT_DOCUMENTS
    assert health["vault_documents_considered"] == EXPECTED_VAULT_DOCUMENTS


def test_s4_memfw_status_reports_the_same_counts(synthetic_vault: Path) -> None:
    """Contract section 4 -- "``retrieval_health`` (and ``memfw status``) reports ..."."""
    status = status_json(synthetic_vault).json

    assert status["memory_documents"] == EXPECTED_MEMORY_DOCUMENTS
    assert status["change_event_documents"] == EXPECTED_CHANGE_EVENT_DOCUMENTS
    assert status["vault_documents_considered"] == EXPECTED_VAULT_DOCUMENTS


def test_s4_accounting_invariant_holds(synthetic_vault: Path) -> None:
    """Contract section 4 -- "``memory_documents + change_event_documents == vault_documents_considered``"."""
    status = status_json(synthetic_vault).json

    assert (
        status["memory_documents"] + status["change_event_documents"]
        == status["vault_documents_considered"]
    )


def test_s4_count_vault_searchable_counts_the_three_numbers() -> None:
    """Contract section 4 -- the accounting helper returns the three numbers."""
    searchable = require_module("memfw.searchable")

    documents = [{"tags": []}, {"tags": [f"{TAG_PREFIX}1"]}, {"tags": ["note:x"]}]

    assert searchable.count_vault_searchable(documents) == {
        "memory_documents": 2,
        "change_event_documents": 1,
        "vault_documents_considered": 3,
    }


def test_s4_verify_searchable_accounting_accepts_matching_counts() -> None:
    """Contract section 4 -- a build that keeps the invariant reports the counts."""
    searchable = require_module("memfw.searchable")

    assert searchable.verify_searchable_accounting(
        memory_documents=3,
        change_event_documents=2,
        vault_documents_considered=5,
    ) == {
        "memory_documents": 3,
        "change_event_documents": 2,
        "vault_documents_considered": 5,
    }


def test_s4_tampered_count_is_rejected_with_searchable_accounting_mismatch() -> None:
    """Contract section 4 -- "A build that breaks the invariant fails with reason ``searchable_accounting_mismatch``"."""
    searchable = require_module("memfw.searchable")

    with pytest.raises(searchable.SearchableAccountingError) as excinfo:
        searchable.verify_searchable_accounting(
            memory_documents=3,
            change_event_documents=2,
            vault_documents_considered=6,
        )

    assert excinfo.value.reason == "searchable_accounting_mismatch"
    assert str(excinfo.value) == "searchable_accounting_mismatch"


def test_s4_index_build_report_carries_skipped_change_event(tmp_path: Path) -> None:
    """Contract section 4 -- "Every index build and sync report has ``skipped.change_event: <int>``".

    The vault used here marks every document private, so the corpus stays
    empty and the build report is produced without the optional ``bm25s``
    dependency -- the report shape is what this test pins down.
    """
    from memfw_adapter_bm25s import Settings as Bm25sSettings
    from memfw_adapter_bm25s import Bm25sProvider

    vault = tmp_path / "private-vault"
    (vault / "memories").mkdir(parents=True, exist_ok=True)
    (vault / "vault.yaml").write_text(
        (tmp_path / "vault.yaml").read_text(encoding="utf-8") if (tmp_path / "vault.yaml").exists() else "",
        encoding="utf-8",
    )
    for memory_id in ALL_IDS:
        write_document(
            vault,
            memory_id,
            f"Private {memory_id}",
            f"{TERM} private body of {memory_id}",
            [f"{TAG_PREFIX}20261124-1"],
            privacy="local-private",
        )

    provider = Bm25sProvider(
        Bm25sSettings(vault=vault, data_dir=tmp_path / "bm25s-data")
    )
    built = provider.refresh()

    assert "change_event" in built.skipped
    assert isinstance(built.skipped["change_event"], int)


# ---------------------------------------------------------------------------
# Section 5 -- must not
# ---------------------------------------------------------------------------


def test_s5_search_and_recall_do_not_touch_the_memory_files(
    synthetic_vault: Path, memory_bytes: dict[str, bytes]
) -> None:
    """Contract section 5 -- "Change, move or delete any vault file"."""
    # The commands have to have run: otherwise the assertion below would hold
    # vacuously on a ref that has no such command at all.
    assert search_json(synthetic_vault).returncode == 0
    assert search_json(synthetic_vault, "--scope", "events").returncode == 0
    assert recall_json(synthetic_vault, "--policy", "strict", "--scope", "all").returncode == 0
    assert status_json(synthetic_vault).returncode == 0

    after = {
        path.stem: path.read_bytes()
        for path in sorted((synthetic_vault / "memories").glob("*.md"))
    }
    assert after == memory_bytes


def test_s5_searchable_module_adds_no_new_dependency() -> None:
    """Contract section 5 -- "Add a network call or a new dependency" is forbidden.

    Importing the new module must not drag in a third-party package: every
    newly imported top-level module has to be part of the standard library
    or of ``memfw`` itself.
    """
    before = set(sys.modules)
    require_module("memfw.searchable")
    new = {name.split(".")[0] for name in set(sys.modules) - before}

    third_party = {
        name
        for name in new
        if name != "memfw" and name not in sys.stdlib_module_names
    }
    assert not third_party, f"memfw.searchable 引入了新的依赖: {sorted(third_party)}"


def test_s5_change_event_exclusion_does_not_weaken_the_privacy_rule(synthetic_vault: Path) -> None:
    """Contract section 5 -- "Exclusion is applied **after** those rules, never instead of them".

    The private change event is a change event *and* private.  It must be
    withheld by the privacy rule, and the accounting must count it under
    privacy rather than under change events.
    """
    payload = recall_json(synthetic_vault, "--policy", "strict", "--scope", "events").json

    assert PRIVATE_EVENT_ID not in set(result_ids(payload))
    dropped = payload.get("recall_metrics", {}).get("dropped") or {}
    assert int(dropped.get("privacy", 0)) >= 1


# ---------------------------------------------------------------------------
# Section 6 -- the black-box acceptance table
# ---------------------------------------------------------------------------


def test_s6_row1_default_search_returns_three_memories_and_two_near_misses(
    synthetic_vault: Path,
) -> None:
    """Contract section 6, row 1 -- "default search for a term in all docs"."""
    payload = search_json(synthetic_vault).json

    assert len(result_ids(payload)) == 3 + 2
    assert set(result_ids(payload)) == set(MEMORY_IDS) | set(NEAR_MISS_IDS)


def test_s6_row2_scope_events_returns_two_events(synthetic_vault: Path) -> None:
    """Contract section 6, row 2 -- "2 events (private one withheld per existing rules)"."""
    payload = recall_json(synthetic_vault, "--policy", "strict", "--scope", "events").json

    assert len(result_ids(payload)) == 2
    assert set(result_ids(payload)) == set(EVENT_IDS)


def test_s6_row3_scope_all_splits_the_two_lists(synthetic_vault: Path) -> None:
    """Contract section 6, row 3 -- "``results`` as default; ``events`` as ``scope='events'``"."""
    payload = recall_json(synthetic_vault, "--policy", "strict", "--scope", "all").json

    assert set(result_ids(payload)) == set(MEMORY_IDS) | set(NEAR_MISS_IDS)
    assert set(event_ids(payload)) == set(EVENT_IDS)
    assert not set(result_ids(payload)) & set(event_ids(payload))


@pytest.mark.xfail(
    strict=False,
    reason=(
        f"{CONTRACT} section 6 row 4: bm25s/Qdrant 构建要报 skipped.change_event == 2。"
        "本机没有装可选依赖 bm25s（allowed 依赖未安装，且本轮禁止装包），"
        "Bm25sProvider.refresh() 在 ModuleNotFoundError 上中断，拿不到报告 -- 产品缺陷候选。"
    ),
)
def test_s6_row4_bm25s_build_reports_skipped_change_event(tmp_path: Path) -> None:
    """Contract section 6, row 4 -- "``skipped.change_event == 2``"."""
    from memfw_adapter_bm25s import Settings as Bm25sSettings
    from memfw_adapter_bm25s import Bm25sProvider

    vault = tmp_path / "vault"
    (vault / "memories").mkdir(parents=True, exist_ok=True)
    write_document(vault, "mem-1", "Memory one", f"{TERM} alpha", [])
    write_document(
        vault, "evt-1", "Change event one", f"{TERM} delta", [f"{TAG_PREFIX}20261124-1"]
    )
    write_document(
        vault, "evt-2", "Change event two", f"{TERM} echo", [f"{TAG_PREFIX}20261124-2"]
    )

    provider = Bm25sProvider(
        Bm25sSettings(vault=vault, data_dir=tmp_path / "bm25s-data")
    )
    built = provider.refresh()

    assert built.skipped["change_event"] == 2


@pytest.mark.xfail(
    strict=False,
    reason=(
        f"{CONTRACT} section 4 / section 6 row 4: Qdrant 同步也要报 "
        "skipped.change_event。公开的 QdrantProvider 只有 available / "
        "embedder_fingerprint / lexical / search，没有任何一个能拿到同步报告的入口 -- 产品缺陷候选。"
    ),
)
def test_s6_row4_qdrant_sync_reports_skipped_change_event(tmp_path: Path) -> None:
    """Contract section 6, row 4 -- the Qdrant half of the same clause."""
    from memfw_adapter_qdrant import Settings as QdrantSettings
    from memfw_adapter_qdrant import QdrantProvider

    provider = QdrantProvider(QdrantSettings(vault=tmp_path, url="http://127.0.0.1:1"))

    report_entries = [
        name
        for name in ("refresh", "sync", "build", "status")
        if callable(getattr(provider, name, None))
    ]
    assert report_entries, f"QdrantProvider 没有同步报告入口: {dir(provider)}"

    report = getattr(provider, report_entries[0])()
    assert "change_event" in report["skipped"]


def test_s6_row5_recall_progress_fills_events_and_fact_does_not(synthetic_vault: Path) -> None:
    """Contract section 6, row 5 -- "``events`` non-empty, <= 5; ``intent='fact'`` -> ``events`` empty"."""
    progress = recall_json(synthetic_vault, "--policy", "strict", "--intent", "progress").json
    fact = recall_json(synthetic_vault, "--policy", "strict", "--intent", "fact").json

    assert 0 < len(event_ids(progress)) <= 5
    assert event_ids(fact) == []


def test_s6_row6_scope_bogus_is_rejected(synthetic_vault: Path) -> None:
    """Contract section 6, row 6 -- "rejected, ``invalid_scope``"."""
    outcome = search_json(synthetic_vault, "--scope", "bogus")

    assert outcome.returncode != 0
    assert "invalid_scope" in (outcome.stdout + outcome.stderr)


def test_s6_row7_accounting_sums_up_and_a_tampered_count_is_rejected() -> None:
    """Contract section 6, row 7 -- "memory + event counts sum to considered; tampered count -> ``searchable_accounting_mismatch``"."""
    searchable = require_module("memfw.searchable")

    assert (
        searchable.verify_searchable_accounting(
            memory_documents=5,
            change_event_documents=3,
            vault_documents_considered=8,
        )
        == {
            "memory_documents": 5,
            "change_event_documents": 3,
            "vault_documents_considered": 8,
        }
    )
    with pytest.raises(searchable.SearchableAccountingError):
        searchable.verify_searchable_accounting(
            memory_documents=5,
            change_event_documents=3,
            vault_documents_considered=9,
        )


@pytest.mark.xfail(
    strict=False,
    reason=(
        f"{CONTRACT} section 6 row 2: scope=events 应当只回 2 个事件，私密那条按既有"
        "隐私规则扣留。compat_fts 策略不套用 clearance，实测私密那条也被返回；"
        "对照实验：私密但非变更事件的普通记忆同样被返回，说明这条路径本来就不套隐私，"
        "不是变更事件功能弄坏的。strict 策略下契约是满足的（见 test_s6_row2）。"
        " -- 产品缺陷候选/规范缺口。"
    ),
)
def test_s6_row2_compat_policy_also_withholds_the_private_change_event(
    synthetic_vault: Path,
) -> None:
    """Contract section 6, row 2 -- the same clause on the compatibility policy."""
    payload = search_json(synthetic_vault, "--scope", "events").json

    assert set(result_ids(payload)) == set(EVENT_IDS)


# ---------------------------------------------------------------------------
# Section 2/3 -- the "key present but null or empty" fields, one per field
# ---------------------------------------------------------------------------


def test_s2_result_row_keeps_valid_from_null(synthetic_vault: Path) -> None:
    """Contract section 2 -- a result row keeps ``valid_from`` as a null key."""
    row = search_json(synthetic_vault).json["results"][0]

    assert "valid_from" in row
    assert row["valid_from"] is None


def test_s2_result_row_keeps_valid_to_null(synthetic_vault: Path) -> None:
    """Contract section 2 -- a result row keeps ``valid_to`` as a null key."""
    row = search_json(synthetic_vault).json["results"][0]

    assert "valid_to" in row
    assert row["valid_to"] is None


def test_s2_result_row_keeps_superseded_by_null(synthetic_vault: Path) -> None:
    """Contract section 2 -- a result row keeps ``superseded_by`` as a null key."""
    row = search_json(synthetic_vault).json["results"][0]

    assert "superseded_by" in row
    assert row["superseded_by"] is None


def test_s2_result_row_keeps_type_null(synthetic_vault: Path) -> None:
    """Contract section 2 -- a result row keeps ``type`` as a null key."""
    row = search_json(synthetic_vault).json["results"][0]

    assert "type" in row
    assert row["type"] is None


def test_s2_result_row_keeps_epistemic_null(synthetic_vault: Path) -> None:
    """Contract section 2 -- a result row keeps ``epistemic`` as a null key."""
    row = search_json(synthetic_vault).json["results"][0]

    assert "epistemic" in row
    assert row["epistemic"] is None


def test_s4_retrieval_health_keeps_an_empty_reasons_list(synthetic_vault: Path) -> None:
    """Contract section 4 -- the health report keeps ``reasons`` as an empty list when nothing degraded."""
    health = search_json(synthetic_vault).json["retrieval_health"]

    assert "reasons" in health
    assert health["reasons"] == []
    assert health["mode"] == "full"
    assert health["confidence"] == "high"

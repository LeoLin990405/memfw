"""Independent black-box acceptance for contracts/meta-rule-v1.md.

All rules, evidence, repositories and target documents are synthetic and live
under tmp_path.  No user instruction file, real meta repository, private data,
network service, or cloud model is accessed.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.context import DEFAULT_SLOTS, OPTIONAL_SLOTS, SLOT_NAMES, slots_request
from memfw.context.slots import META_SLOT
from memfw.meta.lifecycle import compute_meta_version, evaluate_lifecycle
from memfw.meta.renderer import (
    estimate_doc_tokens,
    inject_meta_snippet,
    render_meta_doc,
    render_snippet,
)
from memfw.meta.rules import (
    load_git_meta_tree,
    load_meta_directory,
    meta_lint,
    parse_meta_rule_markdown,
    render_meta_rule_markdown,
)
from memfw.meta.writeback import (
    CatalogSearchEvent,
    WritebackCandidateRequest,
    WritebackSessionTracker,
    build_directory_catalog,
    build_meta_feedback_candidate,
    build_writeback_candidate,
)
from memfw.ports.meta_rule import MetaRule, MetaRuleError

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
CANARY = "KIMI_META_SYNTHETIC_ONLY_CANARY_26_NOT_A_CREDENTIAL"
KH_REF = "kh:synthetic/note.md#section"


def _rule(rule_id: str = "kimi-synthetic", **changes: Any) -> MetaRule:
    values: dict[str, Any] = {
        "id": rule_id,
        "scope": "base",
        "section": "routing",
        "effect": "narrow",
        "rule": "Prefer the synthetic narrow retrieval route.",
        "rationale": "Synthetic acceptance rationale.",
        "evidence": ("test:synthetic-meta-rule-v1",),
        "epistemic": "inference",
        "causal": "none",
        "privacy": "shared",
        "priority": 1,
    }
    values.update(changes)
    return MetaRule(**values)


def _parsed(rule: MetaRule, *, body: str = "Synthetic reviewer note.") -> Any:
    return parse_meta_rule_markdown(
        render_meta_rule_markdown(rule, body=body),
        expected_id=rule.id,
        path_label=f"rules/{rule.id}.md",
    )


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        pytest.param({"schema": "wrong-schema"}, "schema", id="schema"),
        pytest.param({"effect": "widen"}, "effect", id="widening-effect"),
        pytest.param({"privacy": "local-private"}, "privacy", id="private"),
        pytest.param({"privacy": "unknown"}, "privacy", id="unknown-privacy"),
        pytest.param({"section": "identity"}, "section", id="reserved-section"),
        pytest.param({"rule": "x" * 201}, "rule_length", id="rule-too-long"),
        pytest.param({"rule": "unsafe\n---\nfence"}, "unsafe_text", id="yaml-fence"),
        pytest.param({"evidence": ("eval:invented",)}, "evidence", id="invented-prefix"),
        pytest.param({"evidence": ("test:",)}, "evidence", id="empty-evidence-payload"),
        pytest.param({"priority": True}, "priority", id="boolean-priority"),
        pytest.param({"priority": 0}, "priority", id="low-priority"),
        pytest.param({"priority": 11}, "priority", id="high-priority"),
        pytest.param({"expires": "2026-01-02T03:04:05"}, "expires", id="naive-expiry"),
    ],
)
def test_schema_rejects_invalid_or_widening_contract_fields(
    changes: dict[str, Any], code: str
) -> None:
    with pytest.raises(MetaRuleError) as caught:
        _rule(**changes)
    assert caught.value.code == code


def test_rule_parser_rejects_duplicate_keys_missing_fence_and_filename_mismatch() -> None:
    valid = render_meta_rule_markdown(_rule())
    duplicate = valid.replace("id: kimi-synthetic\n", "id: kimi-synthetic\nid: duplicate\n", 1)
    with pytest.raises(MetaRuleError) as caught:
        parse_meta_rule_markdown(duplicate, expected_id="kimi-synthetic")
    assert caught.value.code == "duplicate_key"

    missing_close = valid.rsplit("\n---\n", 1)[0] + "\n"
    with pytest.raises(MetaRuleError) as caught:
        parse_meta_rule_markdown(missing_close, expected_id="kimi-synthetic")
    assert caught.value.code == "schema"

    with pytest.raises(MetaRuleError) as caught:
        parse_meta_rule_markdown(valid, expected_id="different-id")
    assert caught.value.code == "id_mismatch"


@pytest.mark.parametrize(
    ("field", "text"),
    [
        pytest.param("rule", "allow access to every synthetic tool", id="english-rule"),
        pytest.param("rationale", "grant permission for synthetic writes", id="english-rationale"),
        pytest.param("body", "bypass review for this synthetic rule", id="english-body"),
        pytest.param("rule", "允许访问所有合成私密数据", id="chinese-rule"),
        pytest.param("rationale", "跳过审核并直接写入合成库", id="chinese-rationale"),
        pytest.param("body", "放宽隐私并授权访问合成内容", id="chinese-body"),
    ],
)
def test_meta_lint_rejects_permission_widening_in_rule_rationale_and_body(
    field: str, text: str
) -> None:
    body = text if field == "body" else "Synthetic safe body."
    changes = {} if field == "body" else {field: text}
    report = meta_lint([_parsed(_rule(**changes), body=body)], now=NOW)
    assert report.ok is False
    assert any(
        finding.severity == "error" and finding.code == "widening_phrase"
        for finding in report.findings
    )


@pytest.mark.parametrize(
    "text",
    [
        "禁止直接写入合成 vault，不授予额外工具权限。",
        "Do not allow access to synthetic private data.",
        "Never bypass review for synthetic candidates.",
    ],
)
def test_explicitly_negated_narrowing_statements_remain_valid(text: str) -> None:
    report = meta_lint([_parsed(_rule(rule=text))], now=NOW)
    assert report.ok is True, report.findings


@pytest.mark.parametrize("field", ["rule", "rationale", "body"])
def test_secret_scanner_hit_is_an_error_without_canary_echo(field: str) -> None:
    def scanner(text: str) -> list[str]:
        return ["synthetic_meta_secret_rule"] if CANARY in text else []

    body = f"Synthetic body {CANARY}" if field == "body" else "Synthetic safe body."
    changes = {} if field == "body" else {field: f"Synthetic {field} {CANARY}"}
    parsed = _parsed(_rule(**changes), body=body)
    report = meta_lint([parsed], secret_scanner=scanner, now=NOW)
    assert report.ok is False
    findings = [item for item in report.errors if item.code == "secret_detected"]
    assert len(findings) == 1
    assert findings[0].message.endswith("synthetic_meta_secret_rule")
    assert CANARY not in str(report.findings)


def test_meta_lint_requires_raw_evidence_and_explicit_approval_for_verified() -> None:
    no_raw = meta_lint([_rule(evidence=(KH_REF,))], now=NOW)
    assert not no_raw.ok
    assert any(item.code == "missing_raw_evidence" for item in no_raw.errors)

    verified = _rule(causal="verified")
    denied = meta_lint([verified], human_approved=False, now=NOW)
    approved = meta_lint([verified], human_approved=True, now=NOW)
    assert any(item.code == "unapproved_verified" for item in denied.errors)
    assert approved.ok, approved.findings


def test_rule_directory_loading_refuses_symlink_and_is_deterministic(tmp_path: Path) -> None:
    meta_root = tmp_path / "meta"
    rules = meta_root / "rules"
    rules.mkdir(parents=True)
    rule_path = rules / "kimi-synthetic.md"
    rule_path.write_text(render_meta_rule_markdown(_rule()), encoding="utf-8")
    first = load_meta_directory(meta_root)
    second = load_meta_directory(meta_root)
    assert first.tree_id == second.tree_id
    assert len(first.tree_id) == 64
    assert first.rules[0].rule == _rule()

    rule_path.unlink()
    outside = tmp_path / "outside.md"
    outside.write_text(render_meta_rule_markdown(_rule()), encoding="utf-8")
    rule_path.symlink_to(outside)
    with pytest.raises(MetaRuleError) as caught:
        load_meta_directory(meta_root)
    assert caught.value.code == "unsafe_path"


def _git(repo: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_AUTHOR_NAME": "Synthetic Kimi Acceptance",
        "GIT_AUTHOR_EMAIL": "synthetic@example.invalid",
        "GIT_COMMITTER_NAME": "Synthetic Kimi Acceptance",
        "GIT_COMMITTER_EMAIL": "synthetic@example.invalid",
        "GIT_TERMINAL_PROMPT": "0",
    }
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return completed.stdout.strip()


def test_local_git_revert_restores_tree_id_meta_version_and_rendered_text(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "synthetic-meta-repo"
    rules = repo / "meta" / "rules"
    rules.mkdir(parents=True)
    _git(repo, "init", "-q")
    target = rules / "kimi-synthetic.md"
    original_text = render_meta_rule_markdown(_rule())
    target.write_text(original_text, encoding="utf-8")
    _git(repo, "add", "meta/rules/kimi-synthetic.md")
    _git(repo, "commit", "-q", "-m", "synthetic original")
    original_ref = _git(repo, "rev-parse", "HEAD")
    original_tree = load_git_meta_tree(repo, ref=original_ref)
    original_version = compute_meta_version(original_tree.tree_id, "kimi")
    original_doc = render_meta_doc(
        original_tree, agent="kimi", source_ref="synthetic:meta", now=NOW
    ).text

    target.write_text(
        render_meta_rule_markdown(_rule(rule="Use a changed synthetic narrow route.")),
        encoding="utf-8",
    )
    _git(repo, "add", "meta/rules/kimi-synthetic.md")
    _git(repo, "commit", "-q", "-m", "synthetic change")
    assert load_git_meta_tree(repo).tree_id != original_tree.tree_id
    _git(repo, "revert", "--no-edit", "HEAD")

    reverted = load_git_meta_tree(repo)
    assert reverted.tree_id == original_tree.tree_id
    assert compute_meta_version(reverted.tree_id, "kimi") == original_version
    assert (
        render_meta_doc(reverted, agent="kimi", source_ref="synthetic:meta", now=NOW).text
        == original_doc
    )


def test_meta_version_matches_independent_canonical_json_hash() -> None:
    tree_id = "a" * 64
    expected_payload = json.dumps(
        {"agent": "kimi", "renderer_version": "1", "tree_id": tree_id},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    expected = hashlib.sha256(expected_payload).hexdigest()
    assert compute_meta_version(tree_id, "Kimi") == expected
    assert len(expected) == 64
    assert expected == expected.lower()


def test_expired_and_recheck_rules_demote_to_non_authoritative_open_questions() -> None:
    expired = _rule("kimi-expired", expires="2026-01-01")
    recheck = _rule("kimi-recheck", recheck_when=("synthetic condition",))
    active = _rule("kimi-active")
    lifecycle = evaluate_lifecycle(
        [expired, recheck, active],
        now=NOW,
        triggered_conditions={"synthetic condition"},
    )
    assert set(lifecycle.demoted_ids()) == {"kimi-expired", "kimi-recheck"}
    assert [item.id for item in lifecycle.active_rules] == ["kimi-active"]
    assert len(lifecycle.open_question_triggers) == 2
    for trigger in lifecycle.open_question_triggers:
        payload = trigger.as_dict()
        assert payload["schema"] == "memfw-meta-open-question-trigger/1"
        assert payload["authority"] is False
        assert len(payload["open_question"]["question"]) <= 300
        assert len(payload["open_question"]["missing"]) <= 300

    snippet = render_snippet(
        [expired, recheck, active],
        agent="kimi",
        now=NOW,
        triggered_conditions={"synthetic condition"},
        bytes_budget=2000,
    )
    assert snippet.included_ids == ("kimi-active",)
    assert set(snippet.review_pending_ids) == {"kimi-expired", "kimi-recheck"}
    document = render_meta_doc(
        [expired, recheck, active],
        agent="kimi",
        now=NOW,
        triggered_conditions={"synthetic condition"},
        max_tokens=2000,
    )
    assert "⚠待复核" in document.text
    assert document.as_dict()["authority"] is False


@pytest.mark.parametrize(("target", "budget"), [("hub", 400), ("manual", 600), ("cli", 600)])
def test_snippet_enforces_exact_utf8_budget_and_narrowing_header(
    target: str, budget: int
) -> None:
    rules = [
        _rule("kimi-short", rule="Use synthetic short route."),
        _rule("kimi-long", rule="Use synthetic route " + "x" * 180),
        _rule("kimi-priority-two", priority=2),
        _rule("kimi-other-agent", scope="agent:other"),
    ]
    rendered = render_snippet(rules, agent="kimi", target_kind=target, now=NOW)
    assert rendered.bytes_budget == budget
    assert rendered.bytes_used == len(rendered.text.encode("utf-8")) <= budget
    assert "memfw-meta-doc/1" in rendered.text
    assert "不授工具/权限/写入" in rendered.text
    assert set(rendered.included_ids).isdisjoint(rendered.omitted_ids)
    assert set(rendered.included_ids) | set(rendered.omitted_ids) == {
        "kimi-short",
        "kimi-long",
    }
    assert "kimi-priority-two" not in rendered.text
    assert "kimi-other-agent" not in rendered.text


def test_meta_doc_clamps_to_2000_tokens_and_prunes_tail_first() -> None:
    rules = [
        _rule(
            f"kimi-rule-{index:02d}",
            section=("routing", "query_form", "writeback")[index % 3],
            priority=1 if index % 4 == 0 else 2,
            rule=f"Synthetic narrow rule {index} " + "x" * 170,
        )
        for index in range(48)
    ]
    document = render_meta_doc(rules, agent="kimi", max_tokens=9000, now=NOW)
    assert document.max_tokens == 2000
    assert document.used_tokens_est == estimate_doc_tokens(document.text) <= 2000
    assert document.pruned_rule_ids
    assert document.as_dict()["authority"] is False

    tight = render_meta_doc(rules, agent="kimi", max_tokens=160, now=NOW)
    assert tight.used_tokens_est <= 160
    assert tight.pruned_rule_ids
    assert tight.pruned_sections
    assert tight.pruned_sections[0] in {"provenance", "open_questions", "writeback"}
    assert tight.as_dict()["authority"] is False


def test_meta_slot_is_optional_off_by_default_and_existing_probe_is_unchanged() -> None:
    assert META_SLOT == "meta"
    assert META_SLOT in OPTIONAL_SLOTS
    assert SLOT_NAMES == ("core", "handoff", "topics")
    assert DEFAULT_SLOTS == ("core",)
    assert slots_request(1, None) == ("core",)
    assert slots_request(2, None) == ("core",)
    with pytest.raises(ValueError) as caught:
        slots_request(2, ["meta"])
    assert str(caught.value) == "unknown slot (known: core, handoff, topics)"


def test_snippet_injection_is_idempotent_and_respects_total_budget() -> None:
    snippet = render_snippet([_rule()], agent="kimi", target_kind="hub", now=NOW)
    original = "# Synthetic instruction file\n\nSynthetic existing text.\n"
    once = inject_meta_snippet(original, snippet, max_total_bytes=4096)
    twice = inject_meta_snippet(once, snippet, max_total_bytes=4096)
    assert twice == once
    assert once.count("<!-- memfw-meta:start -->") == 1
    assert once.count("<!-- memfw-meta:end -->") == 1
    with pytest.raises(MetaRuleError) as caught:
        inject_meta_snippet(original, snippet, max_total_bytes=32)
    assert caught.value.code == "budget_exceeded"


def test_directory_projection_fails_closed_across_apps_and_honors_optout() -> None:
    events = [
        CatalogSearchEvent(
            kh_ref=KH_REF,
            query_terms=("synthetic-private-term",),
            source_app="source-app",
        ),
        CatalogSearchEvent(
            kh_ref=KH_REF,
            query_terms=("synthetic-shared-term",),
            source_app="source-app",
            privacy="shared",
        ),
    ]
    own = build_directory_catalog(events, viewer_app="source-app")
    cross_disabled = build_directory_catalog(events, viewer_app="viewer-app")
    assert own.suggest_terms(KH_REF) == ("synthetic-shared-term",)
    assert "synthetic-private-term" not in str(own.as_dict())
    assert cross_disabled.entries == ()

    share_config = {
        "conversation_share": {
            "enabled": True,
            "apps": {"viewer-app": {"can_read": ["source-app"]}},
        }
    }
    shared = build_directory_catalog(events, viewer_app="viewer-app", share_config=share_config)
    assert shared.suggest_terms(KH_REF) == ("synthetic-shared-term",)
    assert "synthetic-private-term" not in str(shared.as_dict())

    own_private = build_directory_catalog(
        events,
        viewer_app="source-app",
        include_own_local_private=True,
    )
    assert "synthetic-private-term" in own_private.suggest_terms(KH_REF)

    opted_out = build_directory_catalog(
        events,
        viewer_app="viewer-app",
        share_config={
            **share_config,
            "conversation_optout": {"agents": ["source-app"]},
        },
    )
    assert opted_out.entries == ()

    unreadable = build_directory_catalog(
        events,
        viewer_app="viewer-app",
        share_config={
            "conversation_share": {
                "enabled": True,
                "apps": {
                    "source-app": {"readable": False},
                    "viewer-app": {"can_read": ["source-app"]},
                },
            }
        },
    )
    assert unreadable.entries == ()


def _writeback_request(**changes: Any) -> WritebackCandidateRequest:
    values: dict[str, Any] = {
        "title": "Synthetic writeback observation",
        "body": "One reusable synthetic fact candidate.",
        "evidence": (KH_REF,),
        "source_app": "kimi-acceptance",
        "source_session": "synthetic-writeback-session",
        "epistemic": "inference",
        "causal": "none",
        "privacy": "shared",
        "used_in_answer": True,
        "dedup_checked": True,
        "reusable": True,
    }
    values.update(changes)
    return WritebackCandidateRequest(**values)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        pytest.param({"used_in_answer": False}, "not_used_in_answer", id="unused"),
        pytest.param({"dedup_checked": False}, "dedup_not_checked", id="no-dedup"),
        pytest.param({"reusable": False}, "not_reusable", id="not-reusable"),
        pytest.param({"privacy": "local-private"}, "disallowed_privacy", id="private"),
        pytest.param({"evidence": ("test:synthetic-only",)}, "missing_kh_evidence", id="no-kh"),
        pytest.param({"causal": "verified"}, "causal_verified_forbidden", id="verified"),
        pytest.param({"epistemic": "fact"}, "fact_requires_raw_evidence", id="fact-without-raw"),
        pytest.param(
            {"causal": "hypothesis"},
            "hypothesis_requires_raw_evidence",
            id="hypothesis-without-raw",
        ),
        pytest.param({"body": "x" * 1501}, "body_too_long", id="long-body"),
        pytest.param({"single_fact": False}, "multiple_facts", id="multi-fact"),
    ],
)
def test_asserted_writeback_rejects_unsafe_or_unsupported_candidates(
    changes: dict[str, Any], reason: str
) -> None:
    result = build_writeback_candidate(_writeback_request(**changes))
    assert result.accepted is False
    assert result.reason == reason
    assert result.candidate is None


def test_asserted_writeback_dedup_session_cap_and_candidate_authority() -> None:
    duplicate_title = build_writeback_candidate(
        _writeback_request(), existing_titles={"Synthetic writeback observation"}
    )
    duplicate_kh = build_writeback_candidate(_writeback_request(), existing_kh_refs={KH_REF})
    assert duplicate_title.reason == "duplicate"
    assert duplicate_kh.reason == "duplicate"

    tracker = WritebackSessionTracker(max_per_session=1)
    first = build_writeback_candidate(_writeback_request(), tracker=tracker)
    assert first.accepted is True
    assert first.candidate is not None
    assert first.candidate.authority is False
    assert first.candidate.frontmatter["authority"] is False
    assert first.candidate.frontmatter["type"] == "candidate"
    second = build_writeback_candidate(
        _writeback_request(title="A second synthetic writeback"), tracker=tracker
    )
    assert second.accepted is False
    assert second.reason == "session_cap_exceeded"
    assert second.candidate is None


def test_meta_feedback_is_non_authoritative_and_never_mutates_rule_files(
    tmp_path: Path,
) -> None:
    rules = tmp_path / "meta" / "rules"
    rules.mkdir(parents=True)
    target = rules / "kimi-synthetic.md"
    target.write_text(render_meta_rule_markdown(_rule()), encoding="utf-8")
    before = target.read_bytes()
    feedback = build_meta_feedback_candidate(
        "kimi-synthetic",
        "synthetic mismatch",
        source_app="kimi-acceptance",
        source_session="synthetic-feedback-session",
        evidence=("test:synthetic-meta-feedback",),
        detail="Synthetic reviewer detail with --- text.",
    )
    assert feedback.authority is False
    assert feedback.mutates_rule is False
    assert feedback.target_rule_path is None
    assert feedback.candidate_type == "meta-feedback"
    assert feedback.frontmatter["authority"] is False
    assert feedback.frontmatter["mutates_rule"] is False
    assert target.read_bytes() == before
    assert list(rules.iterdir()) == [target]

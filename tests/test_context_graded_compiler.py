"""Tests for Stream 2: Graded Detail Context Compiler & Prompt-Cache Ordering."""

from __future__ import annotations

from pathlib import Path

from memfw.context.compiler import (
    CompilableItem,
    build_focused_excerpt,
    build_pointer_line,
    compile_graded_context,
)
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway


def _long_body(topic: str, keyword: str) -> str:
    return "\n\n".join(
        [
            f"Paragraph 0 intro about {topic} background context and setup details.",
            f"Paragraph 1 precedes the critical rule for {topic}.",
            f"Paragraph 2 contains the exact decision keyword {keyword} and SLA=99.95%.",
            f"Paragraph 3 explains rollback procedures after {topic} rollout.",
            f"Paragraph 4 legacy appendix notes unrelated to the immediate query for {topic}.",
        ]
    )


def test_cache_friendly_order_and_stable_prefix_fingerprint() -> None:
    base_items = [
        CompilableItem("chg-1", "Recent change", "Deployed canary 10%", "changes", 1, 0.99),
        CompilableItem("conv-1", "Latest chat", "Discussed rollback", "conversations", 1, 0.95),
        CompilableItem("note-1", "Design note", "Caching draft", "notes", 1, 0.80),
        CompilableItem("wiki-1", "Wiki overview", "Architecture summary", "wiki", 2, 0.70),
        CompilableItem("mem-1", "Core memory", "Primary database is SQLite WAL", "memory", 3, 0.85),
        CompilableItem("anc-1", "System anchor", "Never bypass privacy checks", "anchor", 1, 0.60),
    ]
    pack_a = compile_graded_context(
        base_items,
        budget_tokens=2000,
        graded_detail=True,
        cache_friendly_order=True,
        full_slots=10,
    )
    assert pack_a.order_policy == "cache_friendly"
    assert [it.source_kind for it in pack_a.items] == [
        "anchor",
        "memory",
        "wiki",
        "notes",
        "conversations",
        "changes",
    ]

    # Mutate volatile tail (conversations & changes): stable prefix fingerprint must stay identical!
    mutated_items = [
        *[it for it in base_items if it.source_kind not in {"conversations", "changes"}],
        CompilableItem("conv-2", "Newer chat", "Another turn happened", "conversations", 1, 0.98),
        CompilableItem("chg-2", "Newer deploy", "Promoted to 100%", "changes", 2, 0.99),
    ]
    pack_b = compile_graded_context(
        mutated_items,
        budget_tokens=2000,
        graded_detail=True,
        cache_friendly_order=True,
        full_slots=10,
    )
    assert pack_b.prefix_fingerprint == pack_a.prefix_fingerprint


def test_graded_detail_three_tiers_and_budget_enforcement() -> None:
    items = [
        CompilableItem(
            id=f"mem-{i:02d}",
            title=f"Decision {i}",
            text=_long_body(f"service-{i}", f"alpha_token_{i}"),
            source_kind="memory",
            version=i + 1,
            relevance=1.0 - i * 0.1,
        )
        for i in range(7)
    ]

    graded = compile_graded_context(
        items,
        budget_tokens=500,
        query="alpha_token_2 alpha_token_3",
        graded_detail=True,
        cache_friendly_order=True,
        full_slots=2,
        excerpt_slots=3,
    )
    assert graded.total_tokens_est <= 500
    assert graded.tier_counts["full"] == 2
    assert graded.tier_counts["excerpt"] == 3
    assert graded.tier_counts["pointer"] == 2
    assert len(graded.items) == 7
    assert graded.dropped_ids == ()

    # Mid excerpt focuses on query keyword paragraph (+-1 neighbor) and drops Paragraph 4 appendix
    by_id = {it.id: it for it in graded.items}
    assert "alpha_token_2" in by_id["mem-02"].text
    assert "Paragraph 4" not in by_id["mem-02"].text
    assert by_id["mem-05"].detail_tier == "pointer"
    assert by_id["mem-05"].text.startswith("mem-05@v6:")


def test_focused_excerpt_supports_cjk_queries() -> None:
    body = "\n\n".join(
        [
            "第一段介绍整体背景与历史沿革。",
            "第二段说明前置检查与依赖条件。",
            "第三段给出核心结论：双路冗余切换阈值固定为五秒。",
            "第四段列出监控告警与演练记录。",
            "第五段是无关的历史附录信息。",
        ]
    )
    excerpt = build_focused_excerpt(body, "双路冗余切换阈值", max_chars=260)
    assert "双路冗余切换阈值" in excerpt
    assert "第五段" not in excerpt


def test_explicit_supersession_and_topic_staleness_annotation() -> None:
    items = [
        CompilableItem(
            id="policy-v2",
            title="Refund policy v2",
            text="Refunds require unused status within 7 days.",
            source_kind="anchor",
            version=2,
            relevance=0.95,
            topic_key="refund-policy",
            updated_at="2026-12-20T00:00:00Z",
        ),
        CompilableItem(
            id="policy-v1",
            title="Refund policy v1",
            text="Unconditional refunds within 30 days.",
            source_kind="memory",
            version=1,
            relevance=0.80,
            topic_key="refund-policy",
            updated_at="2026-01-01T00:00:00Z",
        ),
        CompilableItem(
            id="draft-old",
            title="Legacy draft",
            text="Draft superseded explicitly.",
            source_kind="notes",
            version=1,
            relevance=0.70,
            superseded_by="policy-v2",
        ),
    ]
    pack = compile_graded_context(items, budget_tokens=1000, graded_detail=True)
    by_id = {it.id: it for it in pack.items}

    assert by_id["policy-v2"].cite == "c1"
    assert by_id["policy-v2"].newer_source is None
    assert by_id["policy-v2"].stale is False

    assert by_id["policy-v1"].newer_source == "older than [c1]"
    assert by_id["policy-v1"].stale is True
    assert by_id["draft-old"].newer_source == "older than [c1]"
    assert by_id["draft-old"].stale is True
    assert pack.stale_annotations == {
        "policy-v1": "older than [c1]",
        "draft-old": "older than [c1]",
    }


def test_pointer_line_compacts_multiline_text() -> None:
    item = CompilableItem("m-1", "Auth Rule", "Line one\nLine two", "memory", 4)
    line = build_pointer_line(item)
    assert "\n" not in line
    assert line.startswith("m-1@v4: Auth Rule — Line one")


def test_memory_context_opt_in_keeps_default_unchanged(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add(
        "Anchor rule",
        _long_body("anchor", "policy_x"),
        memory_id="anc-001",
        layer=Layer.ANCHOR,
        privacy="public",
    )
    repo.add(
        "Procedural playbook",
        _long_body("proc", "playbook_y"),
        memory_id="proc-001",
        memory_type="procedural",
        privacy="public",
    )

    gw = Gateway(repo.root)
    baseline = gw.context(limit_tokens=400, v=2, slots=["core"])
    assert "compiled_context" not in baseline

    compiled_reply = gw.context(
        limit_tokens=400,
        v=2,
        slots=["core"],
        query="policy_x",
        graded_detail=True,
        cache_friendly_order=True,
    )
    assert "compiled_context" in compiled_reply
    compiled = compiled_reply["compiled_context"]
    assert compiled["order_policy"] == "cache_friendly"
    assert compiled["graded_detail"] is True
    assert compiled["total_tokens_est"] <= 400
    assert [it["id"] for it in compiled["items"]] == ["anc-001", "proc-001"]
    assert compiled["prefix_fingerprint"].startswith("sha256:")

"""rev36 A: additive knowledge relations, cited-by, lint and independent cards.

All vaults, notes and cards in this file are synthetic. No test rebuilds an
index through the read-only cited-by API or edits an existing acceptance file.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.core.repository import Repository
from memfw.edges import collect_edges, vault_store
from memfw.mcp.server import Gateway
from memfw.notes import NotesIndex
from memfw.ontology.relations import TABLE_VERSION, builtin_relation_table
from memfw.ports import EdgeScope
from memfw.runtime import build_runtime
from memfw.runtime.graph import GraphError, rebuild_edge_projection
from memfw.runtime.search import memory_search

PUBLIC = frozenset({"public"})


@pytest.fixture(autouse=True)
def _home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MEMFW_KNOWLEDGE_LINKS", raising=False)
    monkeypatch.delenv("MEMFW_KNOWLEDGE_CARDS", raising=False)


def _vault(tmp_path: Path) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    return repository


def _add(repository: Repository, memory_id: str, body: str = "body", **fields: Any) -> None:
    fields.setdefault("privacy", "public")
    repository.add(memory_id, body, memory_id=memory_id, **fields)


def _rewrite(repository: Repository, memory_id: str, **front: Any) -> None:
    path = repository.memories_dir / f"{memory_id}.md"
    text = path.read_text(encoding="utf-8")
    _, head, body = text.split("---\n", 2)
    meta = yaml.safe_load(head)
    meta.update(front)
    path.write_text("---\n" + yaml.safe_dump(meta, sort_keys=False) + "---\n" + body, "utf-8")


def test_relations_v2_adds_only_the_contract_directions() -> None:
    table = builtin_relation_table()
    assert TABLE_VERSION == table.version == 2
    expected = {
        "about": (("memory", "concept", "note"), ("concept",)),
        "promoted_from": (("memory",), ("note",)),
        "answered_by": (("memory",), ("note", "card")),
        "explains": (("memory",), ("memory", "note")),
        "resolved_by": (("memory",), ("memory",)),
    }
    for name, (sources, targets) in expected.items():
        relation = table.get(name)
        assert relation is not None, name
        assert relation.sources == sources
        assert relation.targets == targets
        assert relation.filter_privacy and relation.filter_tenant
    assert table.get("resolved_by").inverse is None


def test_k3_collects_new_memory_relation_fields(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    _add(repository, "m-target")
    _add(repository, "m-link")
    _rewrite(
        repository,
        "m-link",
        promoted_from=["kh:notes/source.md"],
        answered_by=["kh:notes/answer.md#Answer"],
        explains=["m-target", "kh:notes/explained.md"],
    )
    keys = {(edge.relation, edge.source, edge.target) for edge in collect_edges(repository)}
    assert {
        ("promoted_from", "m-link", "kh:notes/source.md"),
        ("answered_by", "m-link", "kh:notes/answer.md#Answer"),
        ("explains", "m-link", "m-target"),
        ("explains", "m-link", "kh:notes/explained.md"),
    } <= keys


def test_k3_card_edges_survive_sqlite_and_do_not_collapse_kinds(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    _add(repository, "m-link")
    _rewrite(
        repository,
        "m-link",
        answered_by=["card:card-1", "card:m-link"],
        explains=["m-link"],
    )
    collected = collect_edges(repository)
    card_edges = [edge for edge in collected if edge.relation == "answered_by"]
    assert {(edge.target, edge.target_kind) for edge in card_edges} == {
        ("card:card-1", "card"),
        ("card:m-link", "card"),
    }
    # A memory/card name collision is not a self-loop; a real memory self-loop is.
    assert not any(edge.relation == "explains" and edge.target == "m-link" for edge in collected)

    rebuild_edge_projection(repository)
    stored = vault_store(repository).query(
        EdgeScope("", PUBLIC),
        node="m-link",
        direction="out",
        relations=("answered_by",),
        limit=10,
    )
    assert {(edge.target, edge.target_kind) for edge in stored} == {
        ("card:card-1", "card"),
        ("card:m-link", "card"),
    }

    from memfw.edges import _Builder

    builder = _Builder(repository, builtin_relation_table())
    memory = ("same", "memory", "", "public")
    card = ("same", "card", None, None)
    builder.add("answered_by", memory, card, "answered_by")
    assert ("answered_by", "same", "same") in builder.edges
    builder.add("explains", memory, memory, "explains")
    assert ("explains", "same", "same") not in builder.edges


def _cited_vault(tmp_path: Path) -> Repository:
    repository = _vault(tmp_path)
    _add(repository, "m-public", evidence=["kh:ops/note.md", "kh:ops/note.md#Answer"])
    _add(repository, "m-document", evidence=["kh:ops/note.md"])
    _add(repository, "m-private", evidence=["kh:ops/note.md"], privacy="local-private")
    _add(repository, "m-private-2", evidence=["kh:ops/note.md"], privacy="local-private")
    _add(repository, "m-other", evidence=["kh:ops/note.md"], tenant="other")
    _add(repository, "m-source", evidence=["kh:ops/note.md"], source="ops")
    rebuild_edge_projection(repository)
    return repository


def test_memory_cited_by_is_canonical_exact_filtered_and_read_only(tmp_path: Path) -> None:
    from memfw.runtime.graph import memory_cited_by

    repository = _cited_vault(tmp_path)
    before_events = [event.event_hash for event in repository.events()]
    before_projection = rebuild_edge_projection(repository)["version"]
    result = memory_cited_by(
        repository,
        "kh:ops/My note.md",
        tenant="",
        clearance=PUBLIC,
        allowed_sources=("manual",),
    )
    assert result == {"kh": "kh:ops/My%20note.md", "memory_ids": [], "truncated": False}

    result = memory_cited_by(
        repository,
        "kh:ops/note.md",
        tenant="",
        clearance=PUBLIC,
        allowed_sources=("manual",),
    )
    assert result == {
        "kh": "kh:ops/note.md",
        "memory_ids": ["m-document", "m-public"],
        "truncated": False,
    }
    section = memory_cited_by(repository, "kh:ops/note.md#Answer", clearance=PUBLIC)
    assert section["memory_ids"] == ["m-public"]
    assert [event.event_hash for event in repository.events()] == before_events
    assert rebuild_edge_projection(repository)["version"] == before_projection


def test_memory_cited_by_preserves_truncation_and_never_rebuilds(tmp_path: Path) -> None:
    from memfw.runtime.graph import memory_cited_by

    repository = _cited_vault(tmp_path)
    page = memory_cited_by(repository, "kh:ops/note.md", clearance={"local-private"}, limit=1)
    assert page["memory_ids"] == ["m-private"]
    assert page["truncated"] is True

    repository = _vault(tmp_path / "unbuilt")
    _add(repository, "m-one", evidence=["kh:ops/note.md"])
    before = [event.event_hash for event in repository.events()]
    with pytest.raises(GraphError, match="projection missing"):
        memory_cited_by(repository, "kh:ops/note.md")
    assert [event.event_hash for event in repository.events()] == before


def test_graph_cited_by_cli_uses_the_public_read_api(tmp_path: Path) -> None:
    repository = _cited_vault(tmp_path)
    result = CliRunner().invoke(
        cli_app,
        [
            "graph",
            "cited-by",
            "kh:ops/note.md",
            "--root",
            str(repository.root),
            "--clearance",
            "public",
            "--source",
            "manual",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["memory_ids"] == ["m-document", "m-public"]


def test_lint_reports_stable_kh_reasons_without_fsck_or_events(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    _add(repository, "m-links")
    _rewrite(
        repository,
        "m-links",
        evidence=["kh:../outside.md", "kh:missing.md", "kh:present.md"],
    )
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "present.md").write_text("# Present\nvisible\n", encoding="utf-8")
    database = tmp_path / "notes.sqlite3"
    NotesIndex(database).index(notes)
    config = repository.config_path
    config.write_text(
        config.read_text(encoding="utf-8")
        + f"runtime:\n  recall:\n    notes:\n      root: {json.dumps(str(notes))}\n"
        + f"      index: {json.dumps(str(database))}\n",
        encoding="utf-8",
    )
    before = [event.event_hash for event in repository.events()]
    memory_bytes = (repository.memories_dir / "m-links.md").read_bytes()
    result = CliRunner().invoke(cli_app, ["lint", "--root", str(repository.root)])
    assert result.exit_code == 0, result.output
    issues = json.loads(result.output)["issues"]
    assert [(item["reason"], item["memory_id"], item["kh"]) for item in issues] == [
        ("malformed_kh", "m-links", "kh:../outside.md"),
        ("missing_note", "m-links", "kh:missing.md"),
    ]
    assert [event.event_hash for event in repository.events()] == before
    assert (repository.memories_dir / "m-links.md").read_bytes() == memory_bytes


def test_lint_rejects_symlink_missing_heading_and_stale_note_index(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    _add(repository, "m-link")
    _rewrite(
        repository,
        "m-link",
        evidence=[
            "kh:link.md",
            "kh:present.md#Missing",
            "kh:present.md#Present",
            "kh:stale.md#Stale",
        ],
    )
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "present.md").write_text("# Present\nvisible\n", encoding="utf-8")
    (notes / "stale.md").write_text("# Stale\nold\n", encoding="utf-8")
    (notes / "link.md").symlink_to(notes / "present.md")
    database = tmp_path / "notes.sqlite3"
    NotesIndex(database).index(notes)
    (notes / "stale.md").write_text("# Stale\nedited after indexing\n", encoding="utf-8")
    config = repository.config_path
    config.write_text(
        config.read_text(encoding="utf-8")
        + f"runtime:\n  recall:\n    notes:\n      root: {json.dumps(str(notes))}\n"
        + f"      index: {json.dumps(str(database))}\n",
        encoding="utf-8",
    )
    before = [event.event_hash for event in repository.events()]
    result = CliRunner().invoke(cli_app, ["lint", "--root", str(repository.root)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["issues"] == [
        {"reason": "missing_note", "memory_id": "m-link", "kh": "kh:link.md"},
        {
            "reason": "missing_note",
            "memory_id": "m-link",
            "kh": "kh:present.md#Missing",
        },
        {"reason": "missing_note", "memory_id": "m-link", "kh": "kh:stale.md#Stale"},
    ]
    assert [event.event_hash for event in repository.events()] == before


def test_lint_reports_missing_note_root_explicitly(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    _add(repository, "m-link", evidence=["kh:missing.md"])
    result = CliRunner().invoke(cli_app, ["lint", "--root", str(repository.root)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["issues"] == [
        {"reason": "note_root_unconfigured", "memory_id": "m-link", "kh": "kh:missing.md"}
    ]


def test_lint_covers_new_note_relations_without_duplicating_evidence(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    _add(repository, "m-link", evidence=["kh:missing.md"])
    _rewrite(
        repository,
        "m-link",
        promoted_from=["kh:promoted.md"],
        answered_by=["kh:answered.md"],
        explains=["kh:explained.md"],
    )
    result = CliRunner().invoke(cli_app, ["lint", "--root", str(repository.root)])
    assert result.exit_code == 0, result.output
    issues = json.loads(result.output)["issues"]
    assert [item["kh"] for item in issues] == [
        "kh:answered.md",
        "kh:missing.md",
        "kh:explained.md",
        "kh:promoted.md",
    ]
    assert {item["reason"] for item in issues} == {"note_root_unconfigured"}


def _two_stage_payload() -> dict[str, Any]:
    return {
        "mode": "two_stage",
        "degraded": False,
        "errors": [],
        "results": [],
        "notes": [{"source": "notes", "ref": "kh:ops/note.md"}],
    }


def _search_with_stub(runtime: Any, repository: Repository) -> dict[str, Any]:
    return memory_search(
        runtime,
        repository,
        "synthetic",
        10,
        mode="two_stage",
        source="",
        include_history=False,
        as_of=None,
        rounds=None,
        scope="",
        policy="compat_fts",
        labels=False,
        client_message=lambda text, _root: text,
    )


def test_recall_knowledge_annotations_and_cards_are_default_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memfw.runtime import search as search_module

    repository = _cited_vault(tmp_path)
    monkeypatch.setattr(search_module, "_search_two_stage", lambda *a, **k: _two_stage_payload())
    forbidden = SimpleNamespace(
        search_cards=lambda *a, **k: pytest.fail("default-off card lane ran"),
        card_read=lambda *a, **k: pytest.fail("default-off card read ran"),
    )
    monkeypatch.setitem(sys.modules, "memfw.runtime.cards", forbidden)
    runtime = build_runtime(repository.root, clearance=PUBLIC, allowed_sources=("manual",))
    before = _two_stage_payload()
    assert _search_with_stub(runtime, repository) == before

    monkeypatch.setenv("MEMFW_KNOWLEDGE_LINKS", "1")
    linked = _search_with_stub(runtime, repository)
    assert linked["notes"][0]["cited_by"] == ["m-document", "m-public"]
    assert "cards" not in linked

    monkeypatch.setenv("MEMFW_KNOWLEDGE_CARDS", "1")
    card = {"kind": "card", "card_id": "card-1", "statement": "Synthetic", "source_refs": []}
    monkeypatch.setitem(
        sys.modules,
        "memfw.runtime.cards",
        SimpleNamespace(search_cards=lambda *a, **k: [card], card_read=lambda *a, **k: card),
    )
    both = _search_with_stub(runtime, repository)
    assert both["cards"] == [card]
    assert both["results"] == before["results"]
    assert both["notes"][0]["cited_by"] == ["m-document", "m-public"]


def test_mcp_opt_in_tools_are_absent_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = Gateway("/synthetic/not-opened")
    assert "memory_cited_by" not in {tool["name"] for tool in gateway.tools()}
    assert "card_read" not in {tool["name"] for tool in gateway.tools()}
    assert "memory_cited_by" not in gateway.handlers()
    assert "card_read" not in gateway.handlers()

    monkeypatch.setenv("MEMFW_KNOWLEDGE_LINKS", "1")
    assert "memory_cited_by" in {tool["name"] for tool in gateway.tools()}
    assert "memory_cited_by" in gateway.handlers()
    assert "card_read" not in gateway.handlers()

    monkeypatch.setenv("MEMFW_KNOWLEDGE_CARDS", "1")
    assert "card_read" in {tool["name"] for tool in gateway.tools()}
    assert "card_read" in gateway.handlers()


def test_card_cli_is_read_only_and_uses_the_shared_interface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _vault(tmp_path)
    calls: list[dict[str, Any]] = []
    card = {
        "kind": "card",
        "card_id": "card-1",
        "statement": "Synthetic statement",
        "source_refs": ["m-source"],
    }

    def search_cards(_repository: Repository, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        calls.append({"query": query, **kwargs})
        return [card]

    def card_read(_repository: Repository, card_id: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"card_id": card_id, **kwargs})
        return card

    monkeypatch.setitem(
        sys.modules,
        "memfw.runtime.cards",
        SimpleNamespace(search_cards=search_cards, card_read=card_read),
    )
    before = [event.event_hash for event in repository.events()]
    runner = CliRunner()
    found = runner.invoke(cli_app, ["card-search", "synthetic", "--root", str(repository.root)])
    read = runner.invoke(cli_app, ["card-read", "card-1", "--root", str(repository.root)])
    assert found.exit_code == read.exit_code == 0, (found.output, read.output)
    assert json.loads(found.output)["cards"] == [card]
    assert json.loads(read.output)["card_id"] == "card-1"
    assert calls[0]["query"] == "synthetic"
    assert calls[1]["card_id"] == "card-1"
    assert [event.event_hash for event in repository.events()] == before

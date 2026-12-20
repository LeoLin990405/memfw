"""LLM Wiki: job builder, stage/check/approve, recall provider, CLI, OKF export.

All fixtures are synthetic. Nothing here reads a real transcript or vault.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.okf import export_okf
from memfw.ports.types import RecallBudget
from memfw.wiki import (
    WikiError,
    WikiRecallProvider,
    WikiStore,
    approve,
    build_jobs,
    check,
    factory,
    stage,
)

SECTION = "The orchid greenhouse keeps humidity near seventy percent overnight."
PRIVATE = "SECRET-PRIVATE-MARKER the locksmith code lives in the blue drawer."


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    repo = Repository(root)
    repo.init()
    repo.add(
        "Greenhouse notes",
        f"## Humidity\n\n{SECTION}\n\n## Short\n\ntiny\n",
        memory_id="pub-1",
        privacy="public",
    )
    repo.add("Locksmith", f"## Code\n\n{PRIVATE}\n", memory_id="priv-1", privacy="local-private")
    repo.add("Legacy", f"## Body\n\n{PRIVATE} legacy\n", memory_id="legacy-1")
    repo.add("Odd", f"## Body\n\n{PRIVATE} odd\n", memory_id="odd-1", privacy="public")
    odd = repo.memories_dir / "odd-1.md"
    odd.write_text(odd.read_text().replace("privacy: public", "privacy: bogus"), encoding="utf-8")
    return root


def _budget() -> RecallBudget:
    return RecallBudget(timeout_seconds=1.0, max_candidates=10)


def _approved(vault: Path) -> list[str]:
    plan = build_jobs(vault)
    stage(vault, plan.candidates)
    ids = [c.id for c in plan.candidates]
    assert not check(vault)["failed"]
    return approve(vault, ids)


def test_job_builder_is_fail_closed(vault: Path) -> None:
    plan = build_jobs(vault)
    assert [c.source_id for c in plan.candidates] == ["pub-1"]
    assert plan.candidates[0].text == SECTION
    assert plan.withheld == 3  # local-private, legacy default, unknown
    assert all(PRIVATE not in c.text for c in plan.candidates)


def test_state_machine_and_markdown_authority(vault: Path) -> None:
    plan = build_jobs(vault)
    assert stage(vault, plan.candidates)["staged"] == [plan.candidates[0].id]
    assert stage(vault, plan.candidates)["unchanged"] == [plan.candidates[0].id]
    entry_id = plan.candidates[0].id
    with pytest.raises(WikiError) as refused:
        approve(vault, [entry_id])  # staged, not checked
    assert refused.value.code == "not_checked"
    assert check(vault)["checked"] == {entry_id: []}
    assert approve(vault, [entry_id]) == [entry_id]
    entry = WikiStore(vault).get(entry_id)
    assert entry is not None and entry.status == "approved"
    assert (vault / "wiki" / f"{entry_id}.md").read_text().startswith("---\n")


def test_source_change_blocks_check_and_approve(vault: Path) -> None:
    plan = build_jobs(vault)
    stage(vault, plan.candidates)
    check(vault)
    repo = Repository(vault)
    document = repo.get("pub-1")
    path = repo.memories_dir / "pub-1.md"
    path.write_text(path.read_text().replace(SECTION, SECTION + " Edited."), encoding="utf-8")
    assert document is not None
    with pytest.raises(WikiError) as refused:
        approve(vault, [plan.candidates[0].id])
    assert refused.value.code == "verification_failed"
    report = check(vault, [plan.candidates[0].id])
    assert "source_changed" in report["failed"][plan.candidates[0].id]


def test_privacy_tightening_after_stage_blocks(vault: Path) -> None:
    plan = build_jobs(vault)
    stage(vault, plan.candidates)
    path = Repository(vault).memories_dir / "pub-1.md"
    path.write_text(path.read_text().replace("privacy: public", "privacy: local-private"))
    report = check(vault)
    assert "privacy_not_admitted" in report["failed"][plan.candidates[0].id]


def test_provider_returns_source_refs_and_respects_tenant(vault: Path) -> None:
    _approved(vault)
    provider = WikiRecallProvider(vault)
    hits = provider.search("orchid humidity", limit=5, budget=_budget(), tenant="", as_of=None)
    assert [h.ref for h in hits] == ["pub-1"]
    assert hits[0].provider == "wiki" and hits[0].extra["kind"] == "wiki"
    assert not provider.search("orchid", limit=5, budget=_budget(), tenant="other", as_of=None)
    assert not provider.search("locksmith", limit=5, budget=_budget(), tenant="", as_of=None)


def test_provider_drops_hit_when_source_tightens(vault: Path) -> None:
    _approved(vault)
    path = Repository(vault).memories_dir / "pub-1.md"
    path.write_text(path.read_text().replace("privacy: public", "privacy: local-private"))
    hits = WikiRecallProvider(vault).search(
        "orchid", limit=5, budget=_budget(), tenant="", as_of=None
    )
    assert hits == []


def test_derived_index_can_be_deleted_and_rebuilt(vault: Path) -> None:
    _approved(vault)
    store = WikiStore(vault)
    store.ensure_index()
    store.index_path.unlink()
    provider = factory({"vault": str(vault)})
    assert provider.search("orchid", limit=5, budget=_budget(), tenant="", as_of=None)
    with sqlite3.connect(store.index_path) as db:
        assert db.execute("select count(*) from entries").fetchone() == (1,)


def test_cli_flow_and_okf_include_wiki(vault: Path, tmp_path: Path) -> None:
    runner = CliRunner()
    root = ["--root", str(vault)]
    staged = runner.invoke(app, ["wiki", "stage", *root])
    assert staged.exit_code == 0, staged.output
    payload = json.loads(staged.output)
    assert payload["withheld"] == 3 and len(payload["staged"]) == 1
    entry_id = payload["staged"][0]
    assert runner.invoke(app, ["wiki", "check", *root]).exit_code == 0
    assert runner.invoke(app, ["wiki", "approve", entry_id, *root]).exit_code == 0
    listed = json.loads(runner.invoke(app, ["wiki", "list", *root]).output)
    assert listed == [{"id": entry_id, "status": "approved", "privacy": "public", "failures": []}]
    assert json.loads(runner.invoke(app, ["wiki", "reindex", *root]).output) == {"indexed": 1}

    plain = export_okf(vault, tmp_path / "plain", clearance="public,shared")
    withwiki = export_okf(
        vault, tmp_path / "withwiki", clearance="public,shared", include_wiki=True
    )
    assert withwiki.concepts == plain.concepts + 1
    assert withwiki.valid
    exported = "".join(p.read_text() for p in (tmp_path / "withwiki").rglob("*.md"))
    assert SECTION in exported and "SECRET-PRIVATE-MARKER" not in exported


def test_okf_include_wiki_never_exports_non_releasable_entries(vault: Path, tmp_path: Path) -> None:
    ids = _approved(vault)
    store = WikiStore(vault)
    entry = store.get(ids[0])
    assert entry is not None
    from dataclasses import replace

    store.put(replace(entry, privacy="local-private"))
    result = export_okf(vault, tmp_path / "out", include_wiki=True)
    exported = "".join(p.read_text() for p in (tmp_path / "out").rglob("*.md"))
    assert result.valid and "urn:memfw:wiki:" not in exported


def test_okf_include_wiki_respects_narrow_clearance(vault: Path, tmp_path: Path) -> None:
    shared_text = "Shared wiki excerpt withheld from public-only OKF bundles."
    Repository(vault).add(
        "Shared notes",
        f"## Shared\n\n{shared_text}\n",
        memory_id="shared-1",
        privacy="shared",
    )
    _approved(vault)

    public_only = export_okf(vault, tmp_path / "public-only", clearance="public", include_wiki=True)
    exported_public = "".join(p.read_text() for p in (tmp_path / "public-only").rglob("*.md"))
    assert public_only.valid
    assert SECTION in exported_public
    assert shared_text not in exported_public

    both = export_okf(vault, tmp_path / "both", clearance="public,shared", include_wiki=True)
    exported_both = "".join(p.read_text() for p in (tmp_path / "both").rglob("*.md"))
    assert both.valid and shared_text in exported_both

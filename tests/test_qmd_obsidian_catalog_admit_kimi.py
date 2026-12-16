"""Synthetic opt-in tests for catalog admission in QMD and Obsidian projections."""

from __future__ import annotations

import hashlib
import json
from dataclasses import fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import memfw_catalog_contract as catalog
import pytest

from memfw import projection as qmd
from memfw.core.models import MemoryDocument
from memfw.projection import FilterSettings, ProjectionPolicy
from memfw.projections.obsidian import ObsidianProjector

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _catalog_switches_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QMD", raising=False)
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_OBSIDIAN", raising=False)


def _document(memory_id: str = "synthetic", **changes: Any) -> MemoryDocument:
    values: dict[str, Any] = {
        "id": memory_id,
        "title": "Synthetic memory",
        "created_at": NOW,
        "updated_at": NOW,
        "body": "synthetic body",
        "source": "synthetic-source",
        "tags": ["fleet_path:synthetic.md", "topic:test"],
    }
    values.update(changes)
    return MemoryDocument(**values)


def _record(**changes: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "id": "synthetic",
        "path": "memories/synthetic.md",
        "join_status": "ok",
        "is_stub": False,
        "tier": "hot",
        "privacy_class": "none",
        "tenant": "",
        "lifecycle": "active",
        "valid_from": None,
        "valid_to": None,
        "valid_until": None,
        "superseded_by": None,
        "status": "unconfirmed",
        "layer": "current",
        "type": "memory",
        "epistemic": None,
        "causal": None,
        "tags": ["topic:test"],
        "content_sha256": None,
        "source": "synthetic-source",
        "created_at": NOW,
        "version": 3,
    }
    values.update(changes)
    return values


def test_qmd_disabled_uses_retained_legacy_functions() -> None:
    policy = ProjectionPolicy()
    document = _document()
    for privacy in ("none", "local-private", "unknown"):
        record = _record(privacy_class=privacy)
        assert qmd._skip_reason(document, record, policy) == qmd._legacy_skip_reason(
            document, record, policy
        )

    settings = FilterSettings(clearance=frozenset({"none", "local-private"}), now=NOW)
    record = _record(
        privacy_class="local-private",
        status="disputed",
        layer="anchor",
        epistemic="fact",
        causal="verified",
    )
    assert qmd.filter_decision(record, settings) == qmd._legacy_filter_decision(record, settings)


def test_qmd_enabled_build_defaults_skip_local_private_and_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = _document()
    policy = ProjectionPolicy()
    legacy = {
        privacy: qmd._skip_reason(document, _record(privacy_class=privacy), policy)
        for privacy in ("none", "local-private", "unknown")
    }
    assert legacy == {"none": None, "local-private": None, "unknown": None}

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    enabled = {
        privacy: qmd._skip_reason(document, _record(privacy_class=privacy), policy)
        for privacy in legacy
    }
    assert enabled == {"none": None, "local-private": "privacy", "unknown": "privacy"}


def test_qmd_enabled_normalizes_empty_join_and_lifecycle_reasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    document = _document()
    empty_join = _record(join_status="")
    assert qmd._skip_reason(document, empty_join, ProjectionPolicy()) == "unjoined"

    empty_lifecycle = _record(lifecycle="")
    policy = ProjectionPolicy(exclude_lifecycle=("",))
    assert qmd._skip_reason(document, empty_lifecycle, policy) == "lifecycle"


def test_qmd_enabled_resolve_labels_weight_and_privacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = FilterSettings(clearance=frozenset({"none", "local-private"}), now=NOW)
    record = _record(
        privacy_class="local-private",
        status="disputed",
        layer="anchor",
        epistemic="fact",
        causal="verified",
        content_sha256="a" * 64,
    )
    legacy = qmd.filter_decision(record, settings)
    expected = (legacy[0], ["privacy:local-private", *legacy[1]])
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")

    seen: dict[str, Any] = {}
    real_admit = catalog.admit

    def spy(obj: Any, profile: Any) -> Any:
        verdict = real_admit(obj, profile)
        seen.update(obj=obj, profile=profile, verdict=verdict)
        return verdict

    monkeypatch.setattr(catalog, "admit", spy)
    assert qmd.filter_decision(record, settings) == expected
    assert seen["profile"].stage == "resolve"
    assert seen["verdict"].weight == 1.0
    assert seen["verdict"].labels == tuple(expected[1])
    assert isinstance(seen["obj"], catalog.ObjectRecord)
    assert seen["obj"].content_hash == "a" * 64
    assert seen["obj"].source == "synthetic-source"
    assert seen["obj"].sensitivity_class == "local-private"

    payload = {"lifecycle_source_status": "ok", "documents": [record]}
    filtered = qmd.filter_resolved(payload, settings)
    assert filtered["documents"][0]["labels"] == expected[1]
    assert filtered["documents"][0]["rank_adjust"] == pytest.approx(-0.15)
    assert qmd.filter_decision(_record(privacy_class="unknown"), settings) == (
        "filtered_privacy",
        [],
    )


def test_qmd_enabled_maps_all_object_fields_for_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    document = _document(version=3)
    record = _record(content_sha256="b" * 64)
    seen: dict[str, Any] = {}
    real_admit = catalog.admit

    def spy(obj: Any, profile: Any) -> Any:
        seen.update(obj=obj, profile=profile)
        return real_admit(obj, profile)

    monkeypatch.setattr(catalog, "admit", spy)
    assert qmd._skip_reason(document, record, ProjectionPolicy()) is None
    obj = seen["obj"]
    assert isinstance(obj, catalog.ObjectRecord)
    assert {item.name for item in fields(catalog.ObjectRecord)} == {
        item.name for item in fields(obj)
    }
    assert obj.ref == "mem:synthetic"
    assert obj.kind == "memory"
    assert obj.content_hash == "b" * 64
    assert obj.source == "synthetic-source"
    assert obj.version == 3
    assert obj.created_at == NOW
    assert obj.join_status == "ok"
    assert obj.lifecycle_join == "ok"
    assert obj.tags == tuple(document.tags)
    assert seen["profile"].stage == "build"
    assert seen["profile"].skip_privacy == ("local-private", "unknown")


def _write_qmd_vault(root: Path) -> tuple[Path, Path]:
    vault = root / "vault"
    memories = vault / "memories"
    memories.mkdir(parents=True)
    (vault / "vault.yaml").write_text("{}\n", encoding="utf-8")
    items = []
    specs = (
        ("public", "public", "none"),
        ("private", "local-private", "local-private"),
        ("unknown", "secret", "secret"),
    )
    for memory_id, file_privacy, meta_privacy in specs:
        rel = f"synthetic/{memory_id}.md"
        (memories / f"{memory_id}.md").write_text(
            f"---\nid: {memory_id}\ntitle: {memory_id}\n"
            "created_at: '2026-11-23T12:00:00Z'\nupdated_at: '2026-11-23T12:00:00Z'\n"
            f"privacy: {file_privacy}\n"
            f"tags: ['fleet_path:{rel}']\n---\n\n{memory_id} body\n",
            encoding="utf-8",
        )
        items.append({"path": rel, "lifecycle": "active", "privacy": meta_privacy})
    meta = root / "meta.json"
    meta.write_text(
        json.dumps({"generated_at": NOW.isoformat(), "items": items}), encoding="utf-8"
    )
    return vault, meta


def test_qmd_export_counts_with_switch_off_and_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, meta = _write_qmd_vault(tmp_path)
    disabled = qmd.export_projection(vault, tmp_path / "off", lifecycle_source=meta, now=NOW)
    assert disabled["counts"]["projected"] == 2
    assert disabled["counts"]["skipped"]["privacy"] == 1

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    enabled = qmd.export_projection(vault, tmp_path / "on", lifecycle_source=meta, now=NOW)
    assert enabled["counts"]["projected"] == 1
    assert enabled["counts"]["skipped"]["privacy"] == 2
    counts = enabled["counts"]
    assert counts["projected"] + sum(counts["skipped"].values()) == counts["vault_documents"]


def test_qmd_export_previous_manifest_respects_admission_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, meta = _write_qmd_vault(tmp_path)
    disabled = qmd.export_projection(vault, tmp_path / "off", lifecycle_source=meta, now=NOW)

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    enabled = qmd.export_projection(
        vault,
        tmp_path / "on",
        lifecycle_source=meta,
        previous=Path(disabled["manifest_path"]),
        now=NOW,
    )
    assert enabled["status"] == "exported"
    assert enabled["counts"]["projected"] == 1

    cached = qmd.export_projection(
        vault,
        tmp_path / "on-cached",
        lifecycle_source=meta,
        previous=Path(enabled["manifest_path"]),
        now=NOW,
    )
    assert cached["status"] == "no_change_fast_path"
    assert cached["counts"]["projected"] == 1

    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QMD")
    disabled_again = qmd.export_projection(
        vault,
        tmp_path / "off-again",
        lifecycle_source=meta,
        previous=Path(enabled["manifest_path"]),
        now=NOW,
    )
    assert disabled_again["status"] == "exported"
    assert disabled_again["counts"]["projected"] == 2


def _write_obsidian_vault(root: Path) -> Path:
    vault = root / "obsidian-vault"
    memories = vault / "memories"
    memories.mkdir(parents=True)
    (vault / "vault.yaml").write_text("legacy_privacy_default: shared\n", encoding="utf-8")
    specs = {
        "public": "privacy: public\n",
        "shared": "",
        "private": "privacy: local-private\n",
        "unknown": "privacy: restricted\n",
        "other-tenant": "privacy: public\ntenant: alpha\n",
        "archived": "privacy: public\nis_stub: true\ntier: cold\n",
    }
    for memory_id, extra in specs.items():
        (memories / f"{memory_id}.md").write_text(
            f"---\nid: {memory_id}\ntitle: {memory_id}\n"
            "created_at: '2026-11-23T12:00:00Z'\nupdated_at: '2026-11-23T12:00:00Z'\n"
            f"source: synthetic-source\nversion: 2\n{extra}---\n\n{memory_id} body\n",
            encoding="utf-8",
        )
    (memories / "broken.md").write_text("not front matter\n", encoding="utf-8")
    return vault


def test_obsidian_disabled_uses_retained_legacy_select(tmp_path: Path) -> None:
    root = _write_obsidian_vault(tmp_path)
    projector = ObsidianProjector()
    assert projector._select(root) == projector._select_legacy(root)


def test_obsidian_enabled_matches_legacy_and_privacy_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _write_obsidian_vault(tmp_path)
    default = ObsidianProjector()
    expected_entries, expected_skipped = default._select(root)
    assert set(expected_entries) == {"public", "shared", "archived"}
    assert expected_skipped == {"unreadable": 1, "tenant": 1, "privacy": 2}

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_OBSIDIAN", "1")
    actual_entries, actual_skipped = default._select(root)
    assert actual_entries == expected_entries
    assert actual_skipped == expected_skipped

    private = ObsidianProjector(clearance="public,shared,local-private")
    entries, skipped = private._select(root)
    assert "private" in entries
    assert "unknown" not in entries
    assert skipped == {"unreadable": 1, "tenant": 1, "privacy": 1}


def test_obsidian_enabled_maps_all_fields_and_local_build_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _write_obsidian_vault(tmp_path)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_OBSIDIAN", "1")
    seen: dict[str, Any] = {}
    real_admit = catalog.admit

    def spy(obj: Any, profile: Any) -> Any:
        seen[str(obj.ref)] = (obj, profile)
        return real_admit(obj, profile)

    monkeypatch.setattr(catalog, "admit", spy)
    entries, _ = ObsidianProjector(clearance="public,shared,local-private")._select(root)
    assert set(entries) == {"public", "shared", "private", "archived"}
    obj, profile = seen["mem:private"]
    assert isinstance(obj, catalog.ObjectRecord)
    assert obj.kind == "memory"
    assert obj.content_hash == hashlib.sha256(
        (root / "memories" / "private.md").read_bytes()
    ).hexdigest()
    assert obj.privacy == "local-private"
    assert obj.sensitivity_class == "local-private"
    assert obj.source == "synthetic-source"
    assert obj.version == 2
    assert obj.created_at == NOW
    assert obj.join_status == "ok"
    assert obj.lifecycle_join == "ok"
    assert obj.lifecycle == "active"
    assert profile.name == "projection"
    assert profile.stage == "build"
    assert profile.off_host is False
    assert profile.exclude_stubbed is False
    assert profile.exclude_tiers == ()
    assert profile.exclude_lifecycle == ()
    assert profile.skip_privacy == ("unknown",)

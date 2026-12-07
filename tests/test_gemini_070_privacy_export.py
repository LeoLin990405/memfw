"""Canon TDD tests for rev 47 export-path privacy alignment via `catalog-v1` `admit()`.

Covers the three non-colliding rev 47 surfaces using synthetic vaults in `tmp_path`:
1. Obsidian export (`ObsidianProjector` / default and opt-in paths)
2. OKF export (`export_okf` with clearance filtering)
3. Catalog build & export (`CatalogBuilder` / `export_catalog` preserving top-level `sensitivity`)

Note: QMD off-host (`src/memfw/projection.py`) is owned by Grok on this baseline
(`0546f9ba`) and is deliberately not modified here (reported as QUESTION-R47-1).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import memfw_catalog_contract as contract
import pytest
import yaml
from memfw_catalog.builder import CatalogBuilder
from memfw_catalog.store import export_catalog, export_hash
from memfw_catalog_contract import AdmissionProfile, admit

from memfw.core.repository import Repository
from memfw.okf import export_okf
from memfw.projections import ObsidianProjector

NOW = datetime(2026, 11, 27, 12, 0, 0, tzinfo=UTC)
BODY_SECRET = "SYNTH_BODY_TOKEN_47"


def _write_memory(
    root: Path,
    memory_id: str,
    *,
    privacy: Any = ...,
    tags: list[str] | None = None,
    sensitivity: Any = ...,
    tenant: str = "",
) -> Path:
    mem_dir = root / "memories"
    mem_dir.mkdir(parents=True, exist_ok=True)
    front: dict[str, Any] = {
        "id": memory_id,
        "title": f"Synthetic {memory_id}",
        "type": "memory",
        "tenant": tenant,
        "status": "confirmed",
        "lifecycle": "active",
        "tier": "hot",
        "is_stub": False,
        "layer": "current",
        "created_at": NOW.isoformat().replace("+00:00", "Z"),
        "updated_at": NOW.isoformat().replace("+00:00", "Z"),
        "tags": list(tags or ()),
    }
    if privacy is not ...:
        front["privacy"] = privacy
    if sensitivity is not ...:
        front["sensitivity"] = sensitivity
    header = yaml.safe_dump(front, sort_keys=False, allow_unicode=True).strip()
    path = mem_dir / f"{memory_id}.md"
    path.write_text(f"---\n{header}\n---\n\n{BODY_SECRET} {memory_id}\n", encoding="utf-8")
    return path


def _build_export_matrix_vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    Repository(root).init()
    cases: dict[str, dict[str, Any]] = {
        "m-public": {"privacy": "public"},
        "m-upper-field": {"privacy": "PUBLIC"},
        "m-padded-field": {"privacy": " Public "},
        "m-shared": {"privacy": "shared"},
        "m-fleet": {"privacy": "fleet"},
        "m-both-tie": {"privacy": "public", "tags": ["privacy:shared"]},
        "m-lp": {"privacy": "local-private"},
        "m-ws-field": {"privacy": "   "},
        "m-secret-field": {"privacy": "secret"},
        "m-tag-badcase": {"privacy": "public", "tags": ["privacy:PUBLIC"]},
        "m-tag-empty": {"privacy": "public", "tags": ["privacy:"]},
        "m-tag-space": {"privacy": "public", "tags": ["privacy: public"]},
        "m-tag-shared-case": {"privacy": "public", "tags": ["privacy:Shared"]},
        "m-tag-lp-upper": {"privacy": "public", "tags": ["privacy:LOCAL-PRIVATE"]},
        "m-tag-lp": {"privacy": "public", "tags": ["privacy:local-private"]},
        "m-sens-field-priv": {"privacy": "public", "sensitivity": "private"},
        "m-sens-field-secret": {"privacy": "public", "sensitivity": "secret"},
        "m-sens-tag-priv": {"privacy": "public", "tags": ["sensitivity:private"]},
        "m-sens-tag-badcase": {"privacy": "public", "tags": ["sensitivity:PUBLIC"]},
        "m-sens-tag-space": {"privacy": "public", "tags": ["sensitivity: public"]},
        "m-x-sens": {"privacy": "public", "tags": ["x-sensitivity:private"]},
    }
    for mid, spec in cases.items():
        _write_memory(root, mid, **spec)
    return root


PUBLIC_IDS = {"m-public", "m-upper-field", "m-padded-field", "m-x-sens"}
SHARED_IDS = {"m-shared", "m-fleet", "m-both-tie"}
LOCAL_PRIVATE_IDS = {"m-lp", "m-tag-lp", "m-sens-tag-priv", "m-sens-field-priv"}
UNKNOWN_IDS = {
    "m-ws-field",
    "m-secret-field",
    "m-tag-badcase",
    "m-tag-empty",
    "m-tag-space",
    "m-tag-shared-case",
    "m-tag-lp-upper",
    "m-sens-field-secret",
    "m-sens-tag-badcase",
    "m-sens-tag-space",
}


def _obsidian_exported_ids(out: Path) -> set[str]:
    mem_dir = out / "memories"
    if not mem_dir.is_dir():
        return set()
    return {p.stem for p in mem_dir.glob("*.md")}


def _okf_exported_ids(out: Path) -> set[str]:
    return {p.stem for p in out.glob("*.md") if p.name not in {"index.md", "log.md"}}


# ---------------------------------------------------------------------------
# 1. Obsidian export — catalog-v1 §4 via admit()
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("admit_switch", ["0", "1"], ids=["default", "admit_switch_1"])
def test_obsidian_public_clearance_rejects_unknown_and_shared_tags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    admit_switch: str,
) -> None:
    """Obsidian --clearance public keeps public and rejects shared, local-private and unknown."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    if admit_switch == "1":
        monkeypatch.setenv("MEMFW_CATALOG_ADMIT_OBSIDIAN", "1")
    else:
        monkeypatch.delenv("MEMFW_CATALOG_ADMIT_OBSIDIAN", raising=False)

    root = _build_export_matrix_vault(tmp_path)
    out = tmp_path / f"obs-pub-{admit_switch}"
    ObsidianProjector(clearance="public").build(root, out)
    ids = _obsidian_exported_ids(out)

    assert PUBLIC_IDS <= ids, f"missing public ids: {sorted(PUBLIC_IDS - ids)}"
    leaked = sorted(ids & (SHARED_IDS | LOCAL_PRIVATE_IDS | UNKNOWN_IDS))
    assert leaked == [], f"public clearance leaked non-public ids: {leaked}"


@pytest.mark.parametrize("admit_switch", ["0", "1"], ids=["default", "admit_switch_1"])
def test_obsidian_public_shared_clearance_rejects_local_and_unknown_tags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    admit_switch: str,
) -> None:
    """Obsidian --clearance public,shared rejects all local-private and unknown tag classes."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    if admit_switch == "1":
        monkeypatch.setenv("MEMFW_CATALOG_ADMIT_OBSIDIAN", "1")
    else:
        monkeypatch.delenv("MEMFW_CATALOG_ADMIT_OBSIDIAN", raising=False)

    root = _build_export_matrix_vault(tmp_path)
    out = tmp_path / f"obs-pub-shared-{admit_switch}"
    ObsidianProjector(clearance="public,shared").build(root, out)
    ids = _obsidian_exported_ids(out)

    assert (PUBLIC_IDS | SHARED_IDS) <= ids
    leaked = sorted(ids & (LOCAL_PRIVATE_IDS | UNKNOWN_IDS))
    assert leaked == [], f"public,shared leaked local/unknown ids: {leaked}"


def test_obsidian_all_clearances_still_rejects_unknown_and_delegates_to_admit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default Obsidian export delegates privacy checks to memfw_catalog_contract.admit()."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_OBSIDIAN", raising=False)

    calls = 0
    real_admit = contract.admit

    def spy(obj: Any, profile: Any) -> Any:
        nonlocal calls
        calls += 1
        return real_admit(obj, profile)

    monkeypatch.setattr(contract, "admit", spy)
    root = _build_export_matrix_vault(tmp_path)
    out = tmp_path / "obs-all"
    ObsidianProjector(clearance="public,shared,local-private").build(root, out)
    ids = _obsidian_exported_ids(out)

    assert calls > 0, "Obsidian export did not delegate privacy decision to admit()"
    assert "m-lp" in ids and "m-tag-lp" in ids and "m-sens-tag-priv" in ids
    leaked = sorted(ids & (UNKNOWN_IDS - {"m-ws-field"}))
    assert leaked == [], f"unknown ids leaked under full clearance: {leaked}"
    assert "m-ws-field" in ids


# ---------------------------------------------------------------------------
# 2. OKF export — catalog-v1 §4 via admit()
# ---------------------------------------------------------------------------


def test_okf_public_clearance_rejects_unknown_and_shared_tags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OKF --clearance public rejects shared, local-private and unknown tag classes."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = _build_export_matrix_vault(tmp_path)
    out = tmp_path / "okf-pub"
    export_okf(root, out, clearance="public", now=NOW)
    ids = _okf_exported_ids(out)

    assert PUBLIC_IDS <= ids, f"missing public ids: {sorted(PUBLIC_IDS - ids)}"
    leaked = sorted(ids & (SHARED_IDS | LOCAL_PRIVATE_IDS | UNKNOWN_IDS))
    assert leaked == [], f"OKF public clearance leaked non-public ids: {leaked}"


def test_okf_public_shared_clearance_rejects_local_and_unknown_tags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OKF --clearance public,shared rejects all local-private and unknown tag classes."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = _build_export_matrix_vault(tmp_path)
    out = tmp_path / "okf-pub-shared"
    export_okf(root, out, clearance="public,shared", now=NOW)
    ids = _okf_exported_ids(out)

    assert (PUBLIC_IDS | SHARED_IDS) <= ids
    leaked = sorted(ids & (LOCAL_PRIVATE_IDS | UNKNOWN_IDS))
    assert leaked == [], f"OKF public,shared leaked local/unknown ids: {leaked}"


def test_okf_all_clearances_rejects_unknown_and_delegates_to_admit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OKF clearance filtering delegates directly to memfw_catalog_contract.admit()."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    calls = 0
    real_admit = contract.admit

    def spy(obj: Any, profile: Any) -> Any:
        nonlocal calls
        calls += 1
        return real_admit(obj, profile)

    monkeypatch.setattr(contract, "admit", spy)
    root = _build_export_matrix_vault(tmp_path)
    out = tmp_path / "okf-all"
    export_okf(root, out, clearance="public,shared,local-private", now=NOW)
    ids = _okf_exported_ids(out)

    assert calls > 0, "OKF export did not delegate privacy decision to admit()"
    assert "m-lp" in ids and "m-sens-field-priv" in ids
    # Whitespace is missing-like, so the switch reads it as local-private and
    # this clearance admits it. A real unknown (``secret``) stays out.
    # Obsidian still floors the same field to unknown via ``privacy_class()``.
    leaked = sorted(ids & (UNKNOWN_IDS - {"m-ws-field"}))
    assert leaked == [], f"OKF leaked unknown ids under full clearance: {leaked}"
    assert "m-ws-field" in ids


# ---------------------------------------------------------------------------
# 3. Catalog build & export — preserves top-level `sensitivity` field
# ---------------------------------------------------------------------------


def _exported_objects(db: Path) -> list[dict[str, Any]]:
    raw = export_catalog(db)["objects"]
    assert isinstance(raw, list)
    return [obj for obj in raw if isinstance(obj, dict)]


def test_catalog_export_preserves_sensitivity_field_for_offhost_admit(tmp_path: Path) -> None:
    """Catalog build/export retains top-level `sensitivity: private` so off-host admit rejects."""
    root = tmp_path / "vault"
    Repository(root).init()
    _write_memory(root, "m-sens-priv", privacy="public", sensitivity="private")
    _write_memory(root, "m-sens-secret", privacy="public", sensitivity="secret")
    _write_memory(root, "m-sens-lp", privacy="public", sensitivity="local-private")
    _write_memory(root, "m-sens-shared", privacy="public", sensitivity="shared")
    _write_memory(root, "m-sens-fleet", privacy="public", sensitivity="fleet")
    _write_memory(root, "m-sens-int", privacy="public", sensitivity=42)
    _write_memory(root, "m-sens-list", privacy="public", sensitivity=["public", "private"])
    _write_memory(root, "m-plain", privacy="public")

    db = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(db)
    rows = {str(obj["ref"]): obj for obj in _exported_objects(db) if obj.get("kind") == "memory"}

    # m-sens-priv: catalog-v1 §4 classifies sensitivity field `private` as unknown
    priv_row = rows["mem:m-sens-priv"]
    assert priv_row.get("sensitivity_class") == "unknown", priv_row
    verdict = admit(
        {**priv_row, "join_status": "ok", "lifecycle": "active"},
        AdmissionProfile("projection", stage="build", off_host=True, skip_privacy=()),
    )
    assert verdict.reason == "privacy", verdict

    # All local-private / unknown sensitivity field forms must fail off-host admission
    for mid in ("m-sens-secret", "m-sens-lp", "m-sens-int", "m-sens-list"):
        row = rows[f"mem:{mid}"]
        assert row.get("sensitivity_class") in {"local-private", "unknown"}, (mid, row)
        v = admit(
            {**row, "join_status": "ok", "lifecycle": "active"},
            AdmissionProfile("projection", stage="build", off_host=True, skip_privacy=()),
        )
        assert v.reason == "privacy", (mid, v)

    # shared / fleet sensitivity field makes the record shared (rejected by {public}, ok off-host)
    for mid in ("m-sens-shared", "m-sens-fleet"):
        row = rows[f"mem:{mid}"]
        assert row.get("sensitivity_class") == "shared", (mid, row)
        v_pub = admit(
            {**row, "join_status": "ok", "lifecycle": "active"},
            AdmissionProfile(
                "projection",
                stage="build",
                skip_privacy=("shared", "local-private", "unknown"),
                off_host=False,
            ),
        )
        assert v_pub.reason == "privacy", (mid, v_pub)
        v_off = admit(
            {**row, "join_status": "ok", "lifecycle": "active"},
            AdmissionProfile("projection", stage="build", off_host=True, skip_privacy=()),
        )
        assert v_off.reason is None, (mid, v_off)

    # Plain memory without sensitivity field stays sensitivity_class=None
    assert rows["mem:m-plain"].get("sensitivity_class") is None


@pytest.mark.parametrize(
    "empty_val",
    [None, "", "   ", "none", "NONE", "null", " Null ", [], {}],
    ids=[
        "none_yaml",
        "empty",
        "spaces",
        "none_str",
        "NONE_str",
        "null_str",
        "null_pad",
        "list",
        "dict",
    ],
)
def test_catalog_export_empty_sensitivity_field_has_no_effect(
    tmp_path: Path,
    empty_val: Any,
) -> None:
    """catalog-v1 §4 Empty sensitivity field: empty/null/whitespace/none has no effect."""
    root = tmp_path / "vault"
    Repository(root).init()
    _write_memory(root, "m-empty-sens", privacy="public", sensitivity=empty_val)

    db = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(db)
    row = next(o for o in _exported_objects(db) if o.get("ref") == "mem:m-empty-sens")
    assert row.get("sensitivity_class") is None, row
    verdict = admit(
        {**row, "join_status": "ok", "lifecycle": "active"},
        AdmissionProfile("projection", stage="build", off_host=True, skip_privacy=()),
    )
    assert verdict.reason is None, verdict


def test_catalog_export_sensitivity_survives_incremental_and_fresh_rebuild(tmp_path: Path) -> None:
    """Incremental rebuild and delete+rebuild keep sensitivity_class and identical export hash."""
    root = tmp_path / "vault"
    Repository(root).init()
    _write_memory(root, "m-sens-priv", privacy="public", sensitivity="private")
    _write_memory(root, "m-other", privacy="public")

    db = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(db)
    first_hash = export_hash(db)

    # Touch an unrelated memory to trigger incremental reuse of m-sens-priv
    _write_memory(root, "m-other", privacy="shared")
    CatalogBuilder(root).build(db)
    incremental_hash = export_hash(db)
    incremental_row = next(
        o for o in _exported_objects(db) if o.get("ref") == "mem:m-sens-priv"
    )
    assert incremental_row.get("sensitivity_class") == "unknown"

    # Delete and rebuild from scratch -> byte-identical export hash
    db.unlink()
    CatalogBuilder(root).build(db)
    fresh_hash = export_hash(db)
    assert incremental_hash == fresh_hash
    assert first_hash != fresh_hash
    # Confirm JSON export contains no body secret
    assert BODY_SECRET not in json.dumps(export_catalog(db))


def test_catalog_incremental_upgrade_from_pre_rev47_db_recovers_sensitivity(
    tmp_path: Path,
) -> None:
    """Regression C1 / R2-I1: pre-rev47 catalog without 'sensitivity' re-reads all kinds once."""
    import sqlite3

    root = tmp_path / "vault"
    Repository(root).init()
    _write_memory(root, "m-sens-priv", privacy="public", sensitivity="private")
    concept_path = root / "concepts" / "Tool" / "hammer.md"
    concept_path.parent.mkdir(parents=True, exist_ok=True)
    concept_path.write_text(
        "---\n"
        "oid: concept:tool:hammer\n"
        "class: Tool\n"
        "pref_label: Hammer\n"
        "status: active\n"
        "privacy: public\n"
        "sensitivity: private\n"
        "---\n",
        encoding="utf-8",
    )
    card_path = root / "knowledge" / "cards" / "card-one.md"
    card_path.parent.mkdir(parents=True, exist_ok=True)
    card_path.write_text(
        "---\n"
        "id: card-one\n"
        "kind: summary\n"
        "source_refs: [m-sens-priv]\n"
        "missing_source_refs: []\n"
        "privacy: public\n"
        "sensitivity: private\n"
        "---\n",
        encoding="utf-8",
    )

    db = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(db)
    expected_hash = export_hash(db)

    refs = ("mem:m-sens-priv", "concept:tool:hammer", "card:card-one")
    # Simulate a pre-rev47 catalog DB: strip 'sensitivity' from meta input cache and
    # clear sensitivity_class from the stored objects metadata for all three kinds.
    with sqlite3.connect(db) as conn:
        for ref in refs:
            raw_input = conn.execute(
                "SELECT value FROM meta WHERE key = ?", (f"input:{ref}",)
            ).fetchone()[0]
            stale_input = json.loads(raw_input)
            stale_input.pop("sensitivity", None)
            conn.execute(
                "UPDATE meta SET value = ? WHERE key = ?",
                (json.dumps(stale_input, sort_keys=True), f"input:{ref}"),
            )
            raw_meta = conn.execute(
                "SELECT metadata FROM objects WHERE ref = ?", (ref,)
            ).fetchone()[0]
            stale_meta = json.loads(raw_meta)
            stale_meta["sensitivity_class"] = None
            conn.execute(
                "UPDATE objects SET metadata = ? WHERE ref = ?",
                (json.dumps(stale_meta, sort_keys=True), ref),
            )
        conn.commit()

    # Incremental rebuild on the upgraded builder must recover sensitivity_class
    # across memory, concept, and card and match fresh delete-and-rebuild hash.
    CatalogBuilder(root).build(db)
    by_ref = {str(o["ref"]): o for o in _exported_objects(db)}
    for ref in refs:
        assert by_ref[ref].get("sensitivity_class") == "unknown", (ref, by_ref[ref])
    assert export_hash(db) == expected_hash


def test_catalog_invalid_sensitivity_class_not_masked_by_sensitivity_field(tmp_path: Path) -> None:
    """Regression I1: non-string sensitivity_class still fails closed when sensitivity is set."""
    from memfw_catalog.builder import CatalogError

    root = tmp_path / "vault"
    Repository(root).init()
    mem_dir = root / "memories"
    mem_dir.mkdir(parents=True, exist_ok=True)
    (mem_dir / "m-bad-sc.md").write_text(
        "---\n"
        "id: m-bad-sc\n"
        "title: bad sc\n"
        "type: memory\n"
        "privacy: public\n"
        "sensitivity: public\n"
        "sensitivity_class: 123\n"
        "---\n\nbody\n",
        encoding="utf-8",
    )
    with pytest.raises(CatalogError, match="invalid_object_metadata"):
        CatalogBuilder(root).build(tmp_path / "catalog.sqlite3")


@pytest.mark.parametrize("nested", [[{}], [[]]], ids=["list_of_dict", "list_of_list"])
def test_catalog_nested_containers_in_sensitivity_list_fail_closed(
    tmp_path: Path,
    nested: Any,
) -> None:
    """Regression M1: nested containers inside a sensitivity list fail closed to unknown."""
    root = tmp_path / "vault"
    Repository(root).init()
    _write_memory(root, "m-nested-sens", privacy="public", sensitivity=nested)

    db = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(db)
    row = next(o for o in _exported_objects(db) if o.get("ref") == "mem:m-nested-sens")
    assert row.get("sensitivity_class") == "unknown"


@pytest.mark.parametrize("privacy_val", ["none", "null"], ids=["none", "null"])
def test_okf_none_or_null_privacy_stamped_shared_when_sensitivity_is_shared(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    privacy_val: str,
) -> None:
    """``none`` and ``null`` stay catalogue public, then sensitivity tightens to shared."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "vault"
    Repository(root).init()
    _write_memory(root, "m-empty-shared", privacy=privacy_val, sensitivity="shared")

    out = tmp_path / f"okf-{privacy_val}"
    export_okf(root, out, clearance="public,shared", now=NOW)
    exported = out / "m-empty-shared.md"
    assert exported.is_file()
    front = yaml.safe_load(exported.read_text(encoding="utf-8").split("---\n")[1])
    assert front["memfw"]["privacy"] == "shared", front


def test_okf_empty_privacy_with_shared_sensitivity_stays_local_private(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty privacy string is missing-like. Shared sensitivity must not loosen it."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "vault"
    Repository(root).init()
    _write_memory(root, "m-empty-shared", privacy="", sensitivity="shared")

    remote = tmp_path / "okf-empty-remote"
    export_okf(root, remote, clearance="public,shared", now=NOW)
    assert not (remote / "m-empty-shared.md").is_file()

    local = tmp_path / "okf-empty-local"
    export_okf(root, local, clearance="public,shared,local-private", now=NOW)
    exported = local / "m-empty-shared.md"
    assert exported.is_file()
    front = yaml.safe_load(exported.read_text(encoding="utf-8").split("---\n")[1])
    assert front["memfw"]["privacy"] == "local-private", front

"""Regression tests for projection/QMD export privacy bypass (HOLD-2) and QUESTION-4.

Covers both ``MEMFW_CATALOG_ADMIT_QMD="1"`` and ``"0"`` modes using synthetic
in-memory / ``tmp_path`` fixtures only:
- ``document.privacy`` (``local-private``, whitespace-only ``"   "`` per 070-N46,
  empty ``""`` control) merged with meta-index privacy (strictest-wins);
- ``document.top_level_sensitivity`` (``local-private``, ``shared``, ``fleet``,
  and unset controls ``""`` / ``"   "`` / ``"none"`` / ``"null"`` / ``[]`` / ``{}``);
- ``export_projection`` end-to-end privacy skipping, ``off_host=True`` enforcement,
  fast-path cache separation, and ``ProjectionRecord.validate`` accounting invariant;
- QUESTION-4: ``_legacy_filter_decision`` non-string / unhashable ``tenant`` fail-closed.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from memfw_catalog_contract import ProjectionRecord

from memfw.core.models import MemoryDocument
from memfw.core.repository import Repository
from memfw.projection import (
    FilterSettings,
    JoinResult,
    ProjectionPolicy,
    _legacy_filter_decision,
    _skip_reason,
    export_projection,
    filter_decision,
    filter_resolved,
    joined_record,
    resolve,
)

NOW = datetime(2026, 11, 28, 4, 0, tzinfo=UTC)
META_TIME = "2026-11-28T03:55:00Z"


@pytest.fixture(autouse=True)
def _clean_catalog_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    for key in ("MEMFW_CATALOG_ADMIT_QMD", "MEMFW_CATALOG_DB"):
        monkeypatch.delenv(key, raising=False)


def _make_doc(
    memory_id: str = "synthetic-doc",
    *,
    privacy: str | None = None,
    sensitivity: Any = None,
    has_sensitivity: bool = False,
    tags: list[str] | None = None,
) -> MemoryDocument:
    rel = f"{memory_id}.md"
    doc = MemoryDocument(
        id=memory_id,
        title=f"Synthetic {memory_id}",
        created_at=NOW,
        updated_at=NOW,
        body="synthetic body",
        source="synthetic-source",
        privacy=privacy,
        tags=[f"fleet_path:{rel}", *(tags or [])],
    )
    if has_sensitivity or sensitivity is not None:
        doc._sensitivity_key = (sensitivity,)
    return doc


def _join(
    doc: MemoryDocument,
    meta_privacy: Any = "public",
    *,
    include_privacy_key: bool = True,
) -> tuple[JoinResult, dict[str, Any]]:
    rel = f"{doc.id}.md"
    item: dict[str, Any] = {"lifecycle": "active", "scope": "fleet"}
    if include_privacy_key:
        item["privacy"] = meta_privacy
    join = JoinResult("ok", rel, item, "ok")
    record = joined_record(doc, join, ProjectionPolicy())
    return join, record


# ---------------------------------------------------------------------------
# 1. document.privacy="local-private" vs shallower / missing meta-index
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("qmd_mode", ["1", "0"])
@pytest.mark.parametrize(
    ("meta_privacy", "include_key"),
    [("public", True), (None, True), (None, False)],
    ids=["meta-public", "meta-null", "meta-missing"],
)
def test_doc_local_private_overrides_shallow_or_missing_meta_index(
    monkeypatch: pytest.MonkeyPatch,
    qmd_mode: str,
    meta_privacy: Any,
    include_key: bool,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", qmd_mode)
    doc = _make_doc("lp-doc", privacy="local-private")
    _, rec = _join(doc, meta_privacy, include_privacy_key=include_key)

    assert rec["privacy_class"] == "local-private"
    assert _skip_reason(doc, rec, ProjectionPolicy(), tombstones={}, off_host=True) == "privacy"

    for clearance in (
        frozenset({"public"}),
        frozenset({"public", "shared"}),
        frozenset({"none"}),
    ):
        assert filter_decision(
            rec, FilterSettings(clearance=clearance, now=NOW), tombstones={}, off_host=False
        ) == ("filtered_privacy", [])

    assert filter_decision(
        rec,
        FilterSettings(clearance=frozenset({"public", "shared", "local-private", "none"}), now=NOW),
        tombstones={},
        off_host=True,
    ) == ("filtered_privacy", [])


# ---------------------------------------------------------------------------
# 2. document.privacy="   " (070-N46 unknown) fails closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("qmd_mode", ["1", "0"])
@pytest.mark.parametrize("blank", ["   ", "\t", " \t\n "])
def test_doc_whitespace_privacy_fails_closed_as_unknown(
    monkeypatch: pytest.MonkeyPatch, qmd_mode: str, blank: str
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", qmd_mode)
    doc = _make_doc("ws-doc", privacy=blank)
    _, rec = _join(doc, "public")

    assert rec["privacy_class"] == "unknown"
    assert _skip_reason(doc, rec, ProjectionPolicy(), tombstones={}, off_host=True) == "privacy"

    for clearance in (
        frozenset({"public"}),
        frozenset({"public", "shared"}),
        frozenset({"public", "shared", "local-private"}),
        frozenset({"none", "local-private"}),
        frozenset({"unknown"}),
    ):
        assert filter_decision(
            rec, FilterSettings(clearance=clearance, now=NOW), tombstones={}, off_host=False
        ) == ("filtered_privacy", [])


# ---------------------------------------------------------------------------
# 3. document.top_level_sensitivity="local-private" / "shared" / "fleet"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("qmd_mode", ["1", "0"])
def test_doc_top_level_sensitivity_local_private_blocks_public_and_off_host(
    monkeypatch: pytest.MonkeyPatch, qmd_mode: str
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", qmd_mode)
    doc = _make_doc("sens-lp", privacy=None, sensitivity="local-private")
    _, rec = _join(doc, "public")

    assert rec["privacy_class"] == "local-private"
    assert _skip_reason(doc, rec, ProjectionPolicy(), tombstones={}, off_host=True) == "privacy"
    for clearance in (
        frozenset({"public"}),
        frozenset({"public", "shared"}),
        frozenset({"none"}),
    ):
        assert filter_decision(
            rec, FilterSettings(clearance=clearance, now=NOW), tombstones={}, off_host=False
        ) == ("filtered_privacy", [])
    assert filter_decision(
        rec,
        FilterSettings(clearance=frozenset({"public", "shared", "local-private", "none"}), now=NOW),
        tombstones={},
        off_host=True,
    ) == ("filtered_privacy", [])


@pytest.mark.parametrize("qmd_mode", ["1", "0"])
@pytest.mark.parametrize("sens", ["shared", "fleet"])
def test_doc_top_level_sensitivity_shared_or_fleet_blocks_public_clearance(
    monkeypatch: pytest.MonkeyPatch, qmd_mode: str, sens: str
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", qmd_mode)
    doc = _make_doc("sens-shared", privacy="public", sensitivity=sens)
    _, rec = _join(doc, "public")

    assert filter_decision(
        rec,
        FilterSettings(clearance=frozenset({"public"}), now=NOW),
        tombstones={},
        off_host=False,
    ) == ("filtered_privacy", [])

    if qmd_mode == "1":
        assert filter_decision(
            rec,
            FilterSettings(clearance=frozenset({"public", "shared"}), now=NOW),
            tombstones={},
            off_host=False,
        ) == (None, [])
        assert _skip_reason(doc, rec, ProjectionPolicy(), tombstones={}, off_host=True) is None
    else:
        assert rec["privacy_class"] == "none"
        assert rec["admission_sensitivity"] == "shared"


# ---------------------------------------------------------------------------
# 4. Control protection: empty/blank/none/null sensitivity & empty privacy ""
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("qmd_mode", ["1", "0"])
@pytest.mark.parametrize(
    "empty_sens",
    [None, "", "   ", "\t", "none", "NONE", "null", " Null ", [], {}],
    ids=[
        "none",
        "empty",
        "spaces",
        "tab",
        "none_s",
        "NONE_s",
        "null_s",
        "null_pad",
        "list",
        "dict",
    ],
)
def test_control_empty_top_level_sensitivity_does_not_harm_public_record(
    monkeypatch: pytest.MonkeyPatch, qmd_mode: str, empty_sens: Any
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", qmd_mode)
    doc = _make_doc("ctrl-sens", privacy="public", sensitivity=empty_sens, has_sensitivity=True)
    _, rec = _join(doc, "public")

    assert rec["privacy_class"] == "none"
    assert _skip_reason(doc, rec, ProjectionPolicy(), tombstones={}, off_host=True) is None
    clearance = frozenset({"public"}) if qmd_mode == "1" else frozenset({"none"})
    assert filter_decision(
        rec, FilterSettings(clearance=clearance, now=NOW), tombstones={}, off_host=True
    ) == (None, [])


@pytest.mark.parametrize("qmd_mode", ["1", "0"])
def test_control_empty_doc_privacy_keeps_legacy_public_behavior(
    monkeypatch: pytest.MonkeyPatch, qmd_mode: str
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", qmd_mode)
    doc = _make_doc("ctrl-empty-priv", privacy="")
    _, rec = _join(doc, "public")

    assert rec["privacy_class"] == "none"
    assert _skip_reason(doc, rec, ProjectionPolicy(), tombstones={}, off_host=True) is None
    clearance = frozenset({"public"}) if qmd_mode == "1" else frozenset({"none"})
    assert filter_decision(
        rec, FilterSettings(clearance=clearance, now=NOW), tombstones={}, off_host=True
    ) == (None, [])


def test_sensitivity_public_tag_cannot_relax_doc_local_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    doc = _make_doc("lp-with-pub-tag", privacy="local-private", tags=["sensitivity:public"])
    _, rec = _join(doc, "public")

    assert _skip_reason(doc, rec, ProjectionPolicy(), tombstones={}, off_host=True) == "privacy"
    assert filter_decision(
        rec,
        FilterSettings(clearance=frozenset({"public", "shared"}), now=NOW),
        tombstones={},
        off_host=False,
    ) == ("filtered_privacy", [])


# ---------------------------------------------------------------------------
# 5. End-to-end export_projection + resolve + ProjectionRecord.validate
# ---------------------------------------------------------------------------


def _build_privacy_vault(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "vault"
    repo = Repository(root, clock=lambda: NOW)
    repo.init()

    specs: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
        ("pub-normal", {"privacy": ""}, {"lifecycle": "active", "privacy": "public"}),
        (
            "pub-empty-sens",
            {"privacy": "public", "sensitivity": "   "},
            {"lifecycle": "active", "privacy": "public"},
        ),
        (
            "pub-none-sens",
            {"privacy": "public", "sensitivity": "none"},
            {"lifecycle": "active", "privacy": "public"},
        ),
        (
            "shared-sens",
            {"privacy": "public", "sensitivity": "shared"},
            {"lifecycle": "active", "privacy": "public"},
        ),
        (
            "lp-doc-vs-pub-meta",
            {"privacy": "local-private"},
            {"lifecycle": "active", "privacy": "public"},
        ),
        (
            "lp-doc-vs-missing-meta",
            {"privacy": "local-private"},
            {"lifecycle": "active"},
        ),
        (
            "ws-doc-vs-pub-meta",
            {"privacy": "   "},
            {"lifecycle": "active", "privacy": "public"},
        ),
        (
            "lp-sens-vs-pub-meta",
            {"privacy": "public", "sensitivity": "local-private"},
            {"lifecycle": "active", "privacy": "public"},
        ),
    ]

    items: list[dict[str, Any]] = []
    for memory_id, fm_patch, meta_fields in specs:
        rel = f"synthetic/{memory_id}.md"
        repo.add(
            f"Title {memory_id}",
            f"Body {memory_id}",
            memory_id=memory_id,
            tags=[f"fleet_path:{rel}"],
            source="fleet-import",
            provenance="imported",
        )
        path = root / "memories" / f"{memory_id}.md"
        _, raw_fm, body = path.read_text(encoding="utf-8").split("---\n", 2)
        fm = yaml.safe_load(raw_fm)
        fm.update(fm_patch)
        path.write_text(
            "---\n" + yaml.safe_dump(fm, allow_unicode=True, sort_keys=False) + "---\n" + body,
            encoding="utf-8",
        )
        items.append({"path": rel, **meta_fields})

    meta_path = tmp_path / "memory-meta-index.json"
    meta_path.write_text(
        json.dumps({"generated_at": META_TIME, "items": items}, indent=2) + "\n",
        encoding="utf-8",
    )
    return root, meta_path


def _assert_projection_accounting(result: dict[str, Any]) -> None:
    counts = result["counts"]
    record = ProjectionRecord(
        name="qmd",
        kind_set=("memory",),
        generation=1,
        built_at=NOW,
        authority_head=result["authority_content_head"],
        embedder_fingerprint="0" * 64,
        counts={"admitted": counts["projected"], "skipped": counts["skipped"]},
        status="ok",
    )
    record.validate(counts["vault_documents"])


@pytest.mark.parametrize("qmd_mode", ["1", "0"])
def test_export_projection_off_host_skips_private_and_unknown_and_validates_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qmd_mode: str
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", qmd_mode)
    root, meta = _build_privacy_vault(tmp_path)

    # Even with a policy whose skip_privacy omits "local-private", off_host=True
    # must reject local-private and unknown documents and preserve accounting.
    policy = ProjectionPolicy(skip_privacy=("unknown",))
    result = export_projection(
        root,
        tmp_path / f"out-{qmd_mode}",
        policy=policy,
        lifecycle_source=meta,
        now=NOW,
        off_host=True,
    )
    _assert_projection_accounting(result)

    exported_files = {
        path.stem for path in (Path(result["tree"]) / "files" / "memories").glob("*.md")
    }
    # pub-normal is privacy: "". Off-host now withholds that malformed value.
    expected_admitted = {"pub-empty-sens", "pub-none-sens", "shared-sens"}
    assert exported_files == expected_admitted
    assert result["counts"]["projected"] == len(expected_admitted)
    assert result["counts"]["skipped"]["privacy"] == 5


def test_export_projection_default_qmd_on_skips_doc_privacy_and_sensitivity_and_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    root, meta = _build_privacy_vault(tmp_path)

    result = export_projection(root, tmp_path / "out-default", lifecycle_source=meta, now=NOW)
    _assert_projection_accounting(result)

    exported_files = {
        path.stem for path in (Path(result["tree"]) / "files" / "memories").glob("*.md")
    }
    assert exported_files == {"pub-empty-sens", "pub-none-sens", "shared-sens"}
    assert result["counts"]["skipped"]["privacy"] == 5

    # Local export (off_host=False) with skip_privacy=("unknown",) cannot be
    # reused via fast-path by an off_host=True export.
    local_out = tmp_path / "out-local"
    local = export_projection(
        root,
        local_out,
        policy=ProjectionPolicy(skip_privacy=("unknown",)),
        lifecycle_source=meta,
        now=NOW,
        off_host=False,
    )
    offhost = export_projection(
        root,
        tmp_path / "out-offhost",
        policy=ProjectionPolicy(skip_privacy=("unknown",)),
        lifecycle_source=meta,
        previous=Path(local["manifest_path"]),
        now=NOW,
        off_host=True,
    )
    assert offhost["status"] == "exported"
    assert offhost["counts"]["projected"] == 3
    assert offhost["counts"]["skipped"]["privacy"] == 5


def test_resolve_and_filter_resolved_enforce_doc_privacy_and_strip_internal_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    root, meta = _build_privacy_vault(tmp_path)
    all_ids = [
        "pub-normal",
        "pub-empty-sens",
        "pub-none-sens",
        "shared-sens",
        "lp-doc-vs-pub-meta",
        "lp-doc-vs-missing-meta",
        "ws-doc-vs-pub-meta",
        "lp-sens-vs-pub-meta",
    ]
    payload = resolve(root, all_ids, lifecycle_source=meta)

    pub_only = filter_resolved(payload, FilterSettings(clearance=frozenset({"public"}), now=NOW))
    assert {doc["id"] for doc in pub_only["documents"]} == {
        "pub-normal",
        "pub-empty-sens",
        "pub-none-sens",
    }
    assert pub_only["output_meta"]["filtered_privacy"] == 5
    for doc in pub_only["documents"]:
        assert "admission_tags" not in doc
        assert "admission_privacy" not in doc
        assert "admission_sensitivity" not in doc

    pub_shared = filter_resolved(
        payload, FilterSettings(clearance=frozenset({"public", "shared"}), now=NOW)
    )
    assert {doc["id"] for doc in pub_shared["documents"]} == {
        "pub-normal",
        "pub-empty-sens",
        "pub-none-sens",
        "shared-sens",
    }
    assert pub_shared["output_meta"]["filtered_privacy"] == 4


# ---------------------------------------------------------------------------
# 6. QUESTION-4: _legacy_filter_decision non-string / unhashable tenant
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_tenant",
    [["a"], {"k": "v"}, 123, None, True],
    ids=["list", "dict", "int", "none", "bool"],
)
def test_legacy_filter_decision_non_string_tenant_fails_closed(bad_tenant: Any) -> None:
    record: dict[str, Any] = {
        "join_status": "ok",
        "is_stub": False,
        "tier": "hot",
        "privacy_class": "none",
        "tenant": bad_tenant,
        "lifecycle": "active",
        "valid_to": None,
        "valid_until": None,
        "superseded_by": None,
        "status": "unconfirmed",
        "layer": "current",
        "epistemic": None,
        "causal": None,
    }
    assert _legacy_filter_decision(record, FilterSettings(now=NOW)) == ("filtered_tenant", [])


# ---------------------------------------------------------------------------
# 7. Adversarial self-review hardening regressions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("doc_priv", ["shared", "fleet"])
def test_doc_privacy_shared_or_fleet_blocks_public_only_in_qmd_mode(
    monkeypatch: pytest.MonkeyPatch, doc_priv: str
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    doc = _make_doc("doc-shared", privacy=doc_priv)
    _, rec = _join(doc, "public")
    assert filter_decision(
        rec, FilterSettings(clearance=frozenset({"public"}), now=NOW), tombstones={}
    ) == ("filtered_privacy", [])
    assert filter_decision(
        rec, FilterSettings(clearance=frozenset({"public", "shared"}), now=NOW), tombstones={}
    ) == (None, [])


def test_meta_whitespace_privacy_not_downgraded_by_doc_public(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    doc = _make_doc("meta-ws", privacy="public")
    _, rec = _join(doc, "   ")
    assert _skip_reason(doc, rec, ProjectionPolicy(), tombstones={}, off_host=True) == "privacy"
    assert filter_decision(
        rec,
        FilterSettings(clearance=frozenset({"public", "shared", "local-private"}), now=NOW),
        tombstones={},
    ) == ("filtered_privacy", [])


@pytest.mark.parametrize(
    "bad_sens",
    ["private", "secret", ["public", "local-private"], ["public", 123], {"k": "v"}, 123],
    ids=["private", "secret", "list-lp", "list-int", "nonempty-dict", "int"],
)
@pytest.mark.parametrize("qmd_mode", ["1", "0"])
def test_strict_or_malformed_top_level_sensitivity_fails_closed(
    monkeypatch: pytest.MonkeyPatch, qmd_mode: str, bad_sens: Any
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", qmd_mode)
    doc = _make_doc("bad-sens", privacy="public", sensitivity=bad_sens)
    _, rec = _join(doc, "public")
    assert _skip_reason(doc, rec, ProjectionPolicy(), tombstones={}, off_host=True) == "privacy"
    assert filter_decision(
        rec, FilterSettings(clearance=frozenset({"public", "shared"}), now=NOW), tombstones={}
    ) == ("filtered_privacy", [])


def test_legacy_paths_do_not_fail_open_on_missing_or_non_legacy_privacy_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "0")
    doc_pub = _make_doc("pub", privacy="public")
    rec_missing = {"join_status": "ok", "lifecycle": "active", "privacy_class": None}
    assert _skip_reason(doc_pub, rec_missing, ProjectionPolicy(), off_host=True) == "privacy"

    doc_lp = _make_doc("lp", privacy="local-private")
    rec_non_legacy = {
        "join_status": "ok",
        "is_stub": False,
        "tier": "hot",
        "privacy_class": "public",
        "admission_privacy": "local-private",
        "tenant": "",
        "lifecycle": "active",
        "valid_to": None,
        "valid_until": None,
        "superseded_by": None,
        "status": "unconfirmed",
        "layer": "current",
        "epistemic": None,
        "causal": None,
    }
    assert (
        _skip_reason(
            doc_lp,
            rec_non_legacy,
            ProjectionPolicy(skip_privacy=("local-private", "unknown")),
            off_host=False,
        )
        == "privacy"
    )
    assert _legacy_filter_decision(
        rec_non_legacy, FilterSettings(clearance=frozenset({"public"}), now=NOW)
    ) == ("filtered_privacy", [])


def test_legacy_filter_decision_unhashable_lifecycle_and_layer_do_not_raise() -> None:
    base: dict[str, Any] = {
        "join_status": "ok",
        "is_stub": False,
        "tier": "hot",
        "privacy_class": "none",
        "tenant": "",
        "lifecycle": "active",
        "valid_to": None,
        "valid_until": None,
        "superseded_by": None,
        "status": "unconfirmed",
        "layer": "current",
        "epistemic": None,
        "causal": None,
    }
    assert _legacy_filter_decision({**base, "lifecycle": ["active"]}, FilterSettings(now=NOW)) == (
        "filtered_lifecycle_unknown",
        [],
    )
    assert _legacy_filter_decision({**base, "layer": ["anchor"]}, FilterSettings(now=NOW)) == (
        None,
        [],
    )


# ---------------------------------------------------------------------------
# 8. B-1: blank / non-string meta_index.privacy under QMD=0 and QMD=1
# ---------------------------------------------------------------------------


def _build_single_meta_vault(
    tmp_path: Path,
    *,
    doc_privacy: str,
    meta_privacy: Any,
    include_meta_privacy: bool = True,
) -> tuple[Path, Path]:
    root = tmp_path / "vault"
    repo = Repository(root, clock=lambda: NOW)
    repo.init()
    memory_id = "b1-doc"
    rel = f"synthetic/{memory_id}.md"
    repo.add(
        "Synthetic B1 Title",
        "SECRET_B1_BODY_MARKER",
        memory_id=memory_id,
        tags=[f"fleet_path:{rel}"],
        source="fleet-import",
        provenance="imported",
    )
    path = root / "memories" / f"{memory_id}.md"
    _, raw_fm, body = path.read_text(encoding="utf-8").split("---\n", 2)
    fm = yaml.safe_load(raw_fm)
    fm["privacy"] = doc_privacy
    path.write_text(
        "---\n" + yaml.safe_dump(fm, allow_unicode=True, sort_keys=False) + "---\n" + body,
        encoding="utf-8",
    )
    item: dict[str, Any] = {"path": rel, "lifecycle": "active", "scope": "fleet"}
    if include_meta_privacy:
        item["privacy"] = meta_privacy
    meta_path = tmp_path / "memory-meta-index.json"
    meta_path.write_text(
        json.dumps({"generated_at": META_TIME, "items": [item]}, indent=2) + "\n",
        encoding="utf-8",
    )
    return root, meta_path


_B1_META_VALUES = [
    pytest.param("   ", id="meta-spaces"),
    pytest.param("\t", id="meta-tab"),
    pytest.param("\n", id="meta-newline"),
    pytest.param(123, id="meta-int"),
    pytest.param(["public"], id="meta-list"),
]
_B1_DOC_PRIVACIES = ["public", "", "shared", "local-private"]


@pytest.mark.parametrize("qmd_mode", ["0", "1"])
@pytest.mark.parametrize("meta_privacy", _B1_META_VALUES)
@pytest.mark.parametrize("doc_privacy", _B1_DOC_PRIVACIES)
def test_b1_blank_or_non_string_meta_privacy_blocked_in_skip_and_filter_off_host(
    monkeypatch: pytest.MonkeyPatch,
    qmd_mode: str,
    meta_privacy: Any,
    doc_privacy: str,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", qmd_mode)
    doc = _make_doc("b1-unit", privacy=doc_privacy)
    _, rec = _join(doc, meta_privacy)

    assert _skip_reason(doc, rec, ProjectionPolicy(), tombstones={}, off_host=True) == "privacy"
    wide_clearance = frozenset({"none", "public", "shared", "local-private"})
    assert filter_decision(
        rec,
        FilterSettings(clearance=wide_clearance, now=NOW),
        tombstones={},
        off_host=True,
    ) == ("filtered_privacy", [])


@pytest.mark.parametrize("qmd_mode", ["0", "1"])
@pytest.mark.parametrize("meta_privacy", _B1_META_VALUES)
@pytest.mark.parametrize("doc_privacy", ["public", "", "shared", "local-private"])
def test_b1_e2e_export_and_resolve_filter_off_host_block_blank_or_non_string_meta_privacy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qmd_mode: str,
    meta_privacy: Any,
    doc_privacy: str,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", qmd_mode)
    root, meta = _build_single_meta_vault(
        tmp_path, doc_privacy=doc_privacy, meta_privacy=meta_privacy
    )

    exported = export_projection(
        root,
        tmp_path / "out",
        lifecycle_source=meta,
        now=NOW,
        off_host=True,
    )
    _assert_projection_accounting(exported)
    assert exported["counts"]["projected"] == 0
    assert exported["counts"]["skipped"]["privacy"] == 1
    written = list((Path(exported["tree"]) / "files" / "memories").glob("*.md"))
    assert written == []
    manifest = json.loads(Path(exported["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest["documents"] == []

    payload = resolve(root, ["b1-doc"], lifecycle_source=meta)
    wide = FilterSettings(
        clearance=frozenset({"none", "public", "shared", "local-private"}), now=NOW
    )
    filtered = filter_resolved(payload, wide, off_host=True)
    assert filtered["documents"] == []
    assert filtered["output_meta"]["filtered_privacy"] == 1


@pytest.mark.parametrize("qmd_mode", ["0", "1"])
@pytest.mark.parametrize(
    ("meta_privacy", "include_key"),
    [("", True), (None, True), (None, False)],
    ids=["meta-empty", "meta-null", "meta-absent"],
)
def test_b1_control_empty_or_absent_meta_privacy_remains_admitted_off_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qmd_mode: str,
    meta_privacy: Any,
    include_key: bool,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", qmd_mode)
    root, meta = _build_single_meta_vault(
        tmp_path,
        doc_privacy="public",
        meta_privacy=meta_privacy,
        include_meta_privacy=include_key,
    )

    exported = export_projection(
        root,
        tmp_path / "out",
        lifecycle_source=meta,
        now=NOW,
        off_host=True,
    )
    _assert_projection_accounting(exported)
    # Audit #2 M13 & Ruling :62: present empty meta privacy "" is local-private
    # under missing_default_unified=true, so off_host withholds it; null/absent stay admitted.
    if meta_privacy == "":
        assert exported["counts"]["projected"] == 0
        assert exported["counts"]["skipped"]["privacy"] == 1
        return
    assert exported["counts"]["projected"] == 1
    assert exported["counts"]["skipped"]["privacy"] == 0
    manifest = json.loads(Path(exported["manifest_path"]).read_text(encoding="utf-8"))
    for doc_entry in manifest["documents"]:
        for internal_key in ("admission_tags", "admission_privacy", "admission_sensitivity"):
            assert internal_key not in doc_entry
            assert internal_key not in doc_entry["meta"]

    payload = resolve(root, ["b1-doc"], lifecycle_source=meta)
    clearance = frozenset({"public"}) if qmd_mode == "1" else frozenset({"none"})
    filtered = filter_resolved(payload, FilterSettings(clearance=clearance, now=NOW), off_host=True)
    assert [doc["id"] for doc in filtered["documents"]] == ["b1-doc"]
    for doc in filtered["documents"]:
        assert "admission_tags" not in doc
        assert "admission_privacy" not in doc
        assert "admission_sensitivity" not in doc


def test_b1_qmd0_off_host_false_preserves_legacy_default_and_honors_explicit_skip_privacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "0")
    root, meta = _build_single_meta_vault(tmp_path, doc_privacy="public", meta_privacy="   ")

    # Default QMD=0 off_host=False (skip_privacy=()) keeps legacy compatibility.
    default_res = export_projection(
        root, tmp_path / "out-default", lifecycle_source=meta, now=NOW, off_host=False
    )
    assert default_res["counts"]["projected"] == 1
    assert "privacy" not in default_res["counts"]["skipped"]
    manifest = json.loads(Path(default_res["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest["documents"][0]["meta"]["privacy_class"] == "none"

    # Explicit skip_privacy=("local-private", "unknown") under QMD=0 skips blank meta privacy.
    explicit_res = export_projection(
        root,
        tmp_path / "out-explicit",
        policy=ProjectionPolicy(skip_privacy=("local-private", "unknown")),
        lifecycle_source=meta,
        now=NOW,
        off_host=False,
    )
    _assert_projection_accounting(explicit_res)
    assert explicit_res["counts"]["projected"] == 0
    assert explicit_res["counts"]["skipped"]["privacy"] == 1


def test_b1_qmd1_manual_record_without_admission_tags_still_blocks_blank_privacy_raw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    manual_record: dict[str, Any] = {
        "id": "manual-b1",
        "join_status": "ok",
        "is_stub": False,
        "tier": "hot",
        "privacy_class": "none",
        "privacy_raw": "   ",
        "tenant": "",
        "lifecycle": "active",
        "valid_to": None,
        "valid_until": None,
        "superseded_by": None,
        "status": "unconfirmed",
        "layer": "current",
        "epistemic": None,
        "causal": None,
    }
    assert filter_decision(
        manual_record,
        FilterSettings(clearance=frozenset({"public", "shared", "local-private"}), now=NOW),
        tombstones={},
        off_host=True,
    ) == ("filtered_privacy", [])

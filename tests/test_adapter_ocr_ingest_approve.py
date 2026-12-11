"""Tests for memfw-adapter-ocr-ingest D5 (approve + memfw catalog build integration)."""

from __future__ import annotations

import ast
import hashlib
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
for _src in (
    REPO_ROOT / "packages" / "memfw-mcp-stdio" / "src",
    REPO_ROOT / "packages" / "adapters" / "memfw-adapter-ocr-ingest" / "src",
):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

from memfw_adapter_ocr_ingest.approve import approve_candidate  # noqa: E402
from memfw_adapter_ocr_ingest.cli import main  # noqa: E402
from memfw_adapter_ocr_ingest.errors import (  # noqa: E402
    INVALID_CANDIDATE,
    INVALID_ID,
    NOT_FOUND,
    PUBLISH_CONFLICT,
    TARGET_EXISTS,
    TARGET_MODIFIED,
    UNSAFE_CANDIDATE,
    UNSAFE_DEST,
    UNSAFE_VAULT,
    OcrIngestError,
)
from memfw_adapter_ocr_ingest.ledger import LEDGER_FILENAME, LOCK_FILENAME, read_ledger  # noqa: E402
from memfw_adapter_ocr_ingest.slug import make_slug, note_rel_path  # noqa: E402

PKG_SRC = (
    REPO_ROOT / "packages" / "adapters" / "memfw-adapter-ocr-ingest" / "src"
)
CATALOG_SRC = REPO_ROOT / "packages" / "memfw-catalog" / "src"
CATALOG_CONTRACT_SRC = REPO_ROOT / "packages" / "memfw-catalog-contract" / "src"

def _load_catalog_api() -> tuple[Any, Any]:
    for extra in (CATALOG_SRC, CATALOG_CONTRACT_SRC):
        extra_str = str(extra)
        if extra_str not in sys.path:
            sys.path.insert(0, extra_str)
    builder_mod = importlib.import_module("memfw_catalog.builder")
    store_mod = importlib.import_module("memfw_catalog.store")
    return builder_mod.CatalogBuilder, store_mod.export_bytes

SAMPLE_CID_1 = "0123456789abcdef"
SAMPLE_CID_2 = "fedcba9876543210"
SAMPLE_CID_3 = "a1b2c3d4e5f60718"
# A candidate id is the first 16 hex chars of its source SHA-256 (approve checks it).
SAMPLE_SOURCE_SHA_1 = SAMPLE_CID_1 + "a" * 48
SAMPLE_SOURCE_SHA_2 = SAMPLE_CID_2 + "b" * 48
SAMPLE_SOURCE_SHA_3 = SAMPLE_CID_3 + "c" * 48

FORBIDDEN_JUDGMENT_NAMES = frozenset(
    {
        "classify_privacy",
        "normalize_privacy",
        "tag_privacy_class",
        "tags_privacy_class",
        "metadata_privacy",
        "privacy_level",
        "legacy_privacy",
        "vault_legacy_privacy",
        "forced_privacy",
        "privacy_value",
        "evaluate",
        "filter_decision",
        "_skip_reason",
        "is_change_event",
        "join_lifecycle",
        "_strict_lifecycle",
        "_visible",
        "_row_visible",
        "temporally_visible",
        "edge_visible",
        "visible_related",
        "_strongest_lifecycle",
        "_strictest_privacy",
        "load_lifecycle",
        "lifecycle_source_state",
    }
)


def _stage_candidate(
    candidates_dir: Path,
    cid: str,
    *,
    title: str = "Synthetic Sample Note",
    privacy: Any = "local-private",
    include_privacy: bool = True,
    source_sha256: str = SAMPLE_SOURCE_SHA_1,
    body: str = "\n# Synthetic Sample Note\n\nPlaceholder paragraph one.\n",
    raw_frontmatter_override: str | None = None,
    supersedes: str | None = None,
    write_candidate_json: bool = False,
) -> bytes:
    """Create a synthetic candidate directory containing ``note.md`` and return its bytes."""

    candidates_dir.mkdir(parents=True, exist_ok=True)
    cand_dir = candidates_dir / cid
    cand_dir.mkdir(parents=True, exist_ok=True)

    if raw_frontmatter_override is not None:
        raw_text = f"---\n{raw_frontmatter_override}\n---\n{body}"
    else:
        meta: dict[str, Any] = {
            "title": title,
            "source_sha256": source_sha256,
            "source_kind": "pdf",
        }
        if include_privacy:
            meta["privacy"] = privacy
        dumped = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)
        raw_text = f"---\n{dumped}---\n{body}"

    raw_bytes = raw_text.encode("utf-8")
    (cand_dir / "note.md").write_bytes(raw_bytes)
    if write_candidate_json or supersedes is not None:
        cmeta: dict[str, Any] = {
            "id": cid,
            "title": title,
            "source_sha256": source_sha256,
            "source_name": "sample.pdf",
            "engine": "paddle",
            "pages": 1,
            "quality": "ok",
            "privacy": privacy if isinstance(privacy, str) else "local-private",
            "created_at": "2026-12-03T06:00:00Z",
        }
        if supersedes is not None:
            cmeta["supersedes"] = supersedes
        (cand_dir / "candidate.json").write_text(
            json.dumps(cmeta, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return raw_bytes


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    """Capture relative paths and bytes for every regular file under ``root``."""

    if not root.exists():
        return {}
    out: dict[str, bytes] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for fname in sorted(filenames):
            full = Path(dirpath) / fname
            rel = full.relative_to(root).as_posix()
            if full.is_symlink():
                out[rel] = f"SYMLINK:{os.readlink(full)}".encode()
            else:
                out[rel] = full.read_bytes()
    return out


def test_approve_module_has_no_forbidden_judgment_names() -> None:
    approve_py = PKG_SRC / "memfw_adapter_ocr_ingest" / "approve.py"
    tree = ast.parse(approve_py.read_text(encoding="utf-8"))
    defined = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    assert defined.isdisjoint(FORBIDDEN_JUDGMENT_NAMES)


def test_approve_happy_path_python_api(tmp_path: Path) -> None:
    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    raw_note = _stage_candidate(
        candidates_dir,
        SAMPLE_CID_1,
        title="Synthetic OCR Lecture 01",
        privacy="local-private",
        source_sha256=SAMPLE_SOURCE_SHA_1,
    )

    result = approve_candidate(
        SAMPLE_CID_1,
        candidates_dir=candidates_dir,
        notes_root=notes_root,
        vault=vault,
        dest="courses/week-01",
    )

    expected_slug = make_slug("Synthetic OCR Lecture 01", SAMPLE_CID_1)
    expected_rel = note_rel_path(("courses", "week-01"), expected_slug)
    expected_rel_sha = hashlib.sha256(expected_rel.encode("utf-8")).hexdigest()
    expected_note_sha = hashlib.sha256(raw_note).hexdigest()

    assert result == {
        "status": "approved",
        "id": SAMPLE_CID_1,
        "path": expected_rel,
        "sidecar": f"note-meta/{expected_rel_sha}.md",
        "note_sha256": expected_note_sha,
        "privacy": "local-private",
    }
    assert str(tmp_path) not in json.dumps(result)
    assert not result["path"].startswith("/")
    assert not result["sidecar"].startswith("/")

    written_note = notes_root / "courses" / "week-01" / f"{expected_slug}.md"
    assert written_note.is_file()
    assert written_note.read_bytes() == raw_note

    sidecar_path = vault / "note-meta" / f"{expected_rel_sha}.md"
    assert sidecar_path.is_file()
    sidecar_text = sidecar_path.read_text(encoding="utf-8")
    assert sidecar_text.startswith("---\n")
    assert sidecar_text.endswith("---\n")
    sidecar_meta = yaml.safe_load(sidecar_text.split("---\n")[1])
    assert sidecar_meta == {
        "path": expected_rel,
        "tenant": "",
        "privacy": "local-private",
        "about": [],
    }

    assert not (candidates_dir / SAMPLE_CID_1).exists()

    records = read_ledger(candidates_dir)
    assert len(records) == 1
    assert records[0]["event"] == "approved"
    assert records[0]["id"] == SAMPLE_CID_1
    assert records[0]["source_sha256"] == SAMPLE_SOURCE_SHA_1
    assert records[0]["path"] == expected_rel
    assert records[0]["note_sha256"] == expected_note_sha
    assert isinstance(records[0]["at"], str) and records[0]["at"].endswith("Z")


def test_approve_happy_path_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    raw_note = _stage_candidate(
        candidates_dir,
        SAMPLE_CID_1,
        title="CLI Approved Reading",
        privacy="shared",
        source_sha256=SAMPLE_SOURCE_SHA_1,
    )

    rc = main(
        [
            "approve",
            SAMPLE_CID_1,
            "--candidates-dir",
            str(candidates_dir),
            "--notes-root",
            str(notes_root),
            "--vault",
            str(vault),
            "--dest",
            "readings/term-1/",
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.err == ""

    payload = json.loads(captured.out)
    expected_slug = make_slug("CLI Approved Reading", SAMPLE_CID_1)
    expected_rel = f"readings/term-1/{expected_slug}.md"
    expected_rel_sha = hashlib.sha256(expected_rel.encode("utf-8")).hexdigest()

    assert payload["status"] == "approved"
    assert payload["id"] == SAMPLE_CID_1
    assert payload["path"] == expected_rel
    assert payload["sidecar"] == f"note-meta/{expected_rel_sha}.md"
    assert payload["note_sha256"] == hashlib.sha256(raw_note).hexdigest()
    assert payload["privacy"] == "shared"
    assert str(tmp_path) not in captured.out

    assert (notes_root / expected_rel).read_bytes() == raw_note
    assert (vault / "note-meta" / f"{expected_rel_sha}.md").is_file()
    assert not (candidates_dir / SAMPLE_CID_1).exists()


def test_approve_integrates_with_catalog_builder_and_cli(tmp_path: Path) -> None:
    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    _stage_candidate(
        candidates_dir,
        SAMPLE_CID_1,
        title="Private Field Notes",
        privacy="local-private",
        source_sha256=SAMPLE_SOURCE_SHA_1,
        body="\nSynthetic private body content.\n",
    )
    _stage_candidate(
        candidates_dir,
        SAMPLE_CID_2,
        title="Shared Seminar Handout",
        privacy="shared",
        source_sha256=SAMPLE_SOURCE_SHA_2,
        body="\nSynthetic shared body content.\n",
    )
    _stage_candidate(
        candidates_dir,
        SAMPLE_CID_3,
        title="Public Reference Sheet",
        privacy="public",
        source_sha256=SAMPLE_SOURCE_SHA_3,
        body="\nSynthetic public body content.\n",
    )

    res_private = approve_candidate(
        SAMPLE_CID_1,
        candidates_dir=candidates_dir,
        notes_root=notes_root,
        vault=vault,
        dest="archive/private",
    )
    res_shared = approve_candidate(
        SAMPLE_CID_2,
        candidates_dir=candidates_dir,
        notes_root=notes_root,
        vault=vault,
        dest="archive/shared",
    )
    res_public = approve_candidate(
        SAMPLE_CID_3,
        candidates_dir=candidates_dir,
        notes_root=notes_root,
        vault=vault,
        dest="archive/public",
    )

    # 1. Verify direct CatalogBuilder + store.export_bytes integration
    catalog_builder_cls, export_bytes = _load_catalog_api()
    db_api = vault / "catalog-api.sqlite3"
    catalog_builder_cls(vault, notes_root=notes_root).build(db_api)
    exported_api = json.loads(export_bytes(db_api).decode("utf-8"))
    by_ref_api = {obj["ref"]: obj for obj in exported_api["objects"]}

    for res, expected_privacy in (
        (res_private, "local-private"),
        (res_shared, "shared"),
        (res_public, "public"),
    ):
        ref = f"kh:{res['path']}"
        assert ref in by_ref_api
        assert by_ref_api[ref]["kind"] == "note"
        assert by_ref_api[ref]["privacy"] == expected_privacy
        assert by_ref_api[ref]["tenant"] == ""

    # 2. Verify real `memfw catalog build --vault <vault> --notes-root <root>` CLI subprocess
    db_cli = vault / "catalog.sqlite3"
    pythonpath_entries = [
        str(REPO_ROOT / "src"),
        str(CATALOG_SRC),
        str(CATALOG_CONTRACT_SRC),
        str(REPO_ROOT / "packages" / "memfw-ports" / "src"),
        str(REPO_ROOT / "packages" / "memfw-pipeline" / "src"),
        str(REPO_ROOT / "packages" / "memfw-recall" / "src"),
        str(REPO_ROOT / "packages" / "memfw-wiki-gate" / "src"),
    ]
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() not in {"http_proxy", "https_proxy", "all_proxy"}
    }
    env["PYTHONPATH"] = os.pathsep.join(pythonpath_entries)

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "from memfw.cli import app; app()",
            "catalog",
            "build",
            "--vault",
            str(vault),
            "--notes-root",
            str(notes_root),
            "--database",
            str(db_cli),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"
    assert db_cli.is_file()

    exported_cli = json.loads(export_bytes(db_cli).decode("utf-8"))
    by_ref_cli = {obj["ref"]: obj for obj in exported_cli["objects"]}
    assert by_ref_cli[f"kh:{res_private['path']}"]["privacy"] == "local-private"
    assert by_ref_cli[f"kh:{res_private['path']}"]["tenant"] == ""
    assert by_ref_cli[f"kh:{res_shared['path']}"]["privacy"] == "shared"
    assert by_ref_cli[f"kh:{res_shared['path']}"]["tenant"] == ""
    assert by_ref_cli[f"kh:{res_public['path']}"]["privacy"] == "public"
    assert by_ref_cli[f"kh:{res_public['path']}"]["tenant"] == ""


def test_reapprove_unedited_earlier_ingest_replaces_cleanly(tmp_path: Path) -> None:
    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    raw_v1 = _stage_candidate(
        candidates_dir,
        SAMPLE_CID_1,
        title="Reingestable Paper",
        privacy="local-private",
        source_sha256=SAMPLE_SOURCE_SHA_1,
        body="\nVersion 1 OCR output.\n",
    )
    res_v1 = approve_candidate(
        SAMPLE_CID_1,
        candidates_dir=candidates_dir,
        notes_root=notes_root,
        vault=vault,
        dest="papers",
    )
    assert (notes_root / res_v1["path"]).read_bytes() == raw_v1

    # Re-ingest (e.g. --force) producing candidate v2 targeting the exact same path
    raw_v2 = _stage_candidate(
        candidates_dir,
        SAMPLE_CID_1,
        title="Reingestable Paper",
        privacy="shared",
        source_sha256=SAMPLE_SOURCE_SHA_1,
        body="\nVersion 2 improved OCR output.\n",
    )
    res_v2 = approve_candidate(
        SAMPLE_CID_1,
        candidates_dir=candidates_dir,
        notes_root=notes_root,
        vault=vault,
        dest="papers",
    )

    assert res_v2["path"] == res_v1["path"]
    assert res_v2["sidecar"] == res_v1["sidecar"]
    assert res_v2["privacy"] == "shared"
    assert (notes_root / res_v2["path"]).read_bytes() == raw_v2
    assert not (candidates_dir / SAMPLE_CID_1).exists()

    sidecar_meta = yaml.safe_load(
        (vault / res_v2["sidecar"]).read_text(encoding="utf-8").split("---\n")[1]
    )
    assert sidecar_meta["privacy"] == "shared"
    assert sidecar_meta["tenant"] == ""
    assert sidecar_meta["path"] == res_v2["path"]

    records = read_ledger(candidates_dir)
    assert len(records) == 2
    assert [r["id"] for r in records] == [SAMPLE_CID_1, SAMPLE_CID_1]
    assert records[1]["note_sha256"] == hashlib.sha256(raw_v2).hexdigest()

    # Catalog reflects the updated privacy class
    catalog_builder_cls, export_bytes = _load_catalog_api()
    db = vault / "catalog.sqlite3"
    catalog_builder_cls(vault, notes_root=notes_root).build(db)
    exported = json.loads(export_bytes(db).decode("utf-8"))
    by_ref = {obj["ref"]: obj for obj in exported["objects"]}
    assert by_ref[f"kh:{res_v2['path']}"]["privacy"] == "shared"


def test_human_edited_target_rejected_and_preserved(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    _stage_candidate(
        candidates_dir,
        SAMPLE_CID_1,
        title="Editable Study Guide",
        privacy="local-private",
        source_sha256=SAMPLE_SOURCE_SHA_1,
        body="\nInitial OCR body.\n",
    )
    res_v1 = approve_candidate(
        SAMPLE_CID_1,
        candidates_dir=candidates_dir,
        notes_root=notes_root,
        vault=vault,
        dest="guides",
    )

    target_file = notes_root / res_v1["path"]
    sidecar_file = vault / res_v1["sidecar"]
    sidecar_before = sidecar_file.read_bytes()

    # Human edits the approved note
    human_edited = target_file.read_bytes() + b"\nHuman annotation added here.\n"
    target_file.write_bytes(human_edited)

    # Re-ingest candidate v2 for same destination path
    _stage_candidate(
        candidates_dir,
        SAMPLE_CID_1,
        title="Editable Study Guide",
        privacy="shared",
        source_sha256=SAMPLE_SOURCE_SHA_1,
        body="\nFresh OCR body v2.\n",
    )
    ledger_before = (candidates_dir / LEDGER_FILENAME).read_bytes()

    rc = main(
        [
            "approve",
            SAMPLE_CID_1,
            "--candidates-dir",
            str(candidates_dir),
            "--notes-root",
            str(notes_root),
            "--vault",
            str(vault),
            "--dest",
            "guides",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert captured.err == f"error: {TARGET_MODIFIED}\n"

    # Nothing modified anywhere
    assert target_file.read_bytes() == human_edited
    assert sidecar_file.read_bytes() == sidecar_before
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()
    assert (candidates_dir / LEDGER_FILENAME).read_bytes() == ledger_before


def test_preexisting_manual_note_not_in_ledger_rejected(tmp_path: Path) -> None:
    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    _stage_candidate(
        candidates_dir,
        SAMPLE_CID_1,
        title="Manual Collision Note",
        privacy="local-private",
        source_sha256=SAMPLE_SOURCE_SHA_1,
    )
    slug = make_slug("Manual Collision Note", SAMPLE_CID_1)
    manual_dir = notes_root / "manual"
    manual_dir.mkdir()
    manual_file = manual_dir / f"{slug}.md"
    manual_bytes = b"# Hand-written note\n\nDo not overwrite.\n"
    manual_file.write_bytes(manual_bytes)

    with pytest.raises(OcrIngestError) as exc_info:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="manual",
        )
    assert exc_info.value.code == TARGET_MODIFIED
    assert exc_info.value.exit_code == 1
    assert manual_file.read_bytes() == manual_bytes
    assert not (vault / "note-meta").exists()
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()
    assert read_ledger(candidates_dir) == []


@pytest.mark.parametrize(
    "bad_dest",
    [
        "../outside",
        "a/../b",
        "/abs",
        "",
        "   ",
        ".",
        "a\\b",
        "sub\x00bad",
        "a//b",
        None,
    ],
)
def test_unsafe_dest_syntactic_matrix_writes_nothing(
    tmp_path: Path,
    bad_dest: str | None,
) -> None:
    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    _stage_candidate(candidates_dir, SAMPLE_CID_1)
    notes_before = _snapshot_tree(notes_root)
    vault_before = _snapshot_tree(vault)

    with pytest.raises(OcrIngestError) as exc_info:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest=bad_dest,
        )
    assert exc_info.value.code == UNSAFE_DEST
    assert exc_info.value.exit_code == 1
    assert _snapshot_tree(notes_root) == notes_before
    assert _snapshot_tree(vault) == vault_before
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()
    assert not (candidates_dir / LOCK_FILENAME).exists()
    assert read_ledger(candidates_dir) == []


def test_unsafe_dest_symlinked_subdirectory_writes_nothing(tmp_path: Path) -> None:
    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    outside = tmp_path / "outside"
    notes_root.mkdir()
    vault.mkdir()
    outside.mkdir()

    (notes_root / "escape").symlink_to(outside)
    _stage_candidate(candidates_dir, SAMPLE_CID_1)

    with pytest.raises(OcrIngestError) as exc_info:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="escape/nested",
        )
    assert exc_info.value.code == UNSAFE_DEST
    assert exc_info.value.exit_code == 1
    assert list(outside.iterdir()) == []
    assert list(vault.iterdir()) == []
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()
    assert not (candidates_dir / LOCK_FILENAME).exists()


def test_unsafe_dest_symlinked_notes_root_writes_nothing(tmp_path: Path) -> None:
    candidates_dir = tmp_path / "candidates"
    real_notes = tmp_path / "real_notes"
    link_notes = tmp_path / "notes_link"
    vault = tmp_path / "vault"
    real_notes.mkdir()
    vault.mkdir()
    link_notes.symlink_to(real_notes)

    _stage_candidate(candidates_dir, SAMPLE_CID_1)

    with pytest.raises(OcrIngestError) as exc_info:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=link_notes,
            vault=vault,
            dest="courses",
        )
    assert exc_info.value.code == UNSAFE_DEST
    assert exc_info.value.exit_code == 1
    assert list(real_notes.iterdir()) == []
    assert list(vault.iterdir()) == []


def test_unsafe_dest_symlinked_target_file_writes_nothing(tmp_path: Path) -> None:
    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    outside_target = tmp_path / "victim.md"
    outside_target.write_bytes(b"original victim content\n")
    notes_root.mkdir()
    vault.mkdir()

    _stage_candidate(candidates_dir, SAMPLE_CID_1, title="Symlink Target Note")
    slug = make_slug("Symlink Target Note", SAMPLE_CID_1)
    dest_dir = notes_root / "sub"
    dest_dir.mkdir()
    (dest_dir / f"{slug}.md").symlink_to(outside_target)

    with pytest.raises(OcrIngestError) as exc_info:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="sub",
        )
    assert exc_info.value.code == UNSAFE_DEST
    assert exc_info.value.exit_code == 1
    assert outside_target.read_bytes() == b"original victim content\n"
    assert not (vault / "note-meta").exists()
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()
    assert not (candidates_dir / LOCK_FILENAME).exists()


def test_unsafe_dest_symlinked_vault_and_note_meta_writes_nothing(tmp_path: Path) -> None:
    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    outside_meta = tmp_path / "outside_meta"
    notes_root.mkdir()
    vault.mkdir()
    outside_meta.mkdir()

    (vault / "note-meta").symlink_to(outside_meta)
    _stage_candidate(candidates_dir, SAMPLE_CID_1)

    with pytest.raises(OcrIngestError) as exc_info:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="courses",
        )
    assert exc_info.value.code == UNSAFE_VAULT
    assert exc_info.value.exit_code == 1
    assert list(notes_root.iterdir()) == []
    assert list(outside_meta.iterdir()) == []
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()
    assert not (candidates_dir / LOCK_FILENAME).exists()

    # Also check symlinked vault root itself
    vault_link = tmp_path / "vault_link"
    real_vault = tmp_path / "real_vault"
    real_vault.mkdir()
    vault_link.symlink_to(real_vault)

    with pytest.raises(OcrIngestError) as exc_info2:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault_link,
            dest="courses",
        )
    assert exc_info2.value.code == UNSAFE_VAULT
    assert exc_info2.value.exit_code == 1
    assert list(notes_root.iterdir()) == []
    assert list(real_vault.iterdir()) == []


def test_toctou_hook_catches_symlink_swap_on_target(tmp_path: Path) -> None:
    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    victim = tmp_path / "victim.md"
    victim.write_bytes(b"victim untouched\n")
    notes_root.mkdir()
    vault.mkdir()

    _stage_candidate(candidates_dir, SAMPLE_CID_1, title="Race Symlink Note")
    slug = make_slug("Race Symlink Note", SAMPLE_CID_1)

    def swap_target_to_symlink() -> None:
        (notes_root / "racy" / f"{slug}.md").symlink_to(victim)

    with pytest.raises(OcrIngestError) as exc_info:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="racy",
            before_replace_hook=swap_target_to_symlink,
        )
    assert exc_info.value.code == UNSAFE_DEST
    assert exc_info.value.exit_code == 1
    assert victim.read_bytes() == b"victim untouched\n"
    # No lingering temp files in dest or note-meta
    assert [p.name for p in (notes_root / "racy").iterdir()] == [f"{slug}.md"]
    assert list((vault / "note-meta").iterdir()) == []
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()
    assert read_ledger(candidates_dir) == []


def test_toctou_hook_catches_human_edit_race(tmp_path: Path) -> None:
    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    _stage_candidate(candidates_dir, SAMPLE_CID_1, title="Race Human Edit")
    slug = make_slug("Race Human Edit", SAMPLE_CID_1)
    human_content = b"# Concurrent human note\n"

    def write_concurrent_human_note() -> None:
        (notes_root / "racy" / f"{slug}.md").write_bytes(human_content)

    with pytest.raises(OcrIngestError) as exc_info:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="racy",
            before_replace_hook=write_concurrent_human_note,
        )
    assert exc_info.value.code == TARGET_MODIFIED
    assert exc_info.value.exit_code == 1
    assert (notes_root / "racy" / f"{slug}.md").read_bytes() == human_content
    assert [p.name for p in (notes_root / "racy").iterdir()] == [f"{slug}.md"]
    assert list((vault / "note-meta").iterdir()) == []
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()
    assert read_ledger(candidates_dir) == []


def test_toctou_hook_catches_dest_dir_symlink_swap(tmp_path: Path) -> None:
    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    outside = tmp_path / "outside"
    notes_root.mkdir()
    vault.mkdir()
    outside.mkdir()

    _stage_candidate(candidates_dir, SAMPLE_CID_1, title="Race Dir Swap")

    def swap_dest_dir() -> None:
        dest_dir = notes_root / "racy"
        moved = tmp_path / "racy_moved"
        dest_dir.rename(moved)
        dest_dir.symlink_to(outside)

    with pytest.raises(OcrIngestError) as exc_info:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="racy",
            before_replace_hook=swap_dest_dir,
        )
    assert exc_info.value.code == UNSAFE_DEST
    assert exc_info.value.exit_code == 1
    assert list(outside.iterdir()) == []
    assert list((vault / "note-meta").iterdir()) == []
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()
    assert read_ledger(candidates_dir) == []


@pytest.mark.parametrize(
    ("label", "frontmatter_yaml"),
    [
        (
            "null",
            f"title: Bad Privacy\nsource_sha256: {SAMPLE_SOURCE_SHA_1}\nprivacy: null",
        ),
        (
            "empty",
            f'title: Bad Privacy\nsource_sha256: {SAMPLE_SOURCE_SHA_1}\nprivacy: ""',
        ),
        (
            "whitespace",
            f'title: Bad Privacy\nsource_sha256: {SAMPLE_SOURCE_SHA_1}\nprivacy: "   "',
        ),
        (
            "int",
            f"title: Bad Privacy\nsource_sha256: {SAMPLE_SOURCE_SHA_1}\nprivacy: 123",
        ),
        (
            "bool",
            f"title: Bad Privacy\nsource_sha256: {SAMPLE_SOURCE_SHA_1}\nprivacy: true",
        ),
        (
            "list",
            f"title: Bad Privacy\nsource_sha256: {SAMPLE_SOURCE_SHA_1}\nprivacy: [shared]",
        ),
        (
            "dict",
            f"title: Bad Privacy\nsource_sha256: {SAMPLE_SOURCE_SHA_1}\nprivacy: {{k: shared}}",
        ),
        (
            "missing",
            f"title: Bad Privacy\nsource_sha256: {SAMPLE_SOURCE_SHA_1}",
        ),
        (
            "unknown",
            f"title: Bad Privacy\nsource_sha256: {SAMPLE_SOURCE_SHA_1}\nprivacy: secret",
        ),
    ],
)
def test_invalid_candidate_privacy_matrix_fails_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    label: str,
    frontmatter_yaml: str,
) -> None:
    del label
    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    _stage_candidate(
        candidates_dir,
        SAMPLE_CID_1,
        raw_frontmatter_override=frontmatter_yaml,
    )

    rc = main(
        [
            "approve",
            SAMPLE_CID_1,
            "--candidates-dir",
            str(candidates_dir),
            "--notes-root",
            str(notes_root),
            "--vault",
            str(vault),
            "--dest",
            "courses/week-01",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert captured.err == f"error: {INVALID_CANDIDATE}\n"

    # Nothing written anywhere (including no .ledger.lock)
    assert list(notes_root.iterdir()) == []
    assert list(vault.iterdir()) == []
    assert not (candidates_dir / LOCK_FILENAME).exists()
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()
    assert read_ledger(candidates_dir) == []


def test_invalid_candidate_id_missing_and_malformed_candidate(tmp_path: Path) -> None:
    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    # Invalid candidate ID -> invalid_id (exit 2)
    with pytest.raises(OcrIngestError) as exc_bad_id:
        approve_candidate(
            "../bad-id",
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="courses",
        )
    assert exc_bad_id.value.code == INVALID_ID
    assert exc_bad_id.value.exit_code == 2
    assert not candidates_dir.exists()

    # Missing candidate (and missing candidates_dir does not get created) -> not_found (exit 1)
    with pytest.raises(OcrIngestError) as exc_missing:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="courses",
        )
    assert exc_missing.value.code == NOT_FOUND
    assert exc_missing.value.exit_code == 1
    assert not candidates_dir.exists()

    # Existing candidates_dir but missing cid -> not_found (exit 1), no lock file created
    candidates_dir.mkdir()
    with pytest.raises(OcrIngestError) as exc_missing2:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="courses",
        )
    assert exc_missing2.value.code == NOT_FOUND
    assert exc_missing2.value.exit_code == 1
    assert not (candidates_dir / LOCK_FILENAME).exists()

    # Symlinked candidate directory -> unsafe_candidate (exit 1), no lock file created
    forged = tmp_path / "forged_cand"
    forged.mkdir()
    (forged / "note.md").write_text("---\ntitle: Forged\n---\nBody\n", encoding="utf-8")
    (candidates_dir / SAMPLE_CID_2).symlink_to(forged)
    with pytest.raises(OcrIngestError) as exc_sym_cand:
        approve_candidate(
            SAMPLE_CID_2,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="courses",
        )
    assert exc_sym_cand.value.code == UNSAFE_CANDIDATE
    assert exc_sym_cand.value.exit_code == 1
    assert list(notes_root.iterdir()) == []
    assert list(vault.iterdir()) == []
    assert not (candidates_dir / LOCK_FILENAME).exists()

    # Candidate missing source_sha256 -> invalid_candidate (exit 1)
    _stage_candidate(
        candidates_dir,
        SAMPLE_CID_1,
        raw_frontmatter_override="title: Missing Sha\nprivacy: local-private",
    )
    with pytest.raises(OcrIngestError) as exc_bad_cand:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="courses",
        )
    assert exc_bad_cand.value.code == INVALID_CANDIDATE
    assert exc_bad_cand.value.exit_code == 1
    assert list(notes_root.iterdir()) == []
    assert list(vault.iterdir()) == []
    assert not (candidates_dir / LOCK_FILENAME).exists()


def test_c1_same_title_different_source_and_supersedes_authorization(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """C1: source identity requires matching source_sha256 or --allow-supersede + supersedes."""

    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    # 1. Approve X to dest a
    raw_x = _stage_candidate(
        candidates_dir,
        SAMPLE_CID_1,
        title="Collision Study Note",
        privacy="local-private",
        source_sha256=SAMPLE_SOURCE_SHA_1,
        body="\nOriginal X body.\n",
        write_candidate_json=True,
    )
    res_x = approve_candidate(
        SAMPLE_CID_1,
        candidates_dir=candidates_dir,
        notes_root=notes_root,
        vault=vault,
        dest="a",
    )
    rel_p = res_x["path"]
    assert "replaces" not in res_x
    note_p = notes_root / rel_p
    sidecar_p = vault / res_x["sidecar"]
    sidecar_x_before = sidecar_p.read_bytes()
    ledger_before = (candidates_dir / LEDGER_FILENAME).read_bytes()

    # 2. Different source Y with same title, no supersedes -> target_exists (exit 1, no replaces=)
    _stage_candidate(
        candidates_dir,
        SAMPLE_CID_2,
        title="Collision Study Note",
        privacy="shared",
        source_sha256=SAMPLE_SOURCE_SHA_2,
        body="\nDifferent source Y body.\n",
        write_candidate_json=True,
    )
    rc_diff = main(
        [
            "approve",
            SAMPLE_CID_2,
            "--candidates-dir",
            str(candidates_dir),
            "--notes-root",
            str(notes_root),
            "--vault",
            str(vault),
            "--dest",
            "a",
        ]
    )
    cap_diff = capsys.readouterr()
    assert rc_diff == 1
    assert cap_diff.out == ""
    assert cap_diff.err == f"error: {TARGET_EXISTS}\n"
    assert note_p.read_bytes() == raw_x
    assert sidecar_p.read_bytes() == sidecar_x_before
    assert (candidates_dir / LEDGER_FILENAME).read_bytes() == ledger_before
    assert (candidates_dir / SAMPLE_CID_2 / "note.md").is_file()

    # 3. Same candidate Y with tampered supersedes=P, WITHOUT --allow-supersede ->
    #    target_exists with replaces=<P>
    cmeta_y = json.loads((candidates_dir / SAMPLE_CID_2 / "candidate.json").read_text())
    cmeta_y["supersedes"] = rel_p
    (candidates_dir / SAMPLE_CID_2 / "candidate.json").write_text(
        json.dumps(cmeta_y, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    rc_tampered = main(
        [
            "approve",
            SAMPLE_CID_2,
            "--candidates-dir",
            str(candidates_dir),
            "--notes-root",
            str(notes_root),
            "--vault",
            str(vault),
            "--dest",
            "a",
        ]
    )
    cap_tampered = capsys.readouterr()
    assert rc_tampered == 1
    assert cap_tampered.out == ""
    assert cap_tampered.err == f"error: {TARGET_EXISTS} replaces={rel_p}\n"
    assert note_p.read_bytes() == raw_x
    assert sidecar_p.read_bytes() == sidecar_x_before
    assert (candidates_dir / LEDGER_FILENAME).read_bytes() == ledger_before

    # 4. Same candidate Y WITH --allow-supersede -> replaces P, stdout includes replaces: P
    rc_allow = main(
        [
            "approve",
            SAMPLE_CID_2,
            "--candidates-dir",
            str(candidates_dir),
            "--notes-root",
            str(notes_root),
            "--vault",
            str(vault),
            "--dest",
            "a",
            "--allow-supersede",
        ]
    )
    cap_allow = capsys.readouterr()
    assert rc_allow == 0
    assert cap_allow.err == ""
    out_allow = json.loads(cap_allow.out)
    assert out_allow["replaces"] == rel_p
    assert out_allow["path"] == rel_p
    assert out_allow["privacy"] == "shared"
    records = read_ledger(candidates_dir)
    assert records[-1]["source_sha256"] == SAMPLE_SOURCE_SHA_2

    # 5. Same-source --force WITH supersedes=P succeeds without --allow-supersede and emits replaces
    raw_y2 = _stage_candidate(
        candidates_dir,
        SAMPLE_CID_2,
        title="Collision Study Note",
        privacy="public",
        source_sha256=SAMPLE_SOURCE_SHA_2,
        body="\nSame source Y v2 body.\n",
        supersedes=rel_p,
        write_candidate_json=True,
    )
    res_y2 = approve_candidate(
        SAMPLE_CID_2,
        candidates_dir=candidates_dir,
        notes_root=notes_root,
        vault=vault,
        dest="a",
    )
    assert res_y2["replaces"] == rel_p
    assert note_p.read_bytes() == raw_y2

    # 6. Same-source --force WITHOUT supersedes in candidate.json still replaces P
    raw_y3 = _stage_candidate(
        candidates_dir,
        SAMPLE_CID_2,
        title="Collision Study Note",
        privacy="local-private",
        source_sha256=SAMPLE_SOURCE_SHA_2,
        body="\nSame source Y v3 body (no supersedes).\n",
        write_candidate_json=True,
    )
    res_y3 = approve_candidate(
        SAMPLE_CID_2,
        candidates_dir=candidates_dir,
        notes_root=notes_root,
        vault=vault,
        dest="a",
    )
    # M-1 (r2): every replacement names the replaced path, supersedes or not.
    assert res_y3["replaces"] == rel_p
    assert note_p.read_bytes() == raw_y3


def test_c2_before_ledger_recovery_list_warning_and_publish_conflict(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C2 + Decision 1: before_ledger interruption -> list warns (ro) -> retry or conflict."""

    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    raw_note = _stage_candidate(
        candidates_dir,
        SAMPLE_CID_1,
        title="Crash Recovery Note",
        privacy="shared",
        source_sha256=SAMPLE_SOURCE_SHA_1,
        body="\nSynthetic recovery body.\n",
        write_candidate_json=True,
    )

    # Trigger before_ledger failpoint (only active with MEMFW_TESTING=1)
    monkeypatch.setenv("MEMFW_TESTING", "1")
    monkeypatch.setenv("MEMFW_TEST_FAIL_OCR_APPROVE", "before_ledger")
    rc_fail = main(
        [
            "approve",
            SAMPLE_CID_1,
            "--candidates-dir",
            str(candidates_dir),
            "--notes-root",
            str(notes_root),
            "--vault",
            str(vault),
            "--dest",
            "recover",
        ]
    )
    cap_fail = capsys.readouterr()
    assert rc_fail == 1
    assert cap_fail.out == ""
    assert cap_fail.err == "error: internal_error\n"
    assert read_ledger(candidates_dir) == []
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()

    # Clear failpoint; list --json warns publish_incomplete and modifies NOTHING
    monkeypatch.delenv("MEMFW_TEST_FAIL_OCR_APPROVE", raising=False)
    before_list_cands = _snapshot_tree(candidates_dir)
    before_list_notes = _snapshot_tree(notes_root)
    before_list_vault = _snapshot_tree(vault)

    rc_list = main(["list", "--candidates-dir", str(candidates_dir), "--json"])
    cap_list = capsys.readouterr()
    assert rc_list == 0
    assert cap_list.err == f"warning: publish_incomplete {SAMPLE_CID_1}\n"
    assert [item["id"] for item in json.loads(cap_list.out)] == [SAMPLE_CID_1]
    assert _snapshot_tree(candidates_dir) == before_list_cands
    assert _snapshot_tree(notes_root) == before_list_notes
    assert _snapshot_tree(vault) == before_list_vault

    # Tamper with target note -> approve MUST stop with publish_conflict and touch nothing
    slug = make_slug("Crash Recovery Note", SAMPLE_CID_1)
    target_note = notes_root / "recover" / f"{slug}.md"
    original_disk_note = target_note.read_bytes()
    assert original_disk_note == raw_note
    target_note.write_bytes(original_disk_note + b"\nManual edit during crash window.\n")
    snap_conflict_cands = _snapshot_tree(candidates_dir)
    snap_conflict_notes = _snapshot_tree(notes_root)
    snap_conflict_vault = _snapshot_tree(vault)

    rc_conflict = main(
        [
            "approve",
            SAMPLE_CID_1,
            "--candidates-dir",
            str(candidates_dir),
            "--notes-root",
            str(notes_root),
            "--vault",
            str(vault),
            "--dest",
            "recover",
        ]
    )
    cap_conflict = capsys.readouterr()
    assert rc_conflict == 1
    assert cap_conflict.out == ""
    assert cap_conflict.err == f"error: {PUBLISH_CONFLICT}\n"
    assert _snapshot_tree(candidates_dir) == snap_conflict_cands
    assert _snapshot_tree(notes_root) == snap_conflict_notes
    assert _snapshot_tree(vault) == snap_conflict_vault

    # Restore exact note bytes -> retry approve completes, backfills 1 ledger record, removes cand
    target_note.write_bytes(original_disk_note)
    rc_ok = main(
        [
            "approve",
            SAMPLE_CID_1,
            "--candidates-dir",
            str(candidates_dir),
            "--notes-root",
            str(notes_root),
            "--vault",
            str(vault),
            "--dest",
            "recover",
        ]
    )
    cap_ok = capsys.readouterr()
    assert rc_ok == 0
    assert cap_ok.err == ""
    res_ok = json.loads(cap_ok.out)
    assert res_ok["status"] == "approved"
    assert not (candidates_dir / SAMPLE_CID_1).exists()
    assert not (candidates_dir / f".publish-{SAMPLE_CID_1}.json").exists()
    records = read_ledger(candidates_dir)
    assert len(records) == 1
    assert records[0]["id"] == SAMPLE_CID_1

    # Catalog reflects candidate privacy
    catalog_builder_cls, export_bytes = _load_catalog_api()
    db = vault / "catalog.sqlite3"
    catalog_builder_cls(vault, notes_root=notes_root).build(db)
    exported = json.loads(export_bytes(db).decode("utf-8"))
    by_ref = {obj["ref"]: obj for obj in exported["objects"]}
    assert by_ref[f"kh:{res_ok['path']}"]["privacy"] == "shared"


def test_c2_replace_failure_restores_old_note_and_sidecar_and_after_ledger_dedups(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C2: replace failure before commit restores old note + sidecar; after_ledger retry dedups."""

    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    # Initial approve with privacy=public
    raw_v1 = _stage_candidate(
        candidates_dir,
        SAMPLE_CID_1,
        title="Rollback Test Note",
        privacy="public",
        source_sha256=SAMPLE_SOURCE_SHA_1,
        body="\nOld public body.\n",
        write_candidate_json=True,
    )
    res_v1 = approve_candidate(
        SAMPLE_CID_1,
        candidates_dir=candidates_dir,
        notes_root=notes_root,
        vault=vault,
        dest="roll",
    )
    note_file = notes_root / res_v1["path"]
    sidecar_file = vault / res_v1["sidecar"]
    old_sidecar_bytes = sidecar_file.read_bytes()
    ledger_v1 = (candidates_dir / LEDGER_FILENAME).read_bytes()

    # Stage same-source v2 with privacy=local-private
    raw_v2 = _stage_candidate(
        candidates_dir,
        SAMPLE_CID_1,
        title="Rollback Test Note",
        privacy="local-private",
        source_sha256=SAMPLE_SOURCE_SHA_1,
        body="\nNew local-private body.\n",
        supersedes=res_v1["path"],
        write_candidate_json=True,
    )

    # Test both after_note_rename and before_ledger rollback on replace
    monkeypatch.setenv("MEMFW_TESTING", "1")
    for stage in ("after_note_rename", "before_ledger"):
        monkeypatch.setenv("MEMFW_TEST_FAIL_OCR_APPROVE", stage)
        rc_fail = main(
            [
                "approve",
                SAMPLE_CID_1,
                "--candidates-dir",
                str(candidates_dir),
                "--notes-root",
                str(notes_root),
                "--vault",
                str(vault),
                "--dest",
                "roll",
            ]
        )
        cap_fail = capsys.readouterr()
        assert rc_fail == 1
        assert cap_fail.err == "error: internal_error\n"
        assert note_file.read_bytes() == raw_v1
        assert sidecar_file.read_bytes() == old_sidecar_bytes
        assert (candidates_dir / LEDGER_FILENAME).read_bytes() == ledger_v1
        assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()
        assert not (candidates_dir / f".publish-{SAMPLE_CID_1}.json").exists()

    # Catalog STILL lists old note as public
    catalog_builder_cls, export_bytes = _load_catalog_api()
    db_before = vault / "catalog-before.sqlite3"
    catalog_builder_cls(vault, notes_root=notes_root).build(db_before)
    exported_before = json.loads(export_bytes(db_before).decode("utf-8"))
    by_ref_before = {obj["ref"]: obj for obj in exported_before["objects"]}
    assert by_ref_before[f"kh:{res_v1['path']}"]["privacy"] == "public"

    # Fail after_ledger -> retry must clean up without duplicating ledger record
    monkeypatch.setenv("MEMFW_TEST_FAIL_OCR_APPROVE", "after_ledger")
    rc_after = main(
        [
            "approve",
            SAMPLE_CID_1,
            "--candidates-dir",
            str(candidates_dir),
            "--notes-root",
            str(notes_root),
            "--vault",
            str(vault),
            "--dest",
            "roll",
        ]
    )
    assert rc_after == 1
    capsys.readouterr()
    assert len(read_ledger(candidates_dir)) == 2
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()

    # Without MEMFW_TESTING=1, failpoint env var is ignored and retry finishes cleanly
    monkeypatch.delenv("MEMFW_TESTING", raising=False)
    rc_finish = main(
        [
            "approve",
            SAMPLE_CID_1,
            "--candidates-dir",
            str(candidates_dir),
            "--notes-root",
            str(notes_root),
            "--vault",
            str(vault),
            "--dest",
            "roll",
        ]
    )
    cap_finish = capsys.readouterr()
    assert rc_finish == 0
    assert cap_finish.err == ""
    assert json.loads(cap_finish.out)["replaces"] == res_v1["path"]
    assert note_file.read_bytes() == raw_v2
    assert not (candidates_dir / SAMPLE_CID_1).exists()
    assert len(read_ledger(candidates_dir)) == 2


def test_i7_prelock_refusals_preserve_empty_0755_candidates_dir_and_leave_no_lock(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """I7: refusals on existing 0755 candidates_dir leave mode untouched and create no lock."""

    import stat as stat_mod

    cdir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    cdir.mkdir()
    os.chmod(cdir, 0o755)
    notes_root.mkdir()
    vault.mkdir()

    mode_before = stat_mod.S_IMODE(os.lstat(cdir).st_mode)
    assert mode_before == 0o755
    snap_before = _snapshot_tree(tmp_path)

    # 1. approve missing cid
    rc1 = main(
        [
            "approve",
            SAMPLE_CID_1,
            "--candidates-dir",
            str(cdir),
            "--notes-root",
            str(notes_root),
            "--vault",
            str(vault),
            "--dest",
            "sub",
        ]
    )
    cap1 = capsys.readouterr()
    assert rc1 == 1 and cap1.err == "error: not_found\n"
    assert stat_mod.S_IMODE(os.lstat(cdir).st_mode) == 0o755
    assert _snapshot_tree(tmp_path) == snap_before

    # 2. reject missing cid
    rc2 = main(["reject", SAMPLE_CID_1, "--candidates-dir", str(cdir)])
    cap2 = capsys.readouterr()
    assert rc2 == 1 and cap2.err == "error: not_found\n"
    assert stat_mod.S_IMODE(os.lstat(cdir).st_mode) == 0o755
    assert _snapshot_tree(tmp_path) == snap_before

    # 3. approve invalid id
    rc3 = main(
        [
            "approve",
            "_trash",
            "--candidates-dir",
            str(cdir),
            "--notes-root",
            str(notes_root),
            "--vault",
            str(vault),
            "--dest",
            "sub",
        ]
    )
    cap3 = capsys.readouterr()
    assert rc3 == 2 and cap3.err == "error: invalid_id\n"
    assert stat_mod.S_IMODE(os.lstat(cdir).st_mode) == 0o755
    assert _snapshot_tree(tmp_path) == snap_before

    # 4. reject invalid id
    rc4 = main(["reject", "../forged", "--candidates-dir", str(cdir)])
    cap4 = capsys.readouterr()
    assert rc4 == 2 and cap4.err == "error: invalid_id\n"
    assert stat_mod.S_IMODE(os.lstat(cdir).st_mode) == 0o755
    assert _snapshot_tree(tmp_path) == snap_before
    assert not (cdir / LOCK_FILENAME).exists()


def test_i4_approve_creates_note_meta_0700_and_sidecar_0600_under_umask(tmp_path: Path) -> None:
    """I4: vault/note-meta is created 0700 and sidecar 0600 even with umask 0022."""

    import stat as stat_mod

    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()
    os.chmod(vault, 0o755)

    _stage_candidate(candidates_dir, SAMPLE_CID_1, title="Perm Note")
    old_umask = os.umask(0o022)
    try:
        res = approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="sec",
        )
    finally:
        os.umask(old_umask)

    assert stat_mod.S_IMODE(os.lstat(vault).st_mode) == 0o755
    assert stat_mod.S_IMODE(os.lstat(vault / "note-meta").st_mode) == 0o700
    assert stat_mod.S_IMODE(os.lstat(vault / res["sidecar"]).st_mode) == 0o600


def test_i9_writerless_fifo_targets_fail_immediately_without_blocking(tmp_path: Path) -> None:
    """I9: writerless FIFOs at target note, sidecar, or candidate fail nonblocking."""

    import time

    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    # 1. FIFO at target note path -> unsafe_dest immediately
    _stage_candidate(candidates_dir, SAMPLE_CID_1, title="Fifo Note")
    slug = make_slug("Fifo Note", SAMPLE_CID_1)
    (notes_root / "pipe").mkdir()
    os.mkfifo(notes_root / "pipe" / f"{slug}.md")

    t0 = time.monotonic()
    with pytest.raises(OcrIngestError) as exc1:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="pipe",
        )
    assert time.monotonic() - t0 < 1.0
    assert exc1.value.code == UNSAFE_DEST
    assert exc1.value.exit_code == 1

    # 2. FIFO at sidecar path -> unsafe_vault immediately
    rel = note_rel_path(("pipe2",), slug)
    rel_sha = hashlib.sha256(rel.encode("utf-8")).hexdigest()
    (vault / "note-meta").mkdir(mode=0o700)
    os.mkfifo(vault / "note-meta" / f"{rel_sha}.md")

    t1 = time.monotonic()
    with pytest.raises(OcrIngestError) as exc2:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="pipe2",
        )
    assert time.monotonic() - t1 < 1.0
    assert exc2.value.code == UNSAFE_VAULT
    assert exc2.value.exit_code == 1

    # 3. FIFO at candidate note.md -> unsafe_candidate immediately
    fifo_cand = candidates_dir / SAMPLE_CID_2
    fifo_cand.mkdir(mode=0o700)
    os.mkfifo(fifo_cand / "note.md")
    t2 = time.monotonic()
    with pytest.raises(OcrIngestError) as exc3:
        approve_candidate(
            SAMPLE_CID_2,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="pipe3",
        )
    assert time.monotonic() - t2 < 1.0
    assert exc3.value.code == UNSAFE_CANDIDATE
    assert exc3.value.exit_code == 1


def test_decision2_approve_rejects_all_four_queue_notes_overlaps_zero_writes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Decision 2: equal, child, parent, and symlink-to-child queues fail queue_overlaps_notes."""

    notes_root = tmp_path / "notes"
    notes_root.mkdir()
    vault = tmp_path / "vault"
    vault.mkdir()
    sym_queue = tmp_path / "sym_queue"
    sym_queue.symlink_to(notes_root / "queue")

    for bad_candidates_dir in (notes_root, notes_root / "queue", tmp_path, sym_queue):
        snap_before = _snapshot_tree(tmp_path)
        rc = main(
            [
                "approve",
                SAMPLE_CID_1,
                "--candidates-dir",
                str(bad_candidates_dir),
                "--notes-root",
                str(notes_root),
                "--vault",
                str(vault),
                "--dest",
                "sub",
            ]
        )
        cap = capsys.readouterr()
        assert rc == 1
        assert cap.out == ""
        assert cap.err == "error: queue_overlaps_notes\n"
        assert _snapshot_tree(tmp_path) == snap_before

    # Moving queue outside notes_root succeeds cleanly
    good_q = tmp_path / "good_queue"
    _stage_candidate(good_q, SAMPLE_CID_1, title="Outside Queue Note")
    res = approve_candidate(
        SAMPLE_CID_1,
        candidates_dir=good_q,
        notes_root=notes_root,
        vault=vault,
        dest="sub",
    )
    assert res["status"] == "approved"


def test_i8_after_final_check_target_created_and_modified_races_protected(
    tmp_path: Path,
) -> None:
    """I8: atomic os.link prevents overwriting newly appeared files; recheck catches late edits."""

    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    # 1. Target created right AFTER final check -> os.link fails EEXIST -> TARGET_MODIFIED
    _stage_candidate(candidates_dir, SAMPLE_CID_1, title="Atomic Link Race")
    slug = make_slug("Atomic Link Race", SAMPLE_CID_1)
    concurrent_bytes = b"# Created by external editor in race window\n"

    def create_target_late() -> None:
        (notes_root / "race" / f"{slug}.md").write_bytes(concurrent_bytes)

    with pytest.raises(OcrIngestError) as exc_create:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="race",
            after_final_check_hook=create_target_late,
        )
    assert exc_create.value.code == TARGET_MODIFIED
    assert exc_create.value.exit_code == 1
    assert (notes_root / "race" / f"{slug}.md").read_bytes() == concurrent_bytes
    assert [p.name for p in (notes_root / "race").iterdir()] == [f"{slug}.md"]
    assert list((vault / "note-meta").iterdir()) == []
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()
    assert not (candidates_dir / f".publish-{SAMPLE_CID_1}.json").exists()

    # 2. Existing approved target modified right AFTER final check -> TARGET_MODIFIED
    _stage_candidate(
        candidates_dir,
        SAMPLE_CID_2,
        title="Late Edit Replace",
        source_sha256=SAMPLE_SOURCE_SHA_2,
        body="\nv1\n",
    )
    res_v1 = approve_candidate(
        SAMPLE_CID_2,
        candidates_dir=candidates_dir,
        notes_root=notes_root,
        vault=vault,
        dest="race2",
    )
    target_v2 = notes_root / res_v1["path"]
    _stage_candidate(
        candidates_dir,
        SAMPLE_CID_2,
        title="Late Edit Replace",
        source_sha256=SAMPLE_SOURCE_SHA_2,
        body="\nv2\n",
    )
    late_human_edit = b"# Late human edit right before os.replace\n"

    def mutate_target_late() -> None:
        target_v2.write_bytes(late_human_edit)

    with pytest.raises(OcrIngestError) as exc_edit:
        approve_candidate(
            SAMPLE_CID_2,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="race2",
            after_final_check_hook=mutate_target_late,
        )
    assert exc_edit.value.code == TARGET_MODIFIED
    assert exc_edit.value.exit_code == 1
    assert target_v2.read_bytes() == late_human_edit


def test_i8_cross_queue_concurrent_approve_same_target_exactly_one_wins(tmp_path: Path) -> None:
    """I8: two separate queues approving same target concurrently serialize; one wins cleanly."""

    import threading

    queue_a = tmp_path / "queue_a"
    queue_b = tmp_path / "queue_b"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    raw_a = _stage_candidate(
        queue_a,
        SAMPLE_CID_1,
        title="Shared Target Title",
        privacy="local-private",
        source_sha256=SAMPLE_SOURCE_SHA_1,
        body="\nQueue A body.\n",
    )
    raw_b = _stage_candidate(
        queue_b,
        SAMPLE_CID_2,
        title="Shared Target Title",
        privacy="shared",
        source_sha256=SAMPLE_SOURCE_SHA_2,
        body="\nQueue B body.\n",
    )

    barrier = threading.Barrier(2)
    outcomes: dict[str, Any] = {}

    def worker(label: str, qdir: Path, cid: str) -> None:
        barrier.wait()
        try:
            outcomes[label] = approve_candidate(
                cid,
                candidates_dir=qdir,
                notes_root=notes_root,
                vault=vault,
                dest="concurrent",
            )
        except OcrIngestError as exc:
            outcomes[label] = exc

    t1 = threading.Thread(target=worker, args=("a", queue_a, SAMPLE_CID_1))
    t2 = threading.Thread(target=worker, args=("b", queue_b, SAMPLE_CID_2))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    wins = [k for k, v in outcomes.items() if isinstance(v, dict)]
    losses = [k for k, v in outcomes.items() if isinstance(v, OcrIngestError)]
    assert len(wins) == 1
    assert len(losses) == 1

    winner = wins[0]
    loser = losses[0]
    assert outcomes[loser].code == TARGET_MODIFIED
    assert outcomes[loser].exit_code == 1

    slug = make_slug("Shared Target Title", SAMPLE_CID_1)
    assert [p.name for p in (notes_root / "concurrent").iterdir()] == [f"{slug}.md"]
    expected_bytes = raw_a if winner == "a" else raw_b
    assert (notes_root / "concurrent" / f"{slug}.md").read_bytes() == expected_bytes
    loser_q = queue_b if winner == "a" else queue_a
    loser_cid = SAMPLE_CID_2 if winner == "a" else SAMPLE_CID_1
    assert (loser_q / loser_cid / "note.md").is_file()


def test_approve_cli_omitting_dest_exits_2_invalid_config_while_empty_dest_exits_1(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Omitting --dest is a usage/config error (exit 2); --dest '' is unsafe_dest (exit 1)."""

    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()
    _stage_candidate(candidates_dir, SAMPLE_CID_1)

    rc_omit = main(
        [
            "approve",
            SAMPLE_CID_1,
            "--candidates-dir",
            str(candidates_dir),
            "--notes-root",
            str(notes_root),
            "--vault",
            str(vault),
        ]
    )
    cap_omit = capsys.readouterr()
    assert rc_omit == 2
    assert cap_omit.out == ""
    assert cap_omit.err == "error: invalid_config\n"

    rc_empty = main(
        [
            "approve",
            SAMPLE_CID_1,
            "--candidates-dir",
            str(candidates_dir),
            "--notes-root",
            str(notes_root),
            "--vault",
            str(vault),
            "--dest",
            "",
        ]
    )
    cap_empty = capsys.readouterr()
    assert rc_empty == 1
    assert cap_empty.out == ""
    assert cap_empty.err == "error: unsafe_dest\n"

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
    CANDIDATE_NOT_FOUND,
    INVALID_CANDIDATE,
    INVALID_CANDIDATE_ID,
    INVALID_PRIVACY,
    TARGET_MODIFIED,
    UNSAFE_DEST,
    OcrIngestError,
)
from memfw_adapter_ocr_ingest.ledger import LEDGER_FILENAME, read_ledger  # noqa: E402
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
SAMPLE_SOURCE_SHA_1 = "a" * 64
SAMPLE_SOURCE_SHA_2 = "b" * 64
SAMPLE_SOURCE_SHA_3 = "c" * 64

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
        SAMPLE_CID_2,
        title="Reingestable Paper",
        privacy="shared",
        source_sha256=SAMPLE_SOURCE_SHA_1,
        body="\nVersion 2 improved OCR output.\n",
    )
    res_v2 = approve_candidate(
        SAMPLE_CID_2,
        candidates_dir=candidates_dir,
        notes_root=notes_root,
        vault=vault,
        dest="papers",
    )

    assert res_v2["path"] == res_v1["path"]
    assert res_v2["sidecar"] == res_v1["sidecar"]
    assert res_v2["privacy"] == "shared"
    assert (notes_root / res_v2["path"]).read_bytes() == raw_v2
    assert not (candidates_dir / SAMPLE_CID_2).exists()

    sidecar_meta = yaml.safe_load(
        (vault / res_v2["sidecar"]).read_text(encoding="utf-8").split("---\n")[1]
    )
    assert sidecar_meta["privacy"] == "shared"
    assert sidecar_meta["tenant"] == ""
    assert sidecar_meta["path"] == res_v2["path"]

    records = read_ledger(candidates_dir)
    assert len(records) == 2
    assert [r["id"] for r in records] == [SAMPLE_CID_1, SAMPLE_CID_2]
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
        SAMPLE_CID_2,
        title="Editable Study Guide",
        privacy="shared",
        source_sha256=SAMPLE_SOURCE_SHA_1,
        body="\nFresh OCR body v2.\n",
    )
    ledger_before = (candidates_dir / LEDGER_FILENAME).read_bytes()

    rc = main(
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
            "guides",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert json.loads(captured.err) == {"reason": TARGET_MODIFIED}

    # Nothing modified anywhere
    assert target_file.read_bytes() == human_edited
    assert sidecar_file.read_bytes() == sidecar_before
    assert (candidates_dir / SAMPLE_CID_2 / "note.md").is_file()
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
    assert exc_info.value.exit_code == 2
    assert _snapshot_tree(notes_root) == notes_before
    assert _snapshot_tree(vault) == vault_before
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()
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
    assert exc_info.value.exit_code == 2
    assert list(outside.iterdir()) == []
    assert list(vault.iterdir()) == []
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()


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
    assert exc_info.value.exit_code == 2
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
    assert exc_info.value.exit_code == 2
    assert outside_target.read_bytes() == b"original victim content\n"
    assert not (vault / "note-meta").exists()
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()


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
    assert exc_info.value.code == UNSAFE_DEST
    assert exc_info.value.exit_code == 2
    assert list(notes_root.iterdir()) == []
    assert list(outside_meta.iterdir()) == []
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()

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
    assert exc_info2.value.code == UNSAFE_DEST
    assert exc_info2.value.exit_code == 2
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
    assert exc_info.value.exit_code == 2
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
    assert exc_info.value.exit_code == 2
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
    assert rc == 2
    assert captured.out == ""
    assert json.loads(captured.err) == {"reason": INVALID_PRIVACY}

    # Nothing written outside candidates_dir
    assert list(notes_root.iterdir()) == []
    assert list(vault.iterdir()) == []
    assert (candidates_dir / SAMPLE_CID_1 / "note.md").is_file()
    assert read_ledger(candidates_dir) == []


def test_invalid_candidate_id_missing_and_malformed_candidate(tmp_path: Path) -> None:
    candidates_dir = tmp_path / "candidates"
    notes_root = tmp_path / "notes"
    vault = tmp_path / "vault"
    notes_root.mkdir()
    vault.mkdir()

    # Invalid candidate ID
    with pytest.raises(OcrIngestError) as exc_bad_id:
        approve_candidate(
            "../bad-id",
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="courses",
        )
    assert exc_bad_id.value.code == INVALID_CANDIDATE_ID
    assert exc_bad_id.value.exit_code == 2
    assert not candidates_dir.exists()

    # Missing candidate (and missing candidates_dir does not get created)
    with pytest.raises(OcrIngestError) as exc_missing:
        approve_candidate(
            SAMPLE_CID_1,
            candidates_dir=candidates_dir,
            notes_root=notes_root,
            vault=vault,
            dest="courses",
        )
    assert exc_missing.value.code == CANDIDATE_NOT_FOUND
    assert exc_missing.value.exit_code == 2
    assert not candidates_dir.exists()

    # Candidate missing source_sha256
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
    assert exc_bad_cand.value.exit_code == 2
    assert list(notes_root.iterdir()) == []
    assert list(vault.iterdir()) == []

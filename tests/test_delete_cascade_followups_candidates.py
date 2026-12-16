"""Canon TDD tests for M-9 candidate scan skipping rules (agy-g3f)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.ports.staging import trash_staged_file

_PROXY_VARS = ("http_proxy", "https_proxy", "all_proxy")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.delenv("MEMFW_CACHE_DIR", raising=False)
    return path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _cli(home: Path, *args: str, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("MEMFW_") and k.lower() not in _PROXY_VARS
    }
    env["HOME"] = str(home)
    binary = Path(sys.executable).with_name("memfw")
    return subprocess.run(
        [str(binary), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _setup_vault(tmp_path: Path) -> Repository:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.config_path.write_text(
        repo.config_path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )
    repo.add("Target", "target body", memory_id="m-del", privacy="public")
    repo.add("Other", "other body", memory_id="m-other", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    return repo


def _checks(report: dict[str, Any], store: str) -> list[dict[str, Any]]:
    return [c for c in report["checks"] if c["store"] == store]


def test_vault_ocr_root_is_skipped_while_regular_pending_candidate_is_marked(
    tmp_path: Path, home: Path
) -> None:
    repo = _setup_vault(tmp_path)
    ocr = repo.root / "_candidates" / "ocr"
    item = ocr / "a1b2c3d4e5f60718"
    item.mkdir(parents=True)
    ledger = ocr / "ledger.jsonl"
    ledger.write_text('{"id": "a1b2c3d4e5f60718"}\n', encoding="utf-8")
    ocr_note = item / "note.md"
    ocr_note.write_text(
        "---\ntitle: OCR Note\n---\n\nSee mem:m-del for details.\n", encoding="utf-8"
    )
    ocr_cand = item / "candidate.json"
    ocr_cand.write_text(json.dumps({"ref": "mem:m-del"}), encoding="utf-8")
    ocr_trash = ocr / "_trash" / "0f0e0d0c0b0a0908-20261201T000000Z" / "note.md"
    ocr_trash.parent.mkdir(parents=True)
    ocr_trash.write_text("---\ntitle: Trashed OCR\n---\n\nmem:m-del\n", encoding="utf-8")

    pending = repo.root / "_candidates" / "pending-1.md"
    pending.write_text(
        "---\nstatus: pending\nrelated:\n  - m-del\n---\n\nRegular candidate\n",
        encoding="utf-8",
    )

    ocr_files = (ledger, ocr_note, ocr_cand, ocr_trash)
    ocr_before = {p: _sha256(p) for p in ocr_files}

    deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
    assert deleted.returncode == 0, deleted.stderr
    assert deleted.stderr == ""
    assert {p: _sha256(p) for p in ocr_files} == ocr_before
    pending_text = pending.read_text(encoding="utf-8")
    assert "status: target-deleted" in pending_text
    assert "m-del" in pending_text

    residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    assert residue.returncode == 0, (residue.stdout, residue.stderr)
    assert residue.stderr == ""
    report = json.loads(residue.stdout)
    (cand_check,) = _checks(report, "candidates")
    assert cand_check["rows"] == {"pending": 0, "marked": 1, "unreadable": 0}
    assert "candidates" not in report["residue"]


def test_trash_at_any_depth_is_skipped_including_top_level_q3(tmp_path: Path, home: Path) -> None:
    repo = _setup_vault(tmp_path)
    nested_trash = repo.root / "_candidates" / "batch" / "_trash" / "old.md"
    nested_trash.parent.mkdir(parents=True)
    nested_trash.write_text("---\nstatus: pending\n---\n\nmem:m-del\n", encoding="utf-8")

    staged = repo.root / "_candidates" / "dream" / "run1" / "cand-1.json"
    staged.parent.mkdir(parents=True)
    staged.write_text(json.dumps({"status": "staged", "memory_ids": ["m-del"]}), encoding="utf-8")
    trashed_rel = trash_staged_file(repo.root, staged)
    assert trashed_rel is not None
    trashed = repo.root / trashed_rel
    assert trashed.parent == repo.root / "_candidates" / "_trash"

    before = {p: _sha256(p) for p in (nested_trash, trashed)}

    deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
    assert deleted.returncode == 0, deleted.stderr
    assert deleted.stderr == ""
    assert {p: _sha256(p) for p in (nested_trash, trashed)} == before

    residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    assert residue.returncode == 0, residue.stdout
    (cand_check,) = _checks(json.loads(residue.stdout), "candidates")
    assert cand_check["rows"] == {"pending": 0, "marked": 0, "unreadable": 0}


@pytest.mark.parametrize("kind", ["dangling-symlink", "directory"])
def test_ledger_jsonl_any_entry_type_skips_dir_without_opening(
    tmp_path: Path, home: Path, kind: str
) -> None:
    repo = _setup_vault(tmp_path)
    ocr = repo.root / "_candidates" / "ocr"
    ocr.mkdir(parents=True)
    ledger = ocr / "ledger.jsonl"
    if kind == "dangling-symlink":
        ledger.symlink_to(tmp_path / "does-not-exist.jsonl")
    else:
        ledger.mkdir()

    pending2 = ocr / "pending-2.md"
    pending2.write_text("---\nstatus: pending\n---\n\nmem:m-del\n", encoding="utf-8")
    before_p2 = _sha256(pending2)

    deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
    residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))

    assert deleted.returncode == 0, deleted.stderr
    assert deleted.stderr == ""
    assert _sha256(pending2) == before_p2
    assert residue.returncode == 0, residue.stdout
    (cand_check,) = _checks(json.loads(residue.stdout), "candidates")
    assert cand_check["rows"] == {"pending": 0, "marked": 0, "unreadable": 0}


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions enforced for a non-root user",
)
def test_ledger_jsonl_is_never_opened_or_read_during_cascade_and_residue(
    tmp_path: Path, home: Path
) -> None:
    from memfw.curation.residue import projection_residue
    from memfw.storage import cascade

    repo = _setup_vault(tmp_path)
    ocr = repo.root / "_candidates" / "ocr"
    ocr.mkdir(parents=True)
    ledger = ocr / "ledger.jsonl"
    ledger.write_text("secret\n", encoding="utf-8")
    ledger.chmod(0)
    pending2 = ocr / "pending-2.md"
    pending2.write_text("---\nstatus: pending\n---\n\nmem:m-del\n", encoding="utf-8")
    before_p2 = _sha256(pending2)
    try:
        report = cascade.cascade_delete(repo.root, "m-del", home=home)
        assert report.failed == []
        assert report.removed["candidates"] == 0
        assert _sha256(pending2) == before_p2
        res = projection_residue(repo.root, "m-del", home=home)
        (cand_check,) = _checks(res, "candidates")
        assert cand_check["rows"] == {"pending": 0, "marked": 0, "unreadable": 0}
    finally:
        ledger.chmod(0o600)


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions enforced for a non-root user",
)
def test_unlistable_candidate_subdir_still_fails_closed(tmp_path: Path, home: Path) -> None:
    repo = _setup_vault(tmp_path)
    ocr = repo.root / "_candidates" / "ocr"
    ocr.mkdir(parents=True)
    pending3 = ocr / "pending-3.md"
    pending3.write_text("---\nstatus: pending\n---\n\nmem:m-del\n", encoding="utf-8")
    before = _sha256(pending3)

    ocr.chmod(0)
    try:
        deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
        residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    finally:
        ocr.chmod(0o700)

    assert deleted.returncode == 0
    lines = deleted.stderr.strip().splitlines()
    assert len(lines) == 1
    assert "candidates" in lines[0]
    assert _sha256(pending3) == before

    assert residue.returncode == 1
    report = json.loads(residue.stdout)
    (cand_check,) = _checks(report, "candidates")
    assert cand_check["rows"]["unreadable"] >= 1
    assert "candidates" in report["residue"]


def test_non_ocr_similar_names_are_still_marked(tmp_path: Path, home: Path) -> None:
    repo = _setup_vault(tmp_path)
    batch = repo.root / "_candidates" / "batch"
    trash_upper = batch / "TRASH"
    trash_upper.mkdir(parents=True)
    (batch / "my_ledger.jsonl").write_text("not ocr root\n", encoding="utf-8")
    cand1 = batch / "c1.md"
    cand1.write_text("---\nstatus: pending\n---\n\nmem:m-del\n", encoding="utf-8")
    cand2 = trash_upper / "c2.md"
    cand2.write_text("---\nstatus: pending\n---\n\nmem:m-del\n", encoding="utf-8")

    deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
    assert deleted.returncode == 0, deleted.stderr
    assert deleted.stderr == ""
    assert "status: target-deleted" in cand1.read_text(encoding="utf-8")
    assert "status: target-deleted" in cand2.read_text(encoding="utf-8")

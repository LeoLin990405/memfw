"""0.8.3-a fix round 1, FR-1 (g3f audit I-1): the candidate scan root never skips itself.

The skip rule of ``fix-delete-cascade-followups`` applies to directories
*under* ``<vault>/_candidates/`` (``_trash`` at any depth, a directory directly
holding ``ledger.jsonl``). When the OCR ``candidates_dir`` is set to
``<vault>/_candidates`` itself, ``ledger.jsonl`` sits in the scan root; the root
must still be scanned (the v0.8.2 behaviour), so memfw's own pending candidates
are marked on delete and ``forget residue`` does not report a false ``clean``.

Ruling (planner, 2026-12-15): the scan root never takes part in the skip
decision; delete cascade and ``forget residue`` keep sharing one rule
(``cascade.candidate_files``). An OCR item placed in that misconfigured root is
therefore checked and marked like any other candidate, as in v0.8.2.
"""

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

_PROXY_VARS = ("http_proxy", "https_proxy", "all_proxy")
_CANDIDATE = "---\nstatus: pending\n---\n\nsee mem:m-del\n"
_OCR_NOTE = "---\ntitle: OCR synthetic\n---\n\nsee mem:m-del\n"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    for name in ("XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("MEMFW_CACHE_DIR", raising=False)
    return path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _cli(home: Path, *args: str, timeout: float = 180) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("MEMFW_") and not k.startswith("XDG_") and k.lower() not in _PROXY_VARS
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


def _root_ledger_layout(repo: Repository) -> dict[str, Path]:
    """OCR ``candidates_dir`` == ``<vault>/_candidates``: ``ledger.jsonl`` in the scan root."""

    base = repo.root / "_candidates"
    base.mkdir(exist_ok=True)
    (base / "ledger.jsonl").write_text('{"synthetic": true}\n', encoding="utf-8")
    files = {
        "pending-1": base / "pending-1.md",
        "dream/pending-2": base / "dream" / "pending-2.md",
        "ocr-note": base / "a1b2c3d4e5f60718" / "note.md",
    }
    for key, path in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_OCR_NOTE if key == "ocr-note" else _CANDIDATE, encoding="utf-8")
    return files


def _candidates_check(report: dict[str, Any]) -> dict[str, Any]:
    (check,) = [c for c in report["checks"] if c["store"] == "candidates"]
    return check


def _set_cascade_switch(repo: Repository, literal: str | None) -> str:
    """Write ``delete.cascade_derived: <literal>`` (None: key absent); return the old text."""

    original = repo.config_path.read_text(encoding="utf-8")
    if literal is not None:
        repo.config_path.write_text(
            original + f"delete:\n  cascade_derived: {literal}\n", encoding="utf-8"
        )
    return original


def test_scan_root_holding_ledger_still_yields_its_candidates(tmp_path: Path) -> None:
    """``candidate_files`` lists the root's own files when the root holds ``ledger.jsonl``."""

    from memfw.storage import cascade

    repo = _setup_vault(tmp_path)
    files = _root_ledger_layout(repo)

    listed = {path.resolve() for path in cascade.candidate_files(repo.root)}

    assert listed == {path.resolve() for path in files.values()}


def test_delete_marks_root_candidates_when_root_holds_ledger(tmp_path: Path, home: Path) -> None:
    """(a) Switch on: memfw's own pending candidates in the scan root are marked."""

    repo = _setup_vault(tmp_path)
    files = _root_ledger_layout(repo)
    ledger = repo.root / "_candidates" / "ledger.jsonl"
    ledger_before = _sha256(ledger)

    deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
    assert deleted.returncode == 0, deleted.stderr
    assert deleted.stderr == ""

    for key in ("pending-1", "dream/pending-2"):
        text = files[key].read_text(encoding="utf-8")
        assert "status: target-deleted" in text, (key, text)
        assert "m-del" in text
    # The OCR item in the misconfigured root is a candidate like any other (v0.8.2).
    assert "status: target-deleted" in files["ocr-note"].read_text(encoding="utf-8")
    # ``ledger.jsonl`` is not a candidate (``.jsonl``) and is never written.
    assert _sha256(ledger) == ledger_before

    residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    assert residue.returncode == 0, (residue.stdout, residue.stderr)
    report = json.loads(residue.stdout)
    assert _candidates_check(report)["rows"] == {"pending": 0, "marked": 3, "unreadable": 0}
    assert "candidates" not in report["residue"]
    assert report["clean"] is True


def test_residue_reports_root_candidates_left_by_a_closed_switch_delete(
    tmp_path: Path, home: Path
) -> None:
    """(b) Switch off for the delete, on again for residue: the root's pending count."""

    repo = _setup_vault(tmp_path)
    files = _root_ledger_layout(repo)
    before = {key: _sha256(path) for key, path in files.items()}

    original = _set_cascade_switch(repo, "false")
    deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
    repo.config_path.write_text(original, encoding="utf-8")
    assert deleted.returncode == 0, deleted.stderr
    assert {key: _sha256(path) for key, path in files.items()} == before

    residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    report = json.loads(residue.stdout)
    rows = _candidates_check(report)["rows"]
    # Three unsettled files reference the deleted id: all pending (fail closed).
    assert rows == {"pending": 3, "marked": 0, "unreadable": 0}
    assert "candidates" in report["residue"]
    assert report["clean"] is False
    assert residue.returncode == 1, (residue.stdout, residue.stderr)


def test_subdirectory_skips_still_apply_under_a_root_holding_ledger(
    tmp_path: Path, home: Path
) -> None:
    """(c) Guard: ``_candidates/ocr/ledger.jsonl`` and ``_trash`` subtrees stay skipped.

    Green before and after the fix; it fails a fix that stops skipping
    subdirectories along with the root.
    """

    from memfw.storage import cascade

    repo = _setup_vault(tmp_path)
    _root_ledger_layout(repo)
    base = repo.root / "_candidates"
    ocr = base / "ocr"
    (ocr / "b1b2c3d4e5f60718").mkdir(parents=True)
    skipped = {
        "ocr/ledger.jsonl": ocr / "ledger.jsonl",
        "ocr/item": ocr / "b1b2c3d4e5f60718" / "note.md",
        "ocr/pending": ocr / "pending-9.md",
        "batch/_trash": base / "batch" / "_trash" / "old.md",
        "_trash": base / "_trash" / "staged.md",
    }
    skipped["ocr/ledger.jsonl"].write_text("{}\n", encoding="utf-8")
    skipped["ocr/item"].write_text(_OCR_NOTE, encoding="utf-8")
    skipped["ocr/pending"].write_text(_CANDIDATE, encoding="utf-8")
    for key in ("batch/_trash", "_trash"):
        skipped[key].parent.mkdir(parents=True, exist_ok=True)
        skipped[key].write_text(_CANDIDATE, encoding="utf-8")
    before = {key: _sha256(path) for key, path in skipped.items()}

    listed = {path.resolve() for path in cascade.candidate_files(repo.root)}
    assert not listed & {path.resolve() for path in skipped.values()}

    deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
    assert deleted.returncode == 0, deleted.stderr
    assert {key: _sha256(path) for key, path in skipped.items()} == before

    residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    rows = _candidates_check(json.loads(residue.stdout))["rows"]
    # None of the skipped files is counted (they would be pending).
    assert rows["pending"] == 0

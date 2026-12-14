"""Canon TDD tests for cascade switch closed-state & default-state parity (agy-g3f)."""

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
from memfw.edges import projection_path
from memfw.index import MemoryIndex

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


def _setup_vault(tmp_path: Path, switch_literal: str | None) -> tuple[Repository, list[Path]]:
    repo = Repository(tmp_path / "vault")
    repo.init()
    extra = "legacy_privacy_default: public\n"
    if switch_literal is not None:
        extra += f"delete:\n  cascade_derived: {switch_literal}\n"
    repo.config_path.write_text(
        repo.config_path.read_text(encoding="utf-8") + extra, encoding="utf-8"
    )
    repo.add("Target", "target body", memory_id="m-del", privacy="public", about=["c-alpha"])
    repo.add("Ev", "ev body", memory_id="m-ev", privacy="public")
    repo.add("Keep", "keep body", memory_id="m-keep", privacy="public", related=["m-del"])
    MemoryIndex(repo.index_path).rebuild(repo)
    return repo, []


def _prepare(
    tmp_path: Path, home: Path, switch_literal: str | None, *, with_edges: bool = True
) -> tuple[Repository, Path | None, list[Path]]:
    repo, _ = _setup_vault(tmp_path, switch_literal)
    edge_db: Path | None = None
    if with_edges:
        res = _cli(home, "graph", "rebuild", "-r", str(repo.root))
        assert res.returncode == 0, res.stderr
        edge_db = projection_path(repo.root, home=home)

    ocr = repo.root / "_candidates" / "ocr"
    ocr.mkdir(parents=True)
    ledger = ocr / "ledger.jsonl"
    ledger.write_text("{}\n", encoding="utf-8")
    ocr_note = ocr / "note.md"
    ocr_note.write_text("---\ntitle: OCR\n---\n\nmem:m-del\n", encoding="utf-8")
    pending = repo.root / "_candidates" / "pending-1.md"
    pending.write_text("---\nstatus: pending\n---\n\nmem:m-del\n", encoding="utf-8")
    return repo, edge_db, [ledger, ocr_note, pending]


@pytest.mark.parametrize("false_literal", ["false", "no", "off", "False"])
@pytest.mark.parametrize("entrypoint", ["delete", "forget-run"])
def test_closed_state_leaves_edges_and_candidates_untouched_and_omits_edges_check(
    tmp_path: Path, home: Path, false_literal: str, entrypoint: str
) -> None:
    repo, edge_db, cand_files = _prepare(tmp_path, home, false_literal)
    assert edge_db is not None
    watched = [edge_db, *cand_files]
    before = {p: _sha256(p) for p in watched}

    if entrypoint == "delete":
        deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
        assert deleted.returncode == 0, deleted.stderr
        assert deleted.stdout == "Deleted m-del; rollback is unavailable\n"
        assert deleted.stderr == ""
    else:
        budget = _cli(
            home, "budget", "configure", "--max-count", "2", "--root", str(repo.root), "--apply"
        )
        assert budget.returncode == 0, budget.stderr
        res = _cli(
            home,
            "forget",
            "run",
            "--policy",
            "fifo",
            "--scope",
            "hot",
            "--action",
            "hard",
            "--apply",
            "-r",
            str(repo.root),
        )
        assert res.returncode == 0, res.stderr
        assert res.stderr == ""
        assert json.loads(res.stdout)["applied_ids"] == ["m-del"]

    assert {p: _sha256(p) for p in watched} == before

    rec = _cli(home, "recover", "-r", str(repo.root))
    assert rec.returncode == 0, rec.stderr
    assert rec.stderr == ""
    assert {p: _sha256(p) for p in watched} == before

    residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    assert residue.returncode == 0, (residue.stdout, residue.stderr)
    assert residue.stderr == ""
    report: dict[str, Any] = json.loads(residue.stdout)
    assert all(c["store"] != "edges" for c in report["checks"])
    assert all(c["store"] != "candidates" for c in report["checks"])


def test_non_boolean_false_string_keeps_cascade_enabled(tmp_path: Path, home: Path) -> None:
    repo, edge_db, cand_files = _prepare(tmp_path, home, '"false"')
    assert edge_db is not None
    before_ocr = _sha256(cand_files[1])

    deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
    assert deleted.returncode == 0, deleted.stderr
    assert deleted.stderr == ""
    assert _sha256(cand_files[1]) == before_ocr  # OCR skipped
    assert "status: target-deleted" in cand_files[2].read_text(encoding="utf-8")

    residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    assert residue.returncode == 0, residue.stdout
    report = json.loads(residue.stdout)
    (edge_check,) = [c for c in report["checks"] if c["store"] == "edges"]
    assert edge_check["rows"] == {"outgoing": 0, "incoming": 0}
    assert edge_check["residue"] is False


def test_default_state_without_edges_or_ocr_has_only_edges_placeholder(
    tmp_path: Path, home: Path
) -> None:
    repo, _ = _setup_vault(tmp_path, None)
    pending = repo.root / "_candidates" / "pending-1.md"
    pending.parent.mkdir(parents=True)
    pending.write_text("---\nstatus: pending\n---\n\nmem:m-del\n", encoding="utf-8")

    deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
    assert deleted.returncode == 0, deleted.stderr
    assert deleted.stderr == ""

    residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    assert residue.returncode == 0, residue.stdout
    report = json.loads(residue.stdout)
    assert report["clean"] is True
    edge_checks = [c for c in report["checks"] if c["store"] == "edges"]
    assert len(edge_checks) == 1
    assert edge_checks[0]["present"] is False
    assert edge_checks[0]["residue"] is False

"""int082b OCR N-a: the committed branch of approve's recovery checks the disk.

A ledger ``approved`` record after the marker is not enough to "finish" a
publish: the note and the final sidecar must hold the bytes the marker names.
A candidate that cannot be read is moved into ``_trash``, never rmtree'd.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from tests.test_adapter_ocr_ingest_r2_publish import _snap
from tests.test_adapter_ocr_ingest_r3_publish import (
    _DRIVER,
    ADAPTER_SRC,
    BODY_A,
    BODY_B,
    MCP_SRC,
    SRC_X3,
    W3,
    _env,
)


def _forge_commit_record(w: W3, cid: str) -> None:
    marker = json.loads((w.cands / f".publish-{cid}.json").read_text(encoding="utf-8"))
    record = {
        "event": "approved",
        "id": cid,
        "source_sha256": marker["source_sha256"],
        "path": marker["path"],
        "note_sha256": marker["note_sha256"],
        "at": "2026-12-08T00:00:00Z",
    }
    with (w.cands / "ledger.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def test_forged_commit_with_nothing_on_disk_is_a_conflict(tmp_path: Path) -> None:
    w = W3(tmp_path)
    cid = w.stage(source_sha=SRC_X3, body=BODY_A, privacy="public")
    rel = w.rel("Synthetic Replace Note", cid)
    # A real marker for a new publish that wrote nothing in the notes tree yet.
    assert w.approve3(cid, R3_KILL_STAGE="after_backup").returncode == 137
    assert not (w.root / rel).exists()
    _forge_commit_record(w, cid)
    (w.cands / cid / "note.md").unlink()  # the candidate can no longer be read

    before = _snap(tmp_path)
    r = w.approve3(cid)
    assert (r.returncode, r.stdout, r.stderr) == (1, "", "error: publish_conflict\n")
    assert _snap(tmp_path) == before
    assert (w.cands / cid).is_dir()
    assert not (w.cands / "_trash").exists()


def test_forged_commit_with_a_different_note_on_disk_is_a_conflict(tmp_path: Path) -> None:
    w = W3(tmp_path)
    cid = w.stage(source_sha=SRC_X3, body=BODY_A, privacy="public")
    assert w.approve3(cid, R3_KILL_STAGE="before_ledger").returncode == 137
    marker = json.loads((w.cands / f".publish-{cid}.json").read_text(encoding="utf-8"))
    note = w.root / marker["path"]
    note.write_bytes(note.read_bytes() + b"\nedited by hand\n")
    _forge_commit_record(w, cid)

    before = _snap(tmp_path)
    r = w.approve3(cid)
    assert (r.returncode, r.stderr) == (1, "error: publish_conflict\n")
    assert _snap(tmp_path) == before


def test_committed_retry_moves_the_unreadable_candidate_to_trash(tmp_path: Path) -> None:
    w = W3(tmp_path)
    cid = w.stage(source_sha=SRC_X3, body=BODY_B, privacy="public")
    rel = w.rel("Synthetic Replace Note", cid)
    r = w.approve3(cid, R3_KILL_MID_RMTREE="1")
    assert r.returncode == 137, r.stderr
    left = sorted(p.name for p in (w.cands / cid).iterdir())
    assert left and "note.md" not in left

    r = w.approve3(cid)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["status"] == "approved"
    assert not (w.cands / cid).exists()
    trashed = [p for p in (w.cands / "_trash").iterdir() if p.name.startswith(f"{cid}-")]
    assert len(trashed) == 1
    assert sorted(p.name for p in trashed[0].iterdir()) == left
    assert w.catalog_privacy(rel) == "public"
    assert w.residue() == []


# --- int082b 2b, F1: the 2a audit's N-a probes p1, p9 and p9c as regressions.


def test_forged_commit_with_a_tampered_sidecar_is_a_conflict(tmp_path: Path) -> None:
    """p1: the note matches the marker but the final sidecar does not."""

    w = W3(tmp_path)
    cid = w.stage(source_sha=SRC_X3, body=BODY_A, privacy="public")
    assert w.approve3(cid, R3_KILL_STAGE="before_ledger").returncode == 137
    marker = json.loads((w.cands / f".publish-{cid}.json").read_text(encoding="utf-8"))
    sidecar = w.sidecar(marker["path"])
    tampered = sidecar.read_bytes().replace(b"public", b"shared")
    assert tampered != sidecar.read_bytes()
    sidecar.write_bytes(tampered)
    _forge_commit_record(w, cid)
    (w.cands / cid / "note.md").unlink()

    before = _snap(tmp_path)
    r = w.approve3(cid)
    assert (r.returncode, r.stdout, r.stderr) == (1, "", "error: publish_conflict\n")
    assert _snap(tmp_path) == before
    assert not (w.cands / "_trash").exists()


# The candidate directory is swapped after approve read it and failed, before
# the move into ``_trash`` re-checks it (p9: another directory; p9c: a symlink
# to the original). Nothing may be moved, followed or removed.
_SWAP_DRIVER = _DRIVER.replace(
    "sys.exit(main(sys.argv[2:]))",
    r'''
_cands = os.environ["SWAP_CANDS"]
_cid = os.environ["SWAP_CID"]
def _swap():
    away = os.path.join(_cands, "..", "swapped-away")
    os.rename(os.path.join(_cands, _cid), away)
    if os.environ.get("SWAP_LINK"):
        os.symlink(away, os.path.join(_cands, _cid))
        return
    os.mkdir(os.path.join(_cands, _cid), 0o700)
    with open(os.path.join(_cands, _cid, "decoy.txt"), "w") as handle:
        handle.write("decoy")
_read = _ap._read_and_validate_candidate
def _read_then_swap(*a, **k):
    try:
        return _read(*a, **k)
    except Exception:
        _swap()
        raise
_ap._read_and_validate_candidate = _read_then_swap
sys.exit(main(sys.argv[2:]))
''',
)


def _approve_with_swap(w: W3, cid: str, *, link: bool) -> subprocess.CompletedProcess[str]:
    env = _env({"SWAP_CANDS": str(w.cands), "SWAP_CID": cid})
    if link:
        env["SWAP_LINK"] = "1"
    return subprocess.run(
        [
            sys.executable, "-I", "-c", _SWAP_DRIVER,
            os.pathsep.join([str(MCP_SRC), str(ADAPTER_SRC)]),
            "approve", cid, "--candidates-dir", str(w.cands), "--notes-root", str(w.root),
            "--vault", str(w.vault), "--dest", "a",
        ],
        env=env, capture_output=True, text=True, timeout=120, check=False,
    )


def _unreadable_after_commit(tmp_path: Path) -> tuple[W3, str, list[str]]:
    w = W3(tmp_path)
    cid = w.stage(source_sha=SRC_X3, body=BODY_B, privacy="public")
    assert w.approve3(cid, R3_KILL_MID_RMTREE="1").returncode == 137
    left = sorted(p.name for p in (w.cands / cid).iterdir())
    assert left and "note.md" not in left
    return w, cid, left


def test_a_candidate_swapped_for_another_directory_is_not_trashed(tmp_path: Path) -> None:
    """p9: the inode check refuses a directory that is not the one read."""

    w, cid, left = _unreadable_after_commit(tmp_path)
    r = _approve_with_swap(w, cid, link=False)
    assert (r.returncode, r.stdout, r.stderr) == (1, "", "error: unsafe_candidate\n")
    assert not (w.cands / "_trash").exists()
    assert sorted(p.name for p in (w.cands / cid).iterdir()) == ["decoy.txt"]
    assert sorted(p.name for p in (tmp_path / "swapped-away").iterdir()) == left


def test_a_candidate_swapped_for_a_symlink_is_not_followed(tmp_path: Path) -> None:
    """p9c: a symlink in the candidate's place is neither followed nor moved."""

    w, cid, left = _unreadable_after_commit(tmp_path)
    r = _approve_with_swap(w, cid, link=True)
    assert (r.returncode, r.stdout, r.stderr) == (1, "", "error: unsafe_candidate\n")
    assert not (w.cands / "_trash").exists()
    assert (w.cands / cid).is_symlink()
    assert sorted(p.name for p in (tmp_path / "swapped-away").iterdir()) == left

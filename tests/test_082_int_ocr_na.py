"""int082b OCR N-a: the committed branch of approve's recovery checks the disk.

A ledger ``approved`` record after the marker is not enough to "finish" a
publish: the note and the final sidecar must hold the bytes the marker names.
A candidate that cannot be read is moved into ``_trash``, never rmtree'd.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.test_adapter_ocr_ingest_r2_publish import _snap
from tests.test_adapter_ocr_ingest_r3_publish import BODY_A, BODY_B, SRC_X3, W3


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

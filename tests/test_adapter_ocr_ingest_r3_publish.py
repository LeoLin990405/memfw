"""r3 regressions for memfw-ocr-ingest approve/reject (audit claude-082-audit-ocr-r2).

I-A: the recovery commit check must only look at ledger records appended after
the publish marker was written.  ``add --force`` of the same file gives
byte-identical note bytes, so an earlier approval of the same note must not be
taken as this publish's commit.

Kills are real ``os._exit(137)`` in a child process (no ``except``/``finally``
runs).  All data here is synthetic.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.test_adapter_ocr_ingest_r2_publish import (
    ADAPTER_SRC,
    MCP_SRC,
    PUBLISH_STAGES,
    STRICTNESS,
    World,
    _assert_catalog_not_looser,
    _env,
    _snap,
)

# Child driver.  R3_KILL_STAGE: os._exit(137) at that failpoint.
# R3_FAIL_STAGES (comma list): raise a caught failure at each of those
# failpoints, so "fail in-process, then fail again while undoing" can be driven.
# R3_KILL_MID_RMTREE: the candidate rmtree removes ``note.md`` and dies.
# R3_KILL_AFTER_MARKER_UNLINK: die right after the marker is removed.
# R3_FIXED_NOW: freeze the ``add`` clock (``created_at`` has one-second
# resolution, so two adds of one file in the same second are byte-identical).
_DRIVER = r"""
import os, sys, shutil
for p in reversed(sys.argv[1].split(os.pathsep)):
    sys.path.insert(0, p)
from memfw_adapter_ocr_ingest import approve as _ap
from memfw_adapter_ocr_ingest.errors import OcrIngestError
from memfw_adapter_ocr_ingest.cli import main
_kill = os.environ.get("R3_KILL_STAGE")
_fail = set(filter(None, os.environ.get("R3_FAIL_STAGES", "").split(",")))
_orig = _ap._maybe_fail_approve
def _hook(stage):
    if stage == _kill:
        os._exit(137)
    if stage in _fail:
        raise OcrIngestError("internal_error", exit_code=1)
    return _orig(stage)
_ap._maybe_fail_approve = _hook
if os.environ.get("R3_KILL_MID_RMTREE") == "1":
    def _rmtree(path, *a, **k):
        os.unlink(os.path.join(path, "note.md"))
        os._exit(137)
    _ap.shutil.rmtree = _rmtree
if os.environ.get("R3_KILL_AFTER_MARKER_UNLINK") == "1":
    _orig_unlink_marker = _ap._unlink_publish_marker
    def _unlink_marker(*a, **k):
        _orig_unlink_marker(*a, **k)
        os._exit(137)
    _ap._unlink_publish_marker = _unlink_marker
if os.environ.get("R3_FIXED_NOW"):
    import datetime as _dt
    from memfw_adapter_ocr_ingest import ingest as _ing
    class _Frozen(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return _dt.datetime.fromisoformat(os.environ["R3_FIXED_NOW"])
    _ing.datetime = _Frozen
sys.exit(main(sys.argv[2:]))
"""

_FAKE_SERVER = (
    f"import sys; sys.path[:0] = [{str(ADAPTER_SRC)!r}, {str(MCP_SRC)!r}]; import runpy; "
    "runpy.run_module('memfw_adapter_ocr_ingest.fake', run_name='__main__')"
)


def _cli(args: list[str], **hooks: str) -> subprocess.CompletedProcess[str]:
    env = _env()
    for k in [k for k in env if k.startswith("R3_")]:
        env.pop(k)
    env.update(hooks)
    return subprocess.run(
        [sys.executable, "-I", "-c", _DRIVER, os.pathsep.join([str(MCP_SRC), str(ADAPTER_SRC)])]
        + args,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


class W3(World):
    def stage(self, **kw: Any) -> str:
        """As World.stage, plus the candidate.json fields ``list`` reads."""

        cid = super().stage(**kw)
        cj_path = self.cands / cid / "candidate.json"
        cj = json.loads(cj_path.read_text(encoding="utf-8"))
        cj.update(
            title=kw.get("title", "Synthetic Replace Note"),
            engine="paddle",
            pages=1,
            quality="ok",
            created_at="2026-01-02T03:04:05Z",
        )
        cj_path.write_text(json.dumps(cj) + "\n", encoding="utf-8")
        return cid

    def approve3(
        self, cid: str, *, dest: str = "a", **hooks: str
    ) -> subprocess.CompletedProcess[str]:
        return _cli(
            [
                "approve",
                cid,
                "--candidates-dir",
                str(self.cands),
                "--notes-root",
                str(self.root),
                "--vault",
                str(self.vault),
                "--dest",
                dest,
            ],
            **hooks,
        )

    def add(self, src: Path, *, privacy: str, force: bool = False) -> dict[str, Any]:
        r = _cli(
            [
                "add",
                str(src),
                "--candidates-dir",
                str(self.cands),
                "--title",
                "Synthetic Kappa Title",
                "--privacy",
                privacy,
                "--json",
                *(["--force"] if force else []),
                "--server-command",
                sys.executable,
                "-I",
                "-c",
                _FAKE_SERVER,
                "--mode",
                "image",
                "--text",
                "synthetic body alpha for the r3 identical re-approve",
            ],
            R3_FIXED_NOW="2026-01-02T03:04:05+00:00",
        )
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout.strip().splitlines()[-1])


def _image(tmp: Path) -> Path:
    src = tmp / "scan.png"
    src.write_bytes(b"\x89PNG\r\n\x1a\n" + b"synthetic-r3-image-bytes" * 8)
    return src


def _identical_reapprove_setup(w: W3, privacy: str) -> tuple[str, str, bytes, bytes]:
    """Approve once, then ``add --force`` the same file: same id, same bytes."""

    src = _image(w.tmp)
    cid = w.add(src, privacy=privacy)["id"]
    r = w.approve3(cid)
    assert r.returncode == 0, r.stderr
    rel = json.loads(r.stdout)["path"]
    note = (w.root / rel).read_bytes()
    side = w.sidecar(rel).read_bytes()
    assert w.add(src, privacy=privacy, force=True)["id"] == cid
    assert (w.cands / cid / "note.md").read_bytes() == note, "add --force is not byte-identical"
    return cid, rel, note, side


@pytest.mark.parametrize("privacy", ["public", "local-private"])
@pytest.mark.parametrize("stage", PUBLISH_STAGES)
def test_ia_identical_reapprove_killed_then_retried(
    tmp_path: Path, stage: str, privacy: str
) -> None:
    """Audit I-A: retry after a kill commits for real (new ledger record, final
    sidecar), instead of reporting success off the earlier approval."""

    w = W3(tmp_path)
    cid, rel, note, side = _identical_reapprove_setup(w, privacy)
    assert len(w.approved()) == 1

    r = w.approve3(cid, R3_KILL_STAGE=stage)
    assert r.returncode == 137, f"kill at {stage} did not fire: rc={r.returncode} {r.stderr}"
    _assert_catalog_not_looser(w, rel, f"after kill at {stage}")

    r = w.approve3(cid)
    assert r.returncode == 0, f"retry after kill at {stage}: rc={r.returncode} {r.stderr}"
    out = json.loads(r.stdout)
    assert out["status"] == "approved" and out["privacy"] == privacy and out["path"] == rel
    assert len(w.approved()) == 2, f"{stage}: no ledger record for the retried approve"
    assert (w.root / rel).read_bytes() == note
    assert w.sidecar(rel).read_bytes() == side, f"{stage}: sidecar not back at the approved privacy"
    assert w.catalog_privacy(rel) == privacy
    assert not (w.cands / cid).exists()
    assert w.residue() == []
    lst = w.list()
    assert lst.returncode == 0 and lst.stderr == "", lst.stderr


@pytest.mark.parametrize("privacy", ["public", "local-private"])
@pytest.mark.parametrize(
    "stage", [s for s in PUBLISH_STAGES if s not in ("after_ledger", "after_candidate_removed")]
)
def test_ia_identical_reapprove_kill_then_human_edit_is_refused(
    tmp_path: Path, stage: str, privacy: str
) -> None:
    """Audit I-A: before the commit point, a human edit made after the kill is
    still caught (Q-A10): the retry refuses and writes nothing."""

    w = W3(tmp_path)
    cid, rel, _, _ = _identical_reapprove_setup(w, privacy)
    assert w.approve3(cid, R3_KILL_STAGE=stage).returncode == 137
    note = w.root / rel
    note.write_bytes(note.read_bytes() + b"\nHuman margin remark.\n")
    before = _snap(tmp_path)
    r = w.approve3(cid)
    assert r.returncode == 1, f"{stage}: rc={r.returncode} {r.stdout} {r.stderr}"
    assert r.stdout == ""
    assert r.stderr in ("error: publish_conflict\n", "error: target_modified\n"), r.stderr
    assert _snap(tmp_path) == before
    assert len(w.approved()) == 1
    _assert_catalog_not_looser(w, rel, f"after refused retry at {stage}")


def test_ia_shrunken_ledger_stops_recovery(tmp_path: Path) -> None:
    """A ledger shorter than the marker recorded was rewritten: stop, write nothing."""

    w = W3(tmp_path)
    cid, rel, _, _ = _identical_reapprove_setup(w, "public")
    assert w.approve3(cid, R3_KILL_STAGE="after_note_rename").returncode == 137
    (w.cands / "ledger.jsonl").write_bytes(b"")
    before = _snap(tmp_path)
    r = w.approve3(cid)
    assert r.returncode == 1 and r.stderr == "error: publish_conflict\n", r.stderr
    assert _snap(tmp_path) == before


# ---------------------------------------------------------------------------
# M-c: an interrupted new publish never makes the whole catalog build fail.
# ---------------------------------------------------------------------------

SRC_NEW = "7c" * 32
SRC_OTHER = "8d" * 32
BODY_NEW = "\nSynthetic new note body for the r3 catalog check.\n"


def _with_bystander(w: W3) -> str:
    """An unrelated approved note: the catalog must keep listing it."""

    cid = w.stage(source_sha=SRC_OTHER, body=BODY_NEW, privacy="public", title="Bystander")
    r = w.approve3(cid)
    assert r.returncode == 0, r.stderr
    return str(json.loads(r.stdout)["path"])


def _assert_catalog_builds(w: W3, rel: str, bystander: str, what: str) -> None:
    assert w.catalog_privacy(bystander) == "public", f"{what}: catalog lost the bystander"
    _assert_catalog_not_looser(w, rel, what)


@pytest.mark.parametrize("privacy", ["public", "local-private"])
@pytest.mark.parametrize("stage", PUBLISH_STAGES)
def test_mc_new_publish_killed_catalog_still_builds(
    tmp_path: Path, stage: str, privacy: str
) -> None:
    """Audit M-c: a kill between "sidecar installed" and "note linked" left an
    orphan sidecar and ``unknown_note_sidecar`` for the whole vault."""

    w = W3(tmp_path)
    bystander = _with_bystander(w)
    cid = w.stage(source_sha=SRC_NEW, body=BODY_NEW, privacy=privacy)
    rel = w.rel("Synthetic Replace Note", cid)
    assert w.approve3(cid, R3_KILL_STAGE=stage).returncode == 137
    _assert_catalog_builds(w, rel, bystander, f"after kill at {stage}")
    r = w.approve3(cid)
    assert r.returncode == 0, r.stderr
    assert w.catalog_privacy(rel) == privacy
    assert len(w.approved()) == 2
    assert w.residue() == []


@pytest.mark.parametrize("rollback_stage", ["rollback_after_meta_removed", "rollback_after_note"])
def test_mc_new_publish_undo_killed_catalog_still_builds(
    tmp_path: Path, rollback_stage: str
) -> None:
    """Audit M-c: undoing a new publish removes the sidecar before the note, so a
    kill during the undo never leaves a sidecar without its note."""

    w = W3(tmp_path)
    bystander = _with_bystander(w)
    cid = w.stage(source_sha=SRC_NEW, body=BODY_NEW, privacy="public")
    rel = w.rel("Synthetic Replace Note", cid)
    assert w.approve3(cid, R3_KILL_STAGE="before_ledger").returncode == 137
    # Now: new public note + final public sidecar, no ledger record.  A further
    # interrupted approve undoes it (and is killed while undoing).
    assert w.approve3(cid, R3_KILL_STAGE=rollback_stage).returncode == 137
    _assert_catalog_builds(w, rel, bystander, f"after kill at {rollback_stage}")
    r = w.approve3(cid)
    assert r.returncode == 0, r.stderr
    assert w.catalog_privacy(rel) == "public"
    assert len(w.approved()) == 2
    assert w.residue() == []


# ---------------------------------------------------------------------------
# M-j: the two cases the r2 tests lacked (planner D11).
# ---------------------------------------------------------------------------

SRC_X3 = "9e" * 32
BODY_A = "\nSynthetic first body.\n"
BODY_B = "\nSynthetic second body, other words.\n"


@pytest.mark.parametrize(
    ("fail_stages", "existing"),
    [
        ("before_ledger,rollback_after_interim", True),
        ("after_note_rename,rollback_after_note", True),
        ("before_ledger,rollback_after_note", True),
        ("after_note_rename,rollback_after_note", False),
    ],
)
def test_mj_in_process_undo_itself_fails(tmp_path: Path, fail_stages: str, existing: bool) -> None:
    """Spec: when the in-place undo fails too, marker and backups stay, the
    catalog is never looser than the note, list warns, reject refuses, and the
    next approve finishes the publish."""

    w = W3(tmp_path)
    if existing:
        cid = w.stage(source_sha=SRC_X3, body=BODY_A, privacy="local-private")
        r = w.approve3(cid)
        assert r.returncode == 0, r.stderr
        rel = str(json.loads(r.stdout)["path"])
        w.stage(source_sha=SRC_X3, body=BODY_B, privacy="public", supersedes=rel)
    else:
        cid = w.stage(source_sha=SRC_X3, body=BODY_B, privacy="public")
        rel = w.rel("Synthetic Replace Note", cid)
    n_before = len(w.approved())

    r = w.approve3(cid, R3_FAIL_STAGES=fail_stages)
    assert (r.returncode, r.stdout) == (1, ""), r.stderr
    assert r.stderr == "error: internal_error\n", r.stderr
    assert (w.cands / f".publish-{cid}.json").is_file(), "marker must stay after a failed undo"
    if existing:
        assert (w.cands / f".publish-{cid}.old-note").is_file()
    assert len(w.approved()) == n_before
    _assert_catalog_not_looser(w, rel, f"after failed undo ({fail_stages})")
    # int082b N-b: while the publish is unfinished the catalog is never looser
    # than the stricter of the old and the new version, whichever bytes the
    # note holds right now (the interim sidecar must survive a failed undo).
    floor = "local-private" if existing else "public"
    if (w.root / rel).is_file():
        listed = w.catalog_privacy(rel)
        assert listed is not None, f"after failed undo ({fail_stages}): note not in catalog"
        assert STRICTNESS[listed] >= STRICTNESS[floor], (
            f"after failed undo ({fail_stages}): catalog lists {listed!r}, "
            f"stricter of old/new is {floor!r}"
        )

    lst = w.list()
    assert lst.returncode == 0 and lst.stderr == f"warning: publish_incomplete {cid}\n"
    before = _snap(tmp_path)
    rj = w.reject(cid)
    assert (rj.returncode, rj.stderr) == (1, "error: publish_in_progress\n")
    assert _snap(tmp_path) == before

    r = w.approve3(cid)
    assert r.returncode == 0, r.stderr
    assert w.catalog_privacy(rel) == "public"
    assert len(w.approved()) == n_before + 1
    assert w.residue() == []
    assert w.list().stderr == ""


def test_mj_reject_rechecks_marker_under_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An approve can write its marker after reject's pre-lock check and before
    reject gets the lock; reject must look again under the lock and refuse."""

    import contextlib

    from memfw_adapter_ocr_ingest import reject as reject_mod
    from memfw_adapter_ocr_ingest.errors import OcrIngestError

    w = W3(tmp_path)
    cid = w.stage(source_sha=SRC_X3, body=BODY_A, privacy="public")
    real_lock = reject_mod.candidates_lock

    @contextlib.contextmanager
    def racing_lock(path: Path, *a: Any, **k: Any) -> Any:
        # The racing approve, which held the lock, has just written its marker.
        (w.cands / f".publish-{cid}.json").write_text("{}\n", encoding="utf-8")
        with real_lock(path, *a, **k) as held:
            yield held

    monkeypatch.setattr(reject_mod, "candidates_lock", racing_lock)
    before = _snap(tmp_path)
    with pytest.raises(OcrIngestError) as exc:
        reject_mod.reject_candidate(w.cands, cid)
    assert exc.value.code == "publish_in_progress"
    after = _snap(tmp_path)
    after.pop(f"cands/.publish-{cid}.json")
    assert after == before
    assert (w.cands / cid / "note.md").is_file()
    assert not (w.cands / "_trash").exists()
    assert not (w.cands / "ledger.jsonl").exists()


# ---------------------------------------------------------------------------
# M-d: a kill inside the post-commit candidate rmtree does not wedge approve.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("existing", [False, True])
def test_md_kill_mid_candidate_rmtree_then_retry_finishes(tmp_path: Path, existing: bool) -> None:
    w = W3(tmp_path)
    if existing:
        cid = w.stage(source_sha=SRC_X3, body=BODY_A, privacy="public")
        r = w.approve3(cid)
        assert r.returncode == 0, r.stderr
        rel = str(json.loads(r.stdout)["path"])
        w.stage(source_sha=SRC_X3, body=BODY_B, privacy="local-private", supersedes=rel)
        want = "local-private"
    else:
        cid = w.stage(source_sha=SRC_X3, body=BODY_B, privacy="public")
        rel = w.rel("Synthetic Replace Note", cid)
        want = "public"
    n_before = len(w.approved())

    r = w.approve3(cid, R3_KILL_MID_RMTREE="1")
    assert r.returncode == 137, r.stderr
    assert len(w.approved()) == n_before + 1  # committed
    assert (w.cands / cid).is_dir() and not (w.cands / cid / "note.md").exists()

    before = _snap(tmp_path)
    rj = w.reject(cid)
    assert (rj.returncode, rj.stderr) == (1, "error: publish_in_progress\n")
    assert _snap(tmp_path) == before

    r = w.approve3(cid)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["status"] == "approved" and out["privacy"] == want
    assert (out.get("replaces") == rel) is existing
    assert len(w.approved()) == n_before + 1  # no second record
    assert not (w.cands / cid).exists()
    assert w.residue() == []
    assert w.catalog_privacy(rel) == want
    assert w.list().stderr == ""


def test_md_unreadable_candidate_before_commit_still_stops(tmp_path: Path) -> None:
    """Only a committed publish tolerates a broken candidate directory."""

    w = W3(tmp_path)
    cid = w.stage(source_sha=SRC_X3, body=BODY_A, privacy="public")
    assert w.approve3(cid, R3_KILL_STAGE="after_backup").returncode == 137
    (w.cands / cid / "note.md").unlink()
    before = _snap(tmp_path)
    r = w.approve3(cid)
    assert (r.returncode, r.stderr) == (1, "error: invalid_candidate\n")
    assert _snap(tmp_path) == before


# ---------------------------------------------------------------------------
# M-f: no stranded ``.tmp-meta-<id>-*`` when the interim sidecar is the final one.
# ---------------------------------------------------------------------------


def test_mf_no_temp_sidecar_left_after_a_kill_at_the_very_end(tmp_path: Path) -> None:
    w = W3(tmp_path)
    cid = w.stage(source_sha=SRC_X3, body=BODY_A, privacy="public")
    r = w.approve3(cid)
    assert r.returncode == 0, r.stderr
    rel = str(json.loads(r.stdout)["path"])
    w.stage(source_sha=SRC_X3, body=BODY_B, privacy="local-private", supersedes=rel)
    r = w.approve3(cid, R3_KILL_AFTER_MARKER_UNLINK="1")
    assert r.returncode == 137, r.stderr
    assert not (w.cands / f".publish-{cid}.json").exists()
    assert w.residue() == [], "a temp sidecar outlived the marker"
    assert w.catalog_privacy(rel) == "local-private"

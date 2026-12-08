"""r2 regressions for memfw-ocr-ingest approve/reject (audit claude-082-audit-ocr).

I-1: a process killed between the replacement steps must never leave the
catalog listing a note under a looser privacy than the note itself, and the
next approve must finish or undo the publish instead of stopping with
``publish_conflict``.  Kills are real ``os._exit(137)`` in a child process, so
no ``except``/``finally`` runs, as with SIGKILL, OOM or power loss.

All data here is synthetic.
"""

from __future__ import annotations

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
ADAPTER_SRC = REPO_ROOT / "packages" / "adapters" / "memfw-adapter-ocr-ingest" / "src"
MCP_SRC = REPO_ROOT / "packages" / "memfw-mcp-stdio" / "src"
CATALOG_SRC = REPO_ROOT / "packages" / "memfw-catalog" / "src"
CATALOG_CONTRACT_SRC = REPO_ROOT / "packages" / "memfw-catalog-contract" / "src"
for _src in (MCP_SRC, ADAPTER_SRC, CATALOG_SRC, CATALOG_CONTRACT_SRC):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

from memfw_adapter_ocr_ingest.slug import make_slug, note_rel_path  # noqa: E402

# Runs ``memfw-ocr-ingest`` in a child; if R2_KILL_STAGE names a failpoint the
# child ends with os._exit(137) right there.  The wrapper patches the module's
# own failpoint function, so the same kill lands on the same step in both the
# baseline (31ca3a5b) and r2.
_DRIVER = r"""
import os, sys
for p in reversed(sys.argv[1].split(os.pathsep)):
    sys.path.insert(0, p)
from memfw_adapter_ocr_ingest import approve as _ap
from memfw_adapter_ocr_ingest.cli import main
_kill = os.environ.get("R2_KILL_STAGE")
_orig = _ap._maybe_fail_approve
def _hook(stage):
    if stage == _kill:
        os._exit(137)
    return _orig(stage)
_ap._maybe_fail_approve = _hook
sys.exit(main(sys.argv[2:]))
"""

STRICTNESS = {"public": 0, "shared": 1, "local-private": 2}

# Every step boundary of a publish, in order (r2 names).
PUBLISH_STAGES = (
    "after_marker",
    "after_backup",
    "before_note_rename",
    "after_note_rename",
    "before_ledger",
    "after_ledger",
    "after_candidate_removed",
)


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() not in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}
        and not k.startswith("MEMFW_TEST")
    }
    env.pop("R2_KILL_STAGE", None)
    if extra:
        env.update(extra)
    return env


def _cli(
    args: list[str], *, kill: str | None = None, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = _env(extra_env)
    if kill is not None:
        env["R2_KILL_STAGE"] = kill
    return subprocess.run(
        [sys.executable, "-I", "-c", _DRIVER, os.pathsep.join([str(MCP_SRC), str(ADAPTER_SRC)])]
        + args,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


class World:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.cands = tmp / "cands"
        self.root = tmp / "notes"
        self.vault = tmp / "vault"
        self.cands.mkdir(mode=0o700)
        self.root.mkdir()
        self.vault.mkdir()

    def stage(
        self,
        *,
        source_sha: str,
        body: str,
        privacy: str,
        title: str = "Synthetic Replace Note",
        supersedes: str | None = None,
        cid: str | None = None,
    ) -> str:
        cid = cid or source_sha[:16]
        d = self.cands / cid
        d.mkdir(mode=0o700)
        meta = {
            "title": title,
            "source_sha256": source_sha,
            "source_kind": "pdf",
            "privacy": privacy,
        }
        dumped = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)
        (d / "note.md").write_bytes(f"---\n{dumped}---\n{body}".encode())
        cj: dict[str, Any] = {"id": cid, "source_sha256": source_sha, "privacy": privacy}
        if supersedes is not None:
            cj["supersedes"] = supersedes
        (d / "candidate.json").write_text(json.dumps(cj) + "\n", encoding="utf-8")
        return cid

    def approve(
        self,
        cid: str,
        *,
        dest: str = "a",
        kill: str | None = None,
        extra: tuple[str, ...] = (),
        extra_env: dict[str, str] | None = None,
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
                *extra,
            ],
            kill=kill,
            extra_env=extra_env,
        )

    def reject(self, cid: str) -> subprocess.CompletedProcess[str]:
        return _cli(["reject", cid, "--candidates-dir", str(self.cands)])

    def list(self) -> subprocess.CompletedProcess[str]:
        return _cli(["list", "--json", "--candidates-dir", str(self.cands)])

    def rel(self, title: str, cid: str, dest: str = "a") -> str:
        return note_rel_path((dest,), make_slug(title, cid))

    def sidecar(self, rel: str) -> Path:
        return self.vault / "note-meta" / f"{hashlib.sha256(rel.encode()).hexdigest()}.md"

    def approved(self) -> list[dict[str, Any]]:
        led = self.cands / "ledger.jsonl"
        if not led.is_file():
            return []
        recs = [json.loads(x) for x in led.read_text(encoding="utf-8").splitlines() if x]
        return [r for r in recs if r.get("event") == "approved"]

    def catalog_privacy(self, rel: str) -> str | None:
        builder = importlib.import_module("memfw_catalog.builder").CatalogBuilder
        export_bytes = importlib.import_module("memfw_catalog.store").export_bytes
        db = self.tmp / f"catalog-{os.urandom(4).hex()}.sqlite3"
        builder(self.vault, notes_root=self.root).build(db)
        objs = json.loads(export_bytes(db).decode("utf-8"))["objects"]
        db.unlink()
        for obj in objs:
            if obj.get("ref") == f"kh:{rel}":
                return str(obj["privacy"])
        return None

    def residue(self) -> list[str]:
        """Names a finished publish must not leave behind."""

        out: list[str] = []
        for base in (self.cands, self.root / "a", self.vault / "note-meta"):
            if not base.is_dir():
                continue
            for p in base.iterdir():
                if p.name.startswith(".tmp-") or (p.name.startswith(".publish-") and p.is_file()):
                    out.append(f"{base.name}/{p.name}")
        return sorted(out)


def _note_privacy(note: Path) -> str:
    text = note.read_text(encoding="utf-8")
    meta = yaml.safe_load(text.split("---\n", 2)[1])
    return str(meta["privacy"])


def _assert_catalog_not_looser(w: World, rel: str, what: str) -> None:
    note = w.root / rel
    if not note.is_file():
        return
    listed = w.catalog_privacy(rel)
    assert listed is not None, f"{what}: note on disk but not in catalog"
    held = _note_privacy(note)
    assert STRICTNESS[listed] >= STRICTNESS[held], (
        f"{what}: catalog lists a {held!r} note as {listed!r}"
    )


SRC_X = "5a" * 32
SRC_Y = "6b" * 32
BODY_V1 = "\nSynthetic version one body.\n"
BODY_V2 = "\nSynthetic version two body, different words.\n"


def _approved_once(w: World, privacy: str) -> tuple[str, str, bytes, bytes]:
    cid = w.stage(source_sha=SRC_X, body=BODY_V1, privacy=privacy)
    r = w.approve(cid)
    assert r.returncode == 0, r.stderr
    rel = json.loads(r.stdout)["path"]
    return cid, rel, (w.root / rel).read_bytes(), w.sidecar(rel).read_bytes()


@pytest.mark.parametrize(
    ("old_privacy", "new_privacy"),
    [("public", "local-private"), ("local-private", "public")],
)
@pytest.mark.parametrize("stage", PUBLISH_STAGES)
def test_i1_kill_during_same_source_reapprove(
    tmp_path: Path, stage: str, old_privacy: str, new_privacy: str
) -> None:
    """Audit I-1 (c2_crash_kill_midreplace), at every step of a replacement."""

    w = World(tmp_path)
    cid, rel, _, _ = _approved_once(w, old_privacy)
    cid2 = w.stage(source_sha=SRC_X, body=BODY_V2, privacy=new_privacy, supersedes=rel)
    assert cid2 == cid  # same source -> same id, as `add --force` gives
    new_note = (w.cands / cid / "note.md").read_bytes()

    r = w.approve(cid, kill=stage)
    assert r.returncode == 137, f"kill at {stage} did not fire: rc={r.returncode} {r.stderr}"
    _assert_catalog_not_looser(w, rel, f"after kill at {stage}")

    r = w.approve(cid)
    assert r.returncode == 0, f"retry after kill at {stage}: rc={r.returncode} {r.stderr}"
    assert json.loads(r.stdout)["path"] == rel
    assert (w.root / rel).read_bytes() == new_note
    assert w.catalog_privacy(rel) == new_privacy
    assert len(w.approved()) == 2, w.approved()
    assert not (w.cands / cid).exists()
    assert w.residue() == []
    lst = w.list()
    assert lst.returncode == 0 and lst.stderr == "", lst.stderr


@pytest.mark.parametrize("stage", ["before_note_rename", "after_note_rename", "before_ledger"])
def test_i1_kill_during_new_publish(tmp_path: Path, stage: str) -> None:
    """A new public note killed mid-publish is never catalogued as public early."""

    w = World(tmp_path)
    cid = w.stage(source_sha=SRC_Y, body=BODY_V1, privacy="public")
    rel = w.rel("Synthetic Replace Note", cid)
    r = w.approve(cid, kill=stage)
    assert r.returncode == 137
    _assert_catalog_not_looser(w, rel, f"after kill at {stage}")
    if stage != "before_ledger" and (w.root / rel).is_file():
        # Before the final sidecar the public note is held as local-private.
        assert w.catalog_privacy(rel) == "local-private", stage
    r = w.approve(cid)
    assert r.returncode == 0, r.stderr
    assert w.catalog_privacy(rel) == "public"
    assert len(w.approved()) == 1
    assert w.residue() == []


@pytest.mark.parametrize("rollback_stage", ["rollback_after_interim", "rollback_after_note"])
def test_i1_kill_during_retry_undo(tmp_path: Path, rollback_stage: str) -> None:
    """The retry's own undo can be killed too; the catalog stays not looser and a
    further approve still finishes."""

    w = World(tmp_path)
    cid, rel, old_note, old_side = _approved_once(w, "local-private")
    w.stage(source_sha=SRC_X, body=BODY_V2, privacy="public", supersedes=rel)
    assert w.approve(cid, kill="before_ledger").returncode == 137
    # Now: new public note + final public sidecar, no ledger record.
    r = w.approve(cid, kill=rollback_stage)
    assert r.returncode == 137, r.stderr
    _assert_catalog_not_looser(w, rel, f"after kill at {rollback_stage}")
    r = w.approve(cid)
    assert r.returncode == 0, r.stderr
    assert w.catalog_privacy(rel) == "public"
    assert len(w.approved()) == 2
    assert w.residue() == []


def test_i1_builtin_kill_hook_needs_memfw_testing(tmp_path: Path) -> None:
    """MEMFW_TEST_KILL_OCR_APPROVE only acts together with MEMFW_TESTING=1."""

    w = World(tmp_path)
    cid, rel, _, _ = _approved_once(w, "public")
    w.stage(source_sha=SRC_X, body=BODY_V2, privacy="local-private", supersedes=rel)
    hook = {"MEMFW_TEST_KILL_OCR_APPROVE": "after_note_rename"}
    r = w.approve(cid, extra_env={**hook, "MEMFW_TESTING": "1"})
    assert r.returncode == 137
    _assert_catalog_not_looser(w, rel, "builtin kill")
    r = w.approve(cid, extra_env={**hook, "MEMFW_TESTING": "true"})
    assert r.returncode == 0, r.stderr
    assert w.catalog_privacy(rel) == "local-private"


def test_i1_unknown_disk_state_still_stops_and_writes_nothing(tmp_path: Path) -> None:
    """After a kill, a human edit of the half-published note is not overwritten."""

    w = World(tmp_path)
    cid, rel, _, _ = _approved_once(w, "public")
    w.stage(source_sha=SRC_X, body=BODY_V2, privacy="local-private", supersedes=rel)
    assert w.approve(cid, kill="after_note_rename").returncode == 137
    note = w.root / rel
    note.write_bytes(note.read_bytes() + b"\nHuman margin remark.\n")

    def snap() -> dict[str, bytes]:
        return {
            str(p.relative_to(tmp_path)): p.read_bytes()
            for p in sorted(tmp_path.rglob("*"))
            if p.is_file() and p.name != ".ledger.lock"
        }

    before = snap()
    r = w.approve(cid)
    assert r.returncode == 1 and r.stderr == "error: publish_conflict\n", r.stderr
    assert snap() == before
    _assert_catalog_not_looser(w, rel, "after refused retry")


def _snap(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.name != ".ledger.lock" and not p.name.startswith("catalog-")
    }


def test_i2_reject_refuses_after_failed_new_publish(tmp_path: Path) -> None:
    """Audit I-2 (p5_reject_after_incomplete_publish): reject during an unfinished
    publish exits 1 with publish_in_progress and writes nothing; approve then
    finishes the publish."""

    w = World(tmp_path)
    cid = w.stage(source_sha=SRC_Y, body=BODY_V1, privacy="local-private")
    rel = w.rel("Synthetic Replace Note", cid)
    hooked = {"MEMFW_TESTING": "1", "MEMFW_TEST_FAIL_OCR_APPROVE": "before_ledger"}
    r = w.approve(cid, extra_env=hooked)
    assert r.returncode == 1
    assert (w.root / rel).is_file()  # spec: note + sidecar stay for the retry

    before = _snap(tmp_path)
    r = w.reject(cid)
    assert (r.returncode, r.stdout, r.stderr) == (1, "", "error: publish_in_progress\n")
    assert _snap(tmp_path) == before
    assert not (w.cands / "_trash").exists()

    r = w.approve(cid)
    assert r.returncode == 0, r.stderr
    assert [x["id"] for x in w.approved()] == [cid]
    assert w.residue() == []
    # Now an ordinary candidate state: nothing left to refuse.
    assert w.reject(cid).stderr == "error: not_found\n"


def test_i2_reject_refuses_after_killed_replacement(tmp_path: Path) -> None:
    """Same after a kill mid-replacement; the human's approve then finishes."""

    w = World(tmp_path)
    cid, rel, _, _ = _approved_once(w, "public")
    w.stage(source_sha=SRC_X, body=BODY_V2, privacy="local-private", supersedes=rel)
    assert w.approve(cid, kill="after_note_rename").returncode == 137
    before = _snap(tmp_path)
    r = w.reject(cid)
    assert (r.returncode, r.stderr) == (1, "error: publish_in_progress\n")
    assert _snap(tmp_path) == before
    r = w.approve(cid)
    assert r.returncode == 0, r.stderr
    assert w.catalog_privacy(rel) == "local-private"
    led = (w.cands / "ledger.jsonl").read_text(encoding="utf-8")
    assert '"rejected"' not in led


def test_m1_candidate_id_must_match_source_hash_prefix(tmp_path: Path) -> None:
    """Audit M-1 (p5_forged_source_sha_replaces_other): a candidate whose
    frontmatter names another note's source cannot replace that note."""

    w = World(tmp_path)
    _, rel, _, _ = _approved_once(w, "local-private")
    forged = w.stage(
        source_sha=SRC_X, body="\nForged replacement body.\n", privacy="public", cid=SRC_Y[:16]
    )
    before = _snap(tmp_path)
    r = w.approve(forged)
    assert (r.returncode, r.stdout, r.stderr) == (1, "", "error: invalid_candidate\n")
    assert _snap(tmp_path) == before
    assert w.catalog_privacy(rel) == "local-private"


def test_m1_every_replacement_reports_replaces(tmp_path: Path) -> None:
    """A same-source replacement without ``supersedes`` still prints ``replaces``."""

    w = World(tmp_path)
    cid, rel, _, _ = _approved_once(w, "local-private")
    w.stage(source_sha=SRC_X, body=BODY_V2, privacy="local-private")  # no supersedes
    r = w.approve(cid)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout).get("replaces") == rel


def test_m1_forged_marker_cannot_launder_a_human_edit(tmp_path: Path) -> None:
    """Audit M-1 (p5_marker_launders_human_edit): a forged candidate plus a forged
    (pre-r2 format) marker must not record a human-edited note as approved."""

    w = World(tmp_path)
    cid, rel, _, side_bytes = _approved_once(w, "local-private")
    note = w.root / rel
    edited = note.read_bytes() + b"\nHuman margin remark.\n"
    note.write_bytes(edited)

    d = w.cands / cid
    d.mkdir(mode=0o700)
    (d / "note.md").write_bytes(edited)
    marker = {
        "id": cid,
        "path": rel,
        "note_sha256": hashlib.sha256(edited).hexdigest(),
        "sidecar_sha256": hashlib.sha256(side_bytes).hexdigest(),
        "source_sha256": SRC_X,
        "target_existed_before": False,
        "replaces": None,
        "ledger_count_before": len(w.approved()),
    }
    (w.cands / f".publish-{cid}.json").write_text(json.dumps(marker) + "\n", encoding="utf-8")

    before = _snap(tmp_path)
    r = w.approve(cid)
    assert r.returncode == 1, r.stdout
    assert r.stderr == "error: target_modified\n"
    assert _snap(tmp_path) == before
    assert len(w.approved()) == 1


def test_m2_readme_install_step_pulls_pyyaml() -> None:
    """Audit M-2: README step 1 must work in a clean venv (no ``--no-deps``
    without also naming PyYAML)."""

    readme = (ADAPTER_SRC.parent / "README.md").read_text(encoding="utf-8")
    block = readme.split("1. **", 1)[1].split("```bash", 1)[1].split("```", 1)[0]
    install = [ln for ln in block.splitlines() if "pip install" in ln]
    assert install, block
    for line in install:
        assert "--no-deps" not in line or "PyYAML" in line, line

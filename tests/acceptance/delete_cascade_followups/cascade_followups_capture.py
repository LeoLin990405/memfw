"""Captures compared against the v0.8.2 golden (cascade_followups_golden.py).

Each capture builds its own sandbox, runs the public commands of one scenario
and returns the normalised stdout, stderr and exit code of the commands the
spec compares with v0.8.2.  The module is importable (the tests call the
capture functions) and runnable, so the golden can be regenerated on any
commit:

    MEMFW_BIN=<venv>/bin/memfw PYTHONPATH=<v0.8.2 src paths> \\
        python cascade_followups_capture.py > golden.json

Normalisation: only the sandbox root is replaced by ``<ROOT>`` (the "固定临时
路径" of the spec).  Every command that writes the vault runs with a fixed
``--now`` and ``--id-seed``, so nothing else needs masking; a capture that
still differed between two runs of v0.8.2 would show up as a red golden case
on v0.8.2 itself.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from cascade_followups_support import (
    TARGET,
    Sandbox,
    sha256_file,
    tree_digest,
    write_ocr_root,
    write_pending,
)

#: The four spellings of the closed switch (card agy-g3f, 测试要求「关闭态逐字节」).
CLOSED_SPELLINGS = ("false", "no", "off", "False")

#: The five unreadable projection states of「投影读不了时失败关闭」.
FAIL_STATES = ("file_0000", "dir_0000", "symlink", "not_sqlite", "identity")

PENDING_TITLE = "Synthetic pending candidate"
PENDING_BODY = "A staged note that names the erased memory."


def add_pending_1(sandbox: Sandbox) -> Path:
    return write_pending(
        sandbox.vault / "_candidates" / "pending-1.md", PENDING_TITLE, PENDING_BODY
    )


def add_ocr_root(sandbox: Sandbox) -> Path:
    return write_ocr_root(sandbox.vault / "_candidates" / "ocr")


# ---------------------------------------------------------------------------
# failure states of the typed-edge projection
# ---------------------------------------------------------------------------


def make_fail_state(sandbox: Sandbox, state: str) -> dict[str, Any]:
    """Put the built projection into one of the five unreadable states.

    Returns what the test needs afterwards: ``files`` (whose bytes must not
    change), their sha256 in ``before`` (taken once the state is in place but
    before any permission is removed), and ``restore`` (the modes to put back
    before hashing again).
    """

    db = sandbox.edges_path()
    info: dict[str, Any] = {"db": db, "restore": [], "files": [db]}
    if state == "symlink":
        # The link points at a real copy of this vault's own projection, so a
        # cascade that followed the link would find m-del rows to delete there.
        target = sandbox.outside / "elsewhere-edges.sqlite3"
        shutil.copyfile(db, target)
        db.unlink()
        db.symlink_to(target)
        info["files"] = [target]
        info["link"] = (db, str(target))
    elif state == "not_sqlite":
        db.write_bytes(b"not a sqlite database, just synthetic bytes\n" * 64)
    elif state == "identity":
        # Another synthetic vault, built with its own HOME, holds the same ids
        # (so its projection has m-del rows too); its projection replaces ours.
        other = Sandbox(sandbox.root / "other-world")
        other.build_world()
        other_db = other.graph_rebuild()
        shutil.copyfile(other_db, db)
    elif state not in ("file_0000", "dir_0000"):  # pragma: no cover - programming error
        raise AssertionError(f"unknown state {state}")
    info["before"] = {path: sha256_file(path) for path in info["files"]}
    if state == "file_0000":
        os.chmod(db, 0)
        info["restore"] = [(db, 0o600)]
    elif state == "dir_0000":
        os.chmod(sandbox.edges_dir(), 0)
        info["restore"] = [(sandbox.edges_dir(), 0o700)]
    return info


def restore(info: dict[str, Any]) -> None:
    for path, mode in info["restore"]:
        os.chmod(path, mode)


def capture_fail_state_rc(sandbox: Sandbox, state: str) -> int:
    sandbox.build_world()
    sandbox.graph_rebuild()
    info = make_fail_state(sandbox, state)
    try:
        return sandbox.delete().rc
    finally:
        restore(info)


# ---------------------------------------------------------------------------
# closed switch, default state
# ---------------------------------------------------------------------------


def capture_closed_delete(
    sandbox: Sandbox, spelling: str, observed: dict[str, Any] | None = None
) -> dict[str, Any]:
    """memory-delete「关闭态逐字节一致」: delete then recover, switch closed.

    When ``observed`` is given it receives the sha256 of the projection and of
    every candidate file right before the delete and after the recover; they
    are not part of the golden.
    """

    sandbox.build_world()
    add_ocr_root(sandbox)
    add_pending_1(sandbox)
    sandbox.set_switch(spelling)
    sandbox.graph_rebuild()
    if observed is not None:
        observed["before"] = _closed_hashes(sandbox)
    record = {
        "delete": sandbox.step(sandbox.delete()),
        "recover": sandbox.step(sandbox.recover()),
    }
    if observed is not None:
        observed["after"] = _closed_hashes(sandbox)
    return record


def _closed_hashes(sandbox: Sandbox) -> dict[str, Any]:
    return {
        "projection": sha256_file(sandbox.edges_path()),
        "candidates": tree_digest(sandbox.vault / "_candidates"),
    }


def capture_default_without_projection(sandbox: Sandbox) -> dict[str, Any]:
    """memory-delete「没有 typed-edge 投影、没有 OCR 根时与 v0.8.2 一致」."""

    sandbox.build_world()
    pending = add_pending_1(sandbox)
    delete = sandbox.step(sandbox.delete())
    recover = sandbox.step(sandbox.recover())
    return {
        "delete": delete,
        "recover": recover,
        "pending_1_after": pending.read_text(encoding="utf-8"),
    }


def outside_related_unreachable(sandbox: Sandbox) -> Path:
    """Register a related projection outside the vault and make its directory 0000.

    Question Q5 as ruled: the related projection *registered outside the
    vault* (not the default one inside it) is the store that cannot be read.
    Returns the directory; the caller restores it to 0o700.
    """

    directory = sandbox.outside / "related"
    directory.mkdir(parents=True, exist_ok=True)
    run = sandbox.build_related(directory / "related.sqlite")
    assert run.rc == 0, f"memory-related-build 失败：{run}"
    os.chmod(directory, 0)
    return directory


def capture_other_step_failure(sandbox: Sandbox) -> dict[str, Any]:
    """memory-delete「其他步骤失败时 warning 不多出 edges」(GIVEN per Q5)."""

    sandbox.build_world()
    sandbox.graph_rebuild()
    directory = outside_related_unreachable(sandbox)
    try:
        delete = sandbox.step(sandbox.delete())
    finally:
        os.chmod(directory, 0o700)
    return {"delete": delete}


# ---------------------------------------------------------------------------
# residue
# ---------------------------------------------------------------------------


def capture_residue_default(sandbox: Sandbox) -> dict[str, Any]:
    """forget-residue「去掉 edges 项后与 v0.8.2 一致」."""

    sandbox.build_world()
    add_pending_1(sandbox)
    run = sandbox.delete()
    assert run.rc == 0, f"delete 失败：{run}"
    return {"residue": sandbox.step(sandbox.residue())}


def related_default_db(sandbox: Sandbox) -> Path:
    return sandbox.vault / ".memfw-related.sqlite"


def capture_residue_related_unreadable(sandbox: Sandbox, closed: bool = False) -> dict[str, Any]:
    """forget-residue「其他 store 读不了时汇总行与 v0.8.2 一致」.

    With ``closed`` it is the first variant of「关闭态逐字节一致」(同上 + switch off).
    """

    sandbox.build_world()
    add_pending_1(sandbox)
    if closed:
        sandbox.set_switch("false")
    db = related_default_db(sandbox)
    run = sandbox.build_related(db)
    assert run.rc == 0 and db.is_file(), f"memory-related-build 没有写出默认投影：{run}"
    run = sandbox.delete()
    assert run.rc == 0, f"delete 失败：{run}"
    os.chmod(db, 0)
    try:
        residue = sandbox.step(sandbox.residue())
    finally:
        os.chmod(db, 0o600)
    return {"residue": residue}


def capture_residue_closed_with_projection(sandbox: Sandbox) -> dict[str, Any]:
    """Second variant of「关闭态逐字节一致」: switch off and a built projection."""

    sandbox.build_world()
    add_pending_1(sandbox)
    sandbox.set_switch("false")
    sandbox.graph_rebuild()
    run = sandbox.delete()
    assert run.rc == 0, f"delete 失败：{run}"
    return {"residue": sandbox.step(sandbox.residue())}


# ---------------------------------------------------------------------------
# the whole golden
# ---------------------------------------------------------------------------


def capture_all(base: Path) -> dict[str, Any]:
    record: dict[str, Any] = {
        "fail_state_delete_rc": {
            state: capture_fail_state_rc(Sandbox(base / f"fail-{state}"), state)
            for state in FAIL_STATES
        },
        "closed_delete": {
            # Indexed directory names: "false" and "False" are one directory on
            # a case-insensitive volume.
            spelling: capture_closed_delete(Sandbox(base / f"closed-{index}"), spelling)
            for index, spelling in enumerate(CLOSED_SPELLINGS)
        },
        "default_without_projection": capture_default_without_projection(Sandbox(base / "default")),
        "other_step_failure": capture_other_step_failure(Sandbox(base / "other-step")),
        "residue_default": capture_residue_default(Sandbox(base / "residue-default")),
        "residue_related_unreadable": capture_residue_related_unreadable(
            Sandbox(base / "residue-related")
        ),
        "residue_closed_related_unreadable": capture_residue_related_unreadable(
            Sandbox(base / "residue-closed-related"), closed=True
        ),
        "residue_closed_with_projection": capture_residue_closed_with_projection(
            Sandbox(base / "residue-closed-projection")
        ),
        "target": TARGET,
    }
    return record


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="cascade-followups-golden.") as raw:
        record = capture_all(Path(raw))
    sys.stdout.write(json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

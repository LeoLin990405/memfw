"""Fixtures for the cases that look at stores under another vault key.

Requirement: vault key 使用规范化后的真实路径（仅开关开启）

Black box.  Every store under another key is created by the public commands:
either with the cascade switch off under another spelling of this vault's own
path (the key is then computed the way it was before the upgrade), or from a
second synthetic vault.  Nothing here reads src/ or packages/.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from delete_cascade_support import (
    CONTROL_ID,
    TARGET_ID,
    Sandbox,
    create_usage_db,
    host_paths_in,
    seed_rows,
)

#: The format marker the public build command writes into a registry file.
REGISTRY_FORMAT = "memfw-derived-stores/1"

MENTION_COLUMNS = ("memory_id", "app", "session_id", "first_seen", "last_seen")
USED_COLUMNS = ("memory_id", "app", "session_id", "used_at")
SEEN = "2026-03-01T00:00:00Z"

#: The two remedies the spec pins for other-key items, verbatim.
LISTS_REMEDY = (
    "a store under the vault key in detail lists the memory: if it is this "
    "vault's (written before the upgrade under another spelling of the vault "
    "path), remove or rebuild it; if it belongs to another vault (a copy), "
    "delete the memory there"
)
UNREADABLE_REMEDY = (
    "a store under another vault key (detail; none when its directory could "
    "not be listed) could not be read: make it readable and run forget residue "
    "again; if it is this vault's (written before the upgrade under another "
    "spelling of the vault path), remove or rebuild it"
)

#: The memory a second, independent vault holds.
OTHER_MEMORY_ID = "m-other0000004"
OTHER_TITLE = "Synthetic other note"
OTHER_BODY = "Gamma body text about doodads and their synthetic tolerances."

#: The name this vault's directory really has on disk, and the spelling the
#: pre-upgrade world used.
REAL_NAME = "MemVault"
OLD_NAME = "MEMVAULT"


@dataclass(frozen=True)
class OldKeyWorld:
    """This vault plus the projections a pre-upgrade run left under another key."""

    sandbox: Sandbox
    real_vault: Path
    old_spelling: Path
    key: str
    corroboration: Path
    usage: Path
    bm25s_key_dir: Path
    registry_dir: Path


def filesystem_is_case_insensitive(root: Path) -> bool:
    """True when two spellings of one directory name name the same directory."""

    probe = root / "OtherKeyProbe"
    probe.mkdir()
    try:
        return (root / "otherkeyprobe").is_dir() and (root / "OTHERKEYPROBE").is_dir()
    finally:
        probe.rmdir()


def canonical_key(vault: Path) -> str:
    """The key the spec's manual-cleanup recipe computes for a canonical path."""

    return hashlib.sha256(os.path.realpath(str(vault)).encode()).hexdigest()[:24]


def corroboration_vault_path(db: Path) -> str:
    """The vault path a corroboration projection recorded (read-only)."""

    uri = "file:" + str(db) + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        row = connection.execute(
            "SELECT value FROM meta WHERE key = 'vault_path'"
        ).fetchone()
    finally:
        connection.close()
    assert row is not None, f"corroboration 库应当记录 vault_path：{db}"
    return str(row[0])


def build_old_key_world(sandbox: Sandbox) -> OldKeyWorld:
    """Build this vault and leave corroboration, usage and bm25s under the old key.

    The switch is off while the projections are written, so every command uses
    the pre-upgrade rule and keys them by the spelling the caller used.  The
    caller turns the switch back on afterwards.
    """

    real = sandbox.root / REAL_NAME
    sandbox.vault = real
    assert sandbox.init_vault().rc == 0, "vault 初始化失败"
    sandbox.add_target_and_control()
    old = sandbox.root / OLD_NAME
    sandbox.set_cascade(False)

    run = sandbox.memfw("corroboration", "rebuild", "-r", str(old))
    assert run.rc == 0, f"corroboration rebuild 失败：{run}"
    corroboration = Path(run.json()["path"])
    key = corroboration.name.split(".")[0]
    seed_rows(
        corroboration,
        "mentions",
        MENTION_COLUMNS,
        [
            (TARGET_ID, "acceptance", "s-1", SEEN, SEEN),
            (CONTROL_ID, "acceptance", "s-2", SEEN, SEEN),
        ],
    )
    usage = sandbox.usage_path(corroboration)
    create_usage_db(usage)
    seed_rows(
        usage,
        "used",
        USED_COLUMNS,
        [
            (TARGET_ID, "acceptance", "s-1", SEEN),
            (CONTROL_ID, "acceptance", "s-2", SEEN),
        ],
    )
    built = sandbox.bm25s("build", "--vault", str(old))
    assert built.rc == 0, f"bm25s 建库失败：{built}"
    key_dir = sandbox.bm25s_root() / key
    assert key_dir.is_dir(), f"旧写法应当留下自己的 vault key 目录：{key_dir}"

    assert key != canonical_key(real), (
        "前置条件：旧写法的 key 必须与规范 key 不同，否则本用例测不到 other_key："
        f"{key} == {canonical_key(real)}"
    )
    assert corroboration_vault_path(corroboration) == str(old), (
        "前置条件：旧 key 的 corroboration 必须记录旧写法路径，归属才能被确认"
    )
    docs = sandbox.bm25s_docs()
    assert len(docs) == 1, f"应当恰好一个 bm25s 构建：{docs}"
    listed = json.loads(docs[0].read_text(encoding="utf-8")).get("ids", [])
    assert TARGET_ID in listed, f"前置条件：旧 key 的构建应当列出目标：{listed}"

    return OldKeyWorld(
        sandbox=sandbox,
        real_vault=real,
        old_spelling=old,
        key=key,
        corroboration=corroboration,
        usage=usage,
        bm25s_key_dir=key_dir,
        registry_dir=sandbox.derived_registry_dir(),
    )


def copy_vault(source: Path, target: Path) -> Path:
    """A byte copy of a vault: the cp -R copy the spec's known issues name."""

    shutil.copytree(source, target)
    return target


def fresh_vault(sandbox: Sandbox, path: Path) -> Path:
    """A second, independent vault holding one other memory."""

    run = sandbox.memfw("init", str(path))
    assert run.rc == 0, f"第二个 vault 初始化失败：{run}"
    run = sandbox.memfw(
        "add",
        "--root",
        str(path),
        "--id",
        OTHER_MEMORY_ID,
        "--title",
        OTHER_TITLE,
        "--body",
        OTHER_BODY,
        "--privacy",
        "public",
    )
    assert run.rc == 0, f"第二个 vault 写入失败：{run}"
    return path


def build_external_related(sandbox: Sandbox, vault: Path, db: Path) -> Path:
    """Build a related projection of `vault` into `db`, registered under its key."""

    db.parent.mkdir(parents=True, exist_ok=True)
    run = sandbox.memfw(
        "memory-related-build", "-r", str(vault), "--related-db", str(db)
    )
    assert run.rc == 0, f"memory-related-build 失败：{run}"
    assert db.is_file(), f"related 库应当写出文件：{db}"
    return db


def other_key_checks(report: Any, store: str | None = None) -> list[dict[str, Any]]:
    """The checks residue reports with origin other_key, optionally one store."""

    return [
        check
        for check in report["checks"]
        if check.get("origin") == "other_key"
        and (store is None or check["store"] == store)
    ]


def one_warning_line(run: Any, sandbox: Sandbox) -> str:
    """delete committed and printed exactly one safe warning line."""

    assert not run.timed_out, f"delete 没有在限时内返回：{run}"
    assert run.rc == 0, f"读不出的派生库不得阻止已提交的删除：{run}"
    lines = [line for line in run.err.splitlines() if line.strip()]
    assert len(lines) == 1, (
        f"级联失败应当恰好打一行 stderr 提示，实际 {len(lines)} 行：{run.err!r}"
    )
    line = lines[0]
    assert "forget residue" in line, f"这一行应当指向 memfw forget residue：{line!r}"
    assert "Traceback" not in run.err, f"提示不得含 Traceback：{run.err!r}"
    assert host_paths_in(run.err, sandbox) == [], f"提示不得含主机路径：{run.err!r}"
    return line


def summary_line(run: Any, sandbox: Sandbox) -> str:
    """residue printed exactly one summary line, without paths or a traceback."""

    lines = [line for line in run.err.splitlines() if line.strip()]
    assert len(lines) == 1, (
        f"有读取失败时 residue 应恰好一行 stderr 汇总，实际 {len(lines)} 行：{run.err!r}"
    )
    line = lines[0]
    assert "Traceback" not in run.err, f"汇总行不得含 Traceback：{run.err!r}"
    assert host_paths_in(run.err, sandbox) == [], f"汇总行不得含主机路径：{run.err!r}"
    return line

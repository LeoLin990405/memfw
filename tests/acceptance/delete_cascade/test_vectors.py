"""Semantic vectors go with the item they belong to.

Requirement: 删除级联清理派生存储
Scenario: 语义向量随条目一起删除

The spec calls this scenario optional for acceptance because it needs a local
embedding stand-in.  The suite starts one: a deterministic loopback HTTP stub
(see _embedding_stub.py) that answers the OpenAI-shaped embedding request
memfw sends.  No external network is used.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from delete_cascade_support import (
    BIN_DIR,
    CONTROL_ID,
    TARGET_ID,
    Sandbox,
    checks_by_store,
    count_rows,
)

#: The dimension the stub is asked for. Small, so the build stays quick.
DIMENSION = 32


@pytest.fixture()
def embedding_url() -> str:
    """A loopback embedding endpoint, started and stopped per test."""

    stub = Path(__file__).with_name("_embedding_stub.py")
    env = {
        "MEMFW_STUB_DIM": str(DIMENSION),
        "PATH": str(BIN_DIR) + ":" + "/usr/bin:/bin",
    }
    proc = subprocess.Popen(
        [sys.executable, str(stub)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
    )
    try:
        assert proc.stdout is not None
        port_line = proc.stdout.readline().strip()
        assert port_line.isdigit(), (
            f"嵌入替身没有报出端口：{port_line!r}；stderr：{proc.stderr.read() if proc.stderr else ''}"
        )
        yield "http://127.0.0.1:" + port_line + "/embeddings"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            proc.kill()


def _item_rowid(db: Path, memory_id: str) -> int:
    import sqlite3

    connection = sqlite3.connect("file:" + str(db) + "?mode=ro", uri=True)
    try:
        row = connection.execute(
            "SELECT rowid FROM related_items WHERE source = 'memory' AND id = ?",
            (memory_id,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None, f"related_items 里应当有 {memory_id}"
    return int(row[0])


def _vector_rowids(db: Path) -> set[int]:
    """Rowids present in the vec0 vector table.

    The vec0 virtual table itself needs the sqlite-vec extension to be queried,
    but its rowids shadow table is plain SQLite, so the test can read it
    without loading the extension.
    """

    import sqlite3

    connection = sqlite3.connect("file:" + str(db) + "?mode=ro", uri=True)
    try:
        rows = connection.execute("SELECT rowid FROM related_vectors_rowids").fetchall()
    finally:
        connection.close()
    return {int(row[0]) for row in rows}


def test_the_vector_of_the_deleted_item_is_removed_with_it(vault: Sandbox, embedding_url: str) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: 语义向量随条目一起删除

    GIVEN a related projection built with semantic vectors from a local
    deterministic embedding stub, holding both the target and the control.
    WHEN the target is deleted.
    THEN the vector row that belonged to the target item is gone, the control
    vector is still there, and residue reports the related store clean.

    New behaviour: on the baseline the vector row survives the delete.
    """

    built = vault.build_related(
        "--embedding-url",
        embedding_url,
        "--dimension",
        str(DIMENSION),
    )
    assert built.rc == 0, f"带向量的 memory-related-build 失败：{built}"
    payload = built.json()
    assert payload["semantic_edges"] > 0, (
        f"嵌入替身应当让构建写出语义边：{payload}"
    )

    db = vault.related_db()
    target_rowid = _item_rowid(db, TARGET_ID)
    control_rowid = _item_rowid(db, CONTROL_ID)
    assert target_rowid != control_rowid
    before = _vector_rowids(db)
    assert {target_rowid, control_rowid} <= before, (
        f"两条记忆都应当有向量行：{before}"
    )

    deleted = vault.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    assert deleted.err.strip() == "", (
        f"向量删除成功时不应有提示：{deleted.err!r}"
    )

    assert db.is_file(), "向量表可加载时 related 文件应保留（只删行）"
    after = _vector_rowids(db)
    assert target_rowid not in after, (
        f"目标条目的向量行应当被删除：{after}"
    )
    assert control_rowid in after, (
        f"对照条目的向量行应当保留：{after}"
    )
    assert count_rows(db, "SELECT COUNT(*) FROM related_items") == 1, (
        "related_items 应当只剩对照一条"
    )

    rc, report = vault.residue_json(TARGET_ID)
    assert rc == 0, f"residue 应干净退出：{rc}；报告：{report}"
    assert all(check["residue"] is False for check in checks_by_store(report)["related"]), (
        f"related 应无残留：{report}"
    )


def test_the_whole_related_file_goes_when_sqlite_vec_cannot_be_loaded(
    vault: Sandbox, embedding_url: str, tmp_path: Path
) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: 语义向量随条目一起删除

    The second half of the scenario: when the vector table exists but the
    sqlite-vec extension cannot be loaded, the cascade must delete the whole
    related file rather than keep a file it cannot prove is clean, and residue
    must then report it clean (a missing file is no residue).

    The extension is hidden from the delete process only, by putting a module
    named sqlite_vec that raises on import earlier on its PYTHONPATH.  No
    product code is touched.

    New behaviour: on the baseline the related file survives either way.
    """

    built = vault.build_related(
        "--embedding-url",
        embedding_url,
        "--dimension",
        str(DIMENSION),
    )
    assert built.rc == 0, f"带向量的 memory-related-build 失败：{built}"
    db = vault.related_db()
    assert _vector_rowids(db), "构建后应当有向量行"

    shadow = tmp_path / "no-sqlite-vec"
    shadow.mkdir(parents=True, exist_ok=True)
    (shadow / "sqlite_vec.py").write_text(
        "raise ImportError('simulated: sqlite-vec is not installed')\n",
        encoding="utf-8",
    )

    deleted = vault.delete(TARGET_ID, extra_env={"PYTHONPATH": str(shadow)})
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    assert deleted.out.strip() == f"Deleted {TARGET_ID}; rollback is unavailable"

    assert not db.exists(), (
        "sqlite-vec 加载不了时应当整份删除 related 文件（不能证明向量删了就不留）"
    )
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db) + suffix).exists(), (
            f"related 的 {suffix} 旁路文件也应一并删除"
        )

    rc, report = vault.residue_json(TARGET_ID)
    assert rc == 0, f"文件不存在等于无残留，residue 应干净退出：{rc}；报告：{report}"
    grouped = checks_by_store(report)
    assert "related" in grouped, f"residue 应当仍报告 related 被检查过：{sorted(grouped)}"
    assert all(check["residue"] is False for check in grouped["related"]), (
        f"related 应无残留：{grouped['related']}"
    )
    assert all(check["present"] is False for check in grouped["related"]), (
        f"related 文件已不存在，检查应为 present: false：{grouped['related']}"
    )

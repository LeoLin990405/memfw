"""A vector must not outlive the item it was built for.

Requirement: 删除级联清理派生存储 / residue 检查范围
Audit finding I-3: a lexical rebuild deletes and re-inserts related_items but
leaves related_vectors alone, so the vector rows and the item rows drift apart.
r1 then deleted the vector row that matched the target's *current* rowid, which
left the target's own vector behind, and residue never looked at the vector
table at all.

The ruling allows two repairs: prove which vector belongs to which memory and
delete the right one, or delete the whole related file so the next build
rebuilds it.  Either way the vector that was built for the target must not
survive the delete, and residue must account for the vector table.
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
    related_item_rowid,
    related_vector_rowids,
)

#: The dimension the stub is asked for.  Small, so the build stays quick.
DIMENSION = 32

#: A third memory whose id sorts before both existing ids, so the lexical
#: rebuild re-inserts the items in a different order and the target's rowid
#: moves away from the rowid its vector was written under.
LEADING_ID = "m-aaa0000000003"
LEADING_TITLE = "Synthetic leading note"
LEADING_BODY = "Gamma body text about sprockets and their synthetic tolerances."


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


def _semantic_build(vault: Sandbox, embedding_url: str):
    built = vault.build_related(
        "--embedding-url",
        embedding_url,
        "--dimension",
        str(DIMENSION),
    )
    assert built.rc == 0, f"带向量的 memory-related-build 失败：{built}"
    payload = built.json()
    assert payload["semantic_edges"] > 0, f"嵌入替身应当让构建写出语义边：{payload}"
    return payload


def test_a_vector_built_for_the_target_does_not_survive_a_lexical_rebuild(
    vault: Sandbox, embedding_url: str
) -> None:
    """Audit I-3 (new behaviour).

    GIVEN a related projection built with semantic vectors, then one more
    memory, then a rebuild without embeddings, so the item rowids move while
    the vector table keeps the old rowids.
    WHEN the target is deleted and residue runs.
    THEN the vector row that was built for the target is gone (or the whole
    related file is gone), and residue accounts for the vector table by
    reporting related_vectors for the deleted memory.

    New behaviour: on r1 the target's vector row survives the delete and
    residue reports no related_vectors row at all.
    """

    _semantic_build(vault, embedding_url)
    db = vault.related_db()
    target_rowid = related_item_rowid(db, TARGET_ID)
    assert target_rowid in related_vector_rowids(db), (
        f"语义建库后目标条目应当有向量行：{related_vector_rowids(db)}"
    )

    added = vault.add_memory(LEADING_ID, LEADING_TITLE, LEADING_BODY)
    assert added.rc == 0, f"新增记忆失败：{added}"
    rebuilt = vault.build_related()
    assert rebuilt.rc == 0, f"纯词法重建失败：{rebuilt}"
    assert rebuilt.json()["semantic_edges"] == 0, (
        f"这次重建不带嵌入，不应写出语义边：{rebuilt.out}"
    )
    moved_rowid = related_item_rowid(db, TARGET_ID)
    assert moved_rowid != target_rowid, (
        "前置条件：词法重建后目标条目的 rowid 应当已经离开它的向量行，"
        f"否则这个用例不再复现审计的触发条件（仍是 {target_rowid}）"
    )

    deleted = vault.delete(TARGET_ID)
    assert not deleted.timed_out, f"delete 没有在限时内返回：{deleted}"
    assert deleted.rc == 0, f"delete 失败：{deleted}"

    rc, report = vault.residue_json(TARGET_ID)
    related_checks = checks_by_store(report)["related"]
    if db.is_file():
        surviving = related_vector_rowids(db)
        assert target_rowid not in surviving, (
            f"为被删记忆建的向量行不应当留下：{sorted(surviving)}"
        )
        for check in related_checks:
            rows = check["rows"]
            assert "related_vectors" in rows, (
                f"related 文件还在，residue 必须核对向量表：{check}"
            )
            assert rows["related_vectors"] == 0, (
                f"被删记忆不应再有向量行：{check}"
            )
        assert rc == 0, f"向量行已清干净时 residue 应干净退出，实际 {rc}：{report}"
    else:
        assert rc == 0, f"related 文件整份删除等于无残留，实际 {rc}：{report}"
        assert report["clean"] is True, f"clean 应为真：{report}"


def test_a_vector_of_a_memory_whose_file_is_gone_is_reported_as_residue(
    vault: Sandbox, embedding_url: str
) -> None:
    """Audit I-3 positive control (new behaviour).

    The counter has to be able to report something, otherwise "0" proves
    nothing.  A memory whose file is gone while its vector row is still in the
    related projection must be reported as residue, with the vector row counted.

    New behaviour: on r1 residue reports no related_vectors row at all.
    """

    _semantic_build(vault, embedding_url)
    db = vault.related_db()
    control_rowid = related_item_rowid(db, CONTROL_ID)
    assert control_rowid in related_vector_rowids(db), (
        f"语义建库后对照条目应当有向量行：{related_vector_rowids(db)}"
    )

    vault.memory_file(CONTROL_ID).unlink()
    reindexed = vault.build_index()
    assert reindexed.rc == 0, f"index rebuild 失败：{reindexed}"
    rebuilt = vault.build_related()
    assert rebuilt.rc == 0, f"纯词法重建失败：{rebuilt}"

    rc, report = vault.residue_json(CONTROL_ID)
    assert rc == 1, f"文件已不在而派生行还在，退出码应为 1，实际 {rc}：{report}"
    assert "related" in report["residue"], f"residue 列表应含 related：{report['residue']}"
    check = checks_by_store(report)["related"][0]
    rows = check["rows"]
    assert "related_vectors" in rows, f"residue 必须核对向量表：{check}"
    assert rows["related_vectors"] >= 1, (
        f"仍然存在的向量行应当被数到：{check}"
    )
    assert check["residue"] is True, f"related 应报残留：{check}"
    assert check.get("remedy"), f"残留的 store 应给 remedy：{check}"

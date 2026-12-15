"""forget-residue spec, Requirement: residue 检查 typed-edge 投影.

With the switch on, ``memfw forget residue <id>`` checks this vault's
typed-edge projection as store ``edges``: ``rows.outgoing`` counts the rows
with the memory as source, ``rows.incoming`` the rows with it as memory-kind
target; a missing projection keeps exactly one ``present: false`` check; an
unreadable or mismatched projection is ``error: "unverified"`` with a reason,
counted as residue, and named in the one G3 stderr summary line.

Rulings that set expected values here (2026-12-15, as recommended in the card):

* Q1 -- m-keep refers to m-del with ``related`` (memory-kind incoming edge)
  and ``about`` (a concept node "m-del", not an endpoint);
* Q2 -- memory-kind incoming rows of a deleted memory count as residue too
  (``graph rebuild`` drops edges to a memory that does not exist, so they are
  not regenerated live content);
* Q6 -- the remedy for residual edges is ``memfw graph rebuild``.
"""

from __future__ import annotations

import os
import shutil

from cascade_followups_support import (
    BODIES,
    EDGES_REMEDY,
    KEEP,
    RELATION_LINES,
    RESIDUE_WARNING_PREFIX,
    TARGET,
    Sandbox,
    assert_clean_stderr,
    assert_world_edges,
    incoming_rows,
    one_check,
    sha256_file,
    warning_names,
)


def _edges_check(report: dict) -> dict:
    """The single edges check of this vault (no other vault key exists here)."""

    return one_check(report, "edges")


def test_fr_r1_s1_edges_left_behind_by_a_closed_delete_are_reported(
    built_world: Sandbox,
) -> None:
    """Requirement: residue 检查 typed-edge 投影
    Scenario: 删除后的边残留被报告

    GIVEN the 通用约定 vault after graph rebuild; m-del is deleted with
    ``delete: {cascade_derived: false}`` (its edges stay), then the switch is
    turned back on.
    WHEN ``memfw forget residue m-del -r <vault>`` runs.
    THEN exit code 1; ``residue`` names ``edges``; the edges check has
    ``rows.outgoing`` >= 3 (about, evidence, superseded_by) and
    ``rows.incoming`` >= 1 (m-keep's related, Q1), is residue and carries the
    remedy ``memfw graph rebuild`` (Q6); stdout carries no memory body and no
    absolute path.

    New behaviour: v0.8.2 has no edges check and reports the memory clean.
    """

    assert_world_edges(built_world.edge_rows())
    built_world.set_switch("false")
    deleted = built_world.delete()
    assert deleted.rc == 0, f"关闭态删除应成功：{deleted}"
    built_world.set_switch("true")

    run = built_world.residue()
    report = run.json()

    assert run.rc == 1, f"有残留时退出码应为 1：{run.rc}\n{run.out}"
    assert "edges" in report["residue"], f"residue 应含 edges：{report['residue']}"
    check = _edges_check(report)
    assert check["rows"].get("outgoing", 0) >= 3, f"rows.outgoing 应 >= 3：{check}"
    assert check["rows"].get("incoming", 0) >= 1, (
        f"rows.incoming 应 >= 1（m-keep 的 related）：{check}"
    )
    assert check["residue"] is True, f"edges 检查应算残留：{check}"
    assert check.get("remedy") == EDGES_REMEDY, f"remedy 应为 {EDGES_REMEDY!r}：{check}"
    for memory_id, body in BODIES.items():
        assert body not in run.out, f"stdout 不得含记忆正文（{memory_id}）"
    assert built_world.host_paths_in(run.out) == [], f"stdout 不得含绝对路径：{run.out}"
    assert_clean_stderr(run, built_world)


def test_fr_r1_q2_a_memory_kind_incoming_edge_alone_is_residue(world: Sandbox) -> None:
    """Requirement: residue 检查 typed-edge 投影
    Scenario: 删除后的边残留被报告 -- question Q2 variant (incoming only)

    GIVEN the 通用约定 vault except that m-del carries no relation of its own
    (no outgoing edge); m-keep still has ``related: [m-del]``; graph rebuild;
    m-del deleted with the switch off, then the switch turned back on.
    WHEN ``memfw forget residue m-del`` runs.
    THEN the edges check has ``rows.outgoing`` 0 and ``rows.incoming`` 1 and,
    per Q2, counts as residue: exit code 1, ``residue`` names ``edges``,
    remedy ``memfw graph rebuild``.

    New behaviour: v0.8.2 has no edges check.
    """

    _drop_relations_of_target(world)
    world.graph_rebuild()
    rows = world.edge_rows()
    assert [row for row in rows if row["source"] == TARGET] == [], (
        f"前置条件：m-del 没有起点边：{rows}"
    )
    assert [(row["relation"], row["source"]) for row in incoming_rows(rows)] == [
        ("related", KEEP)
    ], f"前置条件：应恰有 m-keep → m-del 的 related 终点边：{rows}"
    world.set_switch("false")
    assert world.delete().rc == 0
    world.set_switch("true")

    run = world.residue()
    report = run.json()
    check = _edges_check(report)

    assert check["rows"].get("outgoing") == 0, f"rows.outgoing 应为 0：{check}"
    assert check["rows"].get("incoming") == 1, f"rows.incoming 应为 1：{check}"
    assert check["residue"] is True, f"Q2：memory 类终点边也算残留：{check}"
    assert "edges" in report["residue"], f"residue 应含 edges：{report['residue']}"
    assert run.rc == 1, f"有残留时退出码应为 1：{run.rc}"
    assert check.get("remedy") == EDGES_REMEDY, f"remedy 应为 {EDGES_REMEDY!r}：{check}"


def _drop_relations_of_target(world: Sandbox) -> None:
    """Remove the relation lines this suite added to m-del, then register the edit."""

    path = world.memory_file(TARGET)
    text = path.read_text(encoding="utf-8")
    assert RELATION_LINES[TARGET] in text, "前置条件：m-del 应带本套件加的关系行"
    path.write_text(text.replace(RELATION_LINES[TARGET], ""), encoding="utf-8")
    run = world.memfw("fsck", "-r", str(world.vault))
    assert run.rc == 0, f"memfw fsck 失败：{run}"


def test_fr_r1_s2_after_a_cascading_delete_the_edges_are_clean(built_world: Sandbox) -> None:
    """Requirement: residue 检查 typed-edge 投影
    Scenario: 级联删除后 edges 干净

    GIVEN the 通用约定 vault after graph rebuild; m-del deleted with the switch on.
    WHEN ``memfw forget residue m-del`` runs.
    THEN the edges check exists with ``rows.outgoing`` 0 and ``rows.incoming``
    0, and ``residue`` does not name ``edges``.

    New behaviour: v0.8.2 has no edges check.
    """

    assert built_world.delete().rc == 0
    report = built_world.residue().json()
    check = _edges_check(report)

    assert check.get("present") is True, f"投影存在，edges 检查应为 present: true：{check}"
    assert check["rows"].get("outgoing") == 0, f"rows.outgoing 应为 0：{check}"
    assert check["rows"].get("incoming") == 0, f"rows.incoming 应为 0：{check}"
    assert "edges" not in report["residue"], f"residue 不应含 edges：{report['residue']}"


def test_fr_r1_s3_only_incoming_rows_after_a_rebuild(built_world: Sandbox) -> None:
    """Requirement: residue 检查 typed-edge 投影
    Scenario: 只剩终点边时不算残留

    GIVEN m-del deleted with the cascade (m-keep's frontmatter still names
    m-del in ``about`` and ``related``), then ``memfw graph rebuild`` again.
    WHEN ``memfw forget residue m-del`` runs.
    THEN ``rows.outgoing`` is 0 and ``rows.incoming`` equals the number of
    memory-kind rows that actually point at m-del after the rebuild (the
    concept-kind ``about`` row is not one of them, Q1); whether ``residue``
    names ``edges`` follows Q2: only when that number is above 0 (the spec's
    "residue 不含 edges" holds when the rebuild regenerates no such row).

    New behaviour: v0.8.2 has no edges check.
    """

    assert built_world.delete().rc == 0
    built_world.graph_rebuild()
    rows = built_world.edge_rows()
    actual_incoming = len(incoming_rows(rows))
    concept = [row for row in rows if row["target"] == TARGET and row["target_kind"] == "concept"]
    assert len(concept) == 1, (
        f"前置条件：rebuild 后 m-keep 的 about: [m-del] 仍是 concept 行：{rows}"
    )

    report = built_world.residue().json()
    check = _edges_check(report)

    assert check["rows"].get("outgoing") == 0, f"rows.outgoing 应为 0：{check}"
    assert check["rows"].get("incoming") == actual_incoming, (
        f"rows.incoming 应等于 rebuild 后实际指向 m-del 的 memory 类行数 {actual_incoming}：{check}"
    )
    assert ("edges" in report["residue"]) is (actual_incoming > 0), (
        f"Q2：只有仍有 memory 类终点行时 residue 才含 edges（实际 {actual_incoming} 行）："
        f"{report['residue']}"
    )


def test_fr_r1_s4_an_unreadable_projection_is_unverified(built_world: Sandbox) -> None:
    """Requirement: residue 检查 typed-edge 投影
    Scenario: 投影读不了

    GIVEN m-del deleted with the cascade, then the projection file mode 0000.
    WHEN ``memfw forget residue m-del`` runs.
    THEN exit code 1; the edges check is ``error: "unverified"``,
    ``reason: "permission_denied"``, ``residue: true``; stderr is exactly one
    line starting with the G3 residue summary and containing
    ``edges: permission_denied``; stdout is valid JSON.

    New behaviour: v0.8.2 has no edges check.
    """

    assert built_world.delete().rc == 0
    db = built_world.edges_path()
    os.chmod(db, 0)
    try:
        run = built_world.residue()
    finally:
        os.chmod(db, 0o600)

    report = run.json()
    check = _edges_check(report)
    assert run.rc == 1, f"读不出的投影按残留处理，退出码应为 1：{run.rc}"
    assert check.get("error") == "unverified", f"应为 error: unverified：{check}"
    assert check.get("reason") == "permission_denied", f"reason 应为 permission_denied：{check}"
    assert check["residue"] is True, f"读不出即残留：{check}"
    lines = run.err_lines()
    assert len(lines) == 1, f"stderr 应恰为一行汇总：{run.err!r}"
    assert lines[0].startswith(RESIDUE_WARNING_PREFIX), f"汇总行开头不符：{lines[0]!r}"
    assert "edges: permission_denied" in warning_names(lines[0], RESIDUE_WARNING_PREFIX), (
        f"汇总行应含 edges: permission_denied：{lines[0]!r}"
    )
    assert_clean_stderr(run, built_world)


def test_fr_r1_s5_a_projection_of_another_vault_is_unverified(built_world: Sandbox) -> None:
    """Requirement: residue 检查 typed-edge 投影
    Scenario: 投影身份不符

    GIVEN m-del deleted with the cascade, then the projection file overwritten
    by the projection another synthetic vault built (same ids, own HOME).
    WHEN ``memfw forget residue m-del`` runs.
    THEN the edges check is ``error: "unverified"``, ``residue: true`` and
    ``reason: "parse_error"`` (the spec's value; design §8 was not consulted,
    see README); the file keeps its sha256.

    New behaviour: v0.8.2 has no edges check.
    """

    assert built_world.delete().rc == 0
    other = Sandbox(built_world.root / "other-world")
    other.build_world()
    shutil.copyfile(other.graph_rebuild(), built_world.edges_path())
    before = sha256_file(built_world.edges_path())

    run = built_world.residue()
    report = run.json()
    check = _edges_check(report)

    assert check.get("error") == "unverified", f"身份不符应为 error: unverified：{check}"
    assert check["residue"] is True, f"身份不符即残留：{check}"
    assert check.get("reason") == "parse_error", f"reason 应为 parse_error：{check}"
    assert run.rc == 1, f"有残留时退出码应为 1：{run.rc}"
    assert sha256_file(built_world.edges_path()) == before, "residue 不得改动投影文件"
    assert_clean_stderr(run, built_world)


def test_fr_r1_s6_a_projection_never_built_keeps_one_placeholder(world: Sandbox) -> None:
    """Requirement: residue 检查 typed-edge 投影
    Scenario: 从未建过投影

    GIVEN the 通用约定 vault that never ran graph rebuild; m-del deleted with
    the switch on.
    WHEN ``memfw forget residue m-del`` runs.
    THEN ``checks`` holds exactly one ``store: "edges"`` item, with
    ``present: false``, and ``residue`` does not name ``edges``.

    New behaviour: v0.8.2 has no edges check.
    """

    assert world.delete().rc == 0
    assert not world.edges_path().exists(), "前置条件：从未建过投影"
    report = world.residue().json()
    check = _edges_check(report)

    assert check.get("present") is False, f"edges 占位应为 present: false：{check}"
    assert "edges" not in report["residue"], f"residue 不应含 edges：{report['residue']}"

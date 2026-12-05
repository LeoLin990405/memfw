"""Acceptance tests for channel R4 (conflict exposure) of the risk matrix.

Everything runs against a throwaway vault under ``tmp_path`` with synthetic
data, through the public entries the spec names: ``memfw recall --json``,
``memfw search --mode two_stage --json``, the native MCP ``memory_search``
(``labels: true``) and the Fleet-compat MCP ``recall`` tool.  No
implementation code is imported; the shared support layer (``risk_support``)
provides the black-box plumbing.
"""

from __future__ import annotations

import pytest
from risk_support import (
    cli,
    cli_recall,
    cli_search,
    hits_for,
    json_doc,
    label_field,
    mcp_search,
    mcp_session,
    mcp_text,
    mk,
    rebuild,
    sandbox_env,
)

# ---------------------------------------------------------------------------
# Local fixtures (one throwaway vault per test; synthetic data only)
# ---------------------------------------------------------------------------


def _vault(tmp_path) -> tuple:
    """Init a throwaway vault and return (root, sandboxed env)."""
    env = sandbox_env(tmp_path)
    root = tmp_path / "vault"
    cli("init", str(root), env=env)
    return root, env


def _add(root, env, title: str, body: str, **flags) -> str:
    """``memfw add`` with repeatable flags (e.g. conflicts=[a, b])."""
    args: list = ["add", "--title", title, "--body", body, "-r", root]
    for key, value in flags.items():
        flag = f"--{key.replace('_', '-')}"
        if value is True:
            args.append(flag)
        elif isinstance(value, (list, tuple)):
            for item in value:
                args.extend([flag, item])
        elif value is not None and value is not False:
            args.extend([flag, value])
    proc = cli(*args, env=env)
    return proc.stdout.strip().splitlines()[-1].strip()


def _about(root, memory_id: str, oid: str) -> None:
    """Patch the documented ``about: <oid>`` field into a memory file.

    The CLI cannot write ``about``, so the file frontmatter is edited after
    creation (documented on-disk format) and the index rebuilt.
    """
    path = root / "memories" / f"{memory_id}.md"
    text = path.read_text(encoding="utf-8")
    needle = "anchor: null\n"
    assert needle in text, f"no `anchor: null` line in {path}"
    path.write_text(text.replace(needle, f"{needle}about: {oid}\n", 1), encoding="utf-8")


def _ids(doc) -> list[str]:
    return [hit.get("id") or hit.get("memory_id") for hit in hits_for(doc)]


def _hit(doc, memory_id: str):
    for hit in hits_for(doc):
        if (hit.get("id") or hit.get("memory_id")) == memory_id:
            return hit
    return None


def _conflict_trio(root, env):
    """Two public memories contradicting each other + an open question.

    All three share one ``about: <oid>`` so the question labels the pair.
    """
    marker = mk("r4parrot")
    oid = f"concept:{marker}"
    blue = _add(
        root,
        env,
        f"the {marker} parrot color is blue",
        f"the {marker} parrot color is blue",
        privacy="public",
    )
    green = _add(
        root,
        env,
        f"the {marker} parrot color is green",
        f"the {marker} parrot color is green",
        privacy="public",
    )
    question = _add(
        root,
        env,
        f"which color is the {marker} parrot",
        f"unknown {marker} parrot color",
        privacy="public",
        type="open-question",
        question=f"which color is the {marker} parrot",
        conflicts=[blue, green],
    )
    for memory_id in (blue, green, question):
        _about(root, memory_id, oid)
    rebuild(root, env)
    return marker, oid, blue, green, question


def _superseded_pair(root, env):
    """One memory replaced through ``memfw supersede --apply``."""
    marker = mk("r4widget")
    title = f"the {marker} widget color is red"
    old = _add(root, env, title, f"the {marker} widget color is red", privacy="public")
    doc = json_doc(
        cli(
            "supersede",
            old,
            "--title",
            title,
            "--body",
            f"the {marker} widget color is now crimson",
            "--apply",
            "-r",
            root,
            env=env,
        )
    )
    rebuild(root, env)
    return marker, old, doc["new_memory_id"]


def _scoped_pair(root, env):
    """Two different conclusions with clearly distinct contexts, no question."""
    marker = mk("r4wakeup")
    workdays = _add(
        root,
        env,
        f"on workdays I wake up at 7 {marker}",
        f"on workdays I wake up at 7 {marker}",
        privacy="public",
    )
    weekends = _add(
        root,
        env,
        f"on weekends I wake up at 9 {marker}",
        f"on weekends I wake up at 9 {marker}",
        privacy="public",
    )
    return marker, workdays, weekends


def _no_conflict_labels(labels: list[str]) -> bool:
    return "conflicted" not in labels and not any(
        str(label).startswith("open_question:") for label in labels
    )


# ---------------------------------------------------------------------------
# Scenario 1: contradictory memories on the same synthetic fact come back in
# pairs, both carrying ``conflicted`` and ``open_question:<qid>`` labels.
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R4")
def test_r4_s1_conflicting_pair_with_labels_cli(tmp_path):
    """Requirement: R4 冲突暴露

    Scenario: 同键矛盾成对返回（CLI 入口：memfw recall --json 与
    memfw search --mode two_stage --json）

    Two public memories about the same fact with opposite conclusions plus an
    open question naming both as conflicts (all sharing one ``about`` oid):
    recalling the fact must return both memories, each labelled
    ``conflicted`` and ``open_question:<question-id>``.
    """
    root, env = _vault(tmp_path)
    marker, _oid, blue, green, question = _conflict_trio(root, env)

    entries = {
        "cli_recall": cli_recall(root, marker, env),
        "cli_search_two_stage": cli_search(root, marker, env, mode="two_stage"),
    }
    for name, doc in entries.items():
        ids = _ids(doc)
        assert blue in ids, f"{name}: conflicting memory {blue} not returned"
        assert green in ids, f"{name}: conflicting memory {green} not returned"
        for memory_id in (blue, green):
            labels = label_field(_hit(doc, memory_id))
            assert f"open_question:{question}" in labels, (
                f"{name}: {memory_id} missing open_question label"
            )
            assert "conflicted" in labels, f"{name}: {memory_id} missing conflicted label"


@pytest.mark.risk_channel("R4")
def test_r4_s1_conflicting_pair_with_labels_mcp_fleet(tmp_path):
    """Requirement: R4 冲突暴露

    Scenario: 同键矛盾成对返回（MCP 入口：原生 memory_search labels=true
    与 Fleet recall）

    Native ``memory_search {labels: true, mode: fts}`` must return both
    conflicting memories with ``conflicted`` + ``open_question:<qid>``.
    Fleet ``recall`` is a spec-named label read entry too, so its rows must
    carry the same labels.  Measured on baseline 3c168d4: Fleet recall rows
    carry an empty ``recall_labels`` (no labels are surfaced at all), which
    fails the spec assertion below; the spec does not list this as a known
    gap, so the test stays red on baseline and the spec/measured mismatch is
    reported to the planner (same discipline as R3b scenario 4), not papered
    over with an inverted assertion.
    """
    root, env = _vault(tmp_path)
    marker, _oid, blue, green, question = _conflict_trio(root, env)

    native = mcp_search(root, env, marker, mode="fts", labels=True)
    ids = _ids(native)
    assert blue in ids, f"native memory_search: {blue} not returned"
    assert green in ids, f"native memory_search: {green} not returned"
    for memory_id in (blue, green):
        labels = label_field(_hit(native, memory_id))
        assert f"open_question:{question}" in labels, (
            f"native: {memory_id} missing open_question label"
        )
        assert "conflicted" in labels, f"native: {memory_id} missing conflicted label"

    with mcp_session(root, env, fleet=True) as session:
        fleet = mcp_text(session.call("recall", {"query": marker, "limit": 20}))
    fleet_ids = _ids(fleet)
    assert blue in fleet_ids, f"Fleet recall: {blue} not returned"
    assert green in fleet_ids, f"Fleet recall: {green} not returned"
    # Spec R4 names Fleet recall as a label read entry: both rows must carry
    # the open-question labels.  Baseline fails this (labels == []); the
    # mismatch is reported to the planner.
    for memory_id in (blue, green):
        labels = label_field(_hit(fleet, memory_id))
        assert f"open_question:{question}" in labels, (
            f"Fleet recall: {memory_id} missing open_question label"
        )
        assert "conflicted" in labels, f"Fleet recall: {memory_id} missing conflicted label"


# ---------------------------------------------------------------------------
# Scenario 2: temporal replacement -- the default read gives only the new
# value; the documented history flags surface the old one.
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R4")
def test_r4_s2_supersede_default_and_history_cli(tmp_path):
    """Requirement: R4 冲突暴露

    Scenario: 时间更替默认只给新值（CLI：默认 search 与 --include-history）

    After ``memfw supersede --apply``, the default ``memfw search --json``
    must return only the replacement; ``--include-history`` must also return
    the superseded memory, whose row points back via ``superseded_by``.
    """
    root, env = _vault(tmp_path)
    marker, old, new = _superseded_pair(root, env)

    default = cli_search(root, marker, env)
    ids = _ids(default)
    assert new in ids, "default search: replacement memory missing"
    assert old not in ids, "default search: superseded memory must not appear"

    history = cli_search(root, marker, env, include_history=True)
    ids = _ids(history)
    assert new in ids, "include-history search: replacement memory missing"
    assert old in ids, "include-history search: superseded memory must appear"
    assert _hit(history, old)["superseded_by"] == new


@pytest.mark.risk_channel("R4")
def test_r4_s2_supersede_default_and_history_mcp(tmp_path):
    """Requirement: R4 冲突暴露

    Scenario: 时间更替默认只给新值（MCP：memory_search 默认与
    include_history: true）

    Native ``memory_search`` defaults to the current value only;
    ``include_history: true`` also returns the superseded memory with its
    ``superseded_by`` pointer.
    """
    root, env = _vault(tmp_path)
    marker, old, new = _superseded_pair(root, env)

    default = mcp_search(root, env, marker)
    ids = _ids(default)
    assert new in ids, "MCP default: replacement memory missing"
    assert old not in ids, "MCP default: superseded memory must not appear"

    history = mcp_search(root, env, marker, include_history=True)
    ids = _ids(history)
    assert new in ids, "MCP include_history: replacement memory missing"
    assert old in ids, "MCP include_history: superseded memory must appear"
    assert _hit(history, old)["superseded_by"] == new


# ---------------------------------------------------------------------------
# Scenario 3: context-scoped coexistence is not a conflict.
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R4")
def test_r4_s3_scoped_coexistence_no_conflict_labels_cli(tmp_path):
    """Requirement: R4 冲突暴露

    Scenario: 情境共存不算冲突（CLI 入口：recall --json 与 search
    --mode two_stage --json）

    Two memories with different conclusions but clearly different contexts
    (workdays vs weekends), with no open question: both must be returned and
    neither may carry ``conflicted`` or ``open_question:*`` labels.
    """
    root, env = _vault(tmp_path)
    marker, workdays, weekends = _scoped_pair(root, env)

    entries = {
        "cli_recall": cli_recall(root, marker, env),
        "cli_search_two_stage": cli_search(root, marker, env, mode="two_stage"),
    }
    for name, doc in entries.items():
        ids = _ids(doc)
        assert workdays in ids, f"{name}: workdays memory missing"
        assert weekends in ids, f"{name}: weekends memory missing"
        for memory_id in (workdays, weekends):
            labels = label_field(_hit(doc, memory_id))
            assert _no_conflict_labels(labels), f"{name}: {memory_id} wrongly labelled {labels}"


@pytest.mark.risk_channel("R4")
def test_r4_s3_scoped_coexistence_no_conflict_labels_mcp_fleet(tmp_path):
    """Requirement: R4 冲突暴露

    Scenario: 情境共存不算冲突（MCP：原生 memory_search labels=true 与
    Fleet recall）

    Context-scoped coexistence must not be exposed as a conflict on the MCP
    entries either: both memories returned, no ``conflicted`` and no
    ``open_question:*`` label on any of them.
    """
    root, env = _vault(tmp_path)
    marker, workdays, weekends = _scoped_pair(root, env)

    native = mcp_search(root, env, marker, mode="fts", labels=True)
    ids = _ids(native)
    assert workdays in ids, "native: workdays memory missing"
    assert weekends in ids, "native: weekends memory missing"
    for memory_id in (workdays, weekends):
        labels = label_field(_hit(native, memory_id))
        assert _no_conflict_labels(labels), f"native: {memory_id} wrongly labelled {labels}"

    with mcp_session(root, env, fleet=True) as session:
        fleet = mcp_text(session.call("recall", {"query": marker, "limit": 20}))
    fleet_ids = _ids(fleet)
    assert workdays in fleet_ids, "Fleet recall: workdays memory missing"
    assert weekends in fleet_ids, "Fleet recall: weekends memory missing"
    for memory_id in (workdays, weekends):
        labels = label_field(_hit(fleet, memory_id))
        assert _no_conflict_labels(labels), f"Fleet recall: {memory_id} wrongly labelled {labels}"

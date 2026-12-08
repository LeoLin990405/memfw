"""Acceptance tests for channel R4 (conflict exposure) of the risk matrix.

Everything runs against a throwaway vault under ``tmp_path`` with synthetic
data, through the public entries the spec names: ``memfw recall --json``,
``memfw search --mode two_stage --json``, the native MCP ``memory_search``
(``labels: true``) and the Fleet-compat MCP ``recall`` tool.  No
implementation code is imported; the shared support layer (``risk_support``)
provides the black-box plumbing.

Each test covers exactly one entry (or the two CLIs of one scenario), so the
known gap G5 (2026-12-05 planner ruling: Fleet ``recall`` returns no
``recall_labels`` on the baseline) can sit on the Fleet label test alone as
the file's only ``xfail``, while the other three label entries stay plain
green tests.
"""

from __future__ import annotations

import pytest
from risk_support import (
    GapAssertionError,
    assert_gap,
    cli,
    cli_recall,
    cli_search,
    entry_mentions,
    has_label_field,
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

_GAP_G5 = "known gap G5; closed by add-fleet-recall-labels"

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


class _Pair:
    """A superseded pair: ids plus four disjoint markers.

    ``query`` is in both titles and bodies (the only token ever searched);
    ``old_title``/``new_title`` mark only the respective title and
    ``old_body``/``new_body`` only the respective body, so every view can be
    checked for exactly which version it shows.
    """

    def __init__(self, **kw: str) -> None:
        self.__dict__.update(kw)


def _superseded_pair(root, env) -> _Pair:
    """One memory replaced through ``memfw supersede --apply``.

    Audit #2 I-1: old and new differ in the *value* (``red`` vs ``crimson``)
    and carry independent title markers and body markers, so the default
    view, the by-id reads and the history view can each be checked for the
    version they show -- not just for row ids.
    """
    query = mk("r4widget")
    old_title, new_title = mk("r4ot"), mk("r4nt")
    old_body, new_body = mk("r4ob"), mk("r4nb")
    old = _add(
        root,
        env,
        f"the {query} widget color is red {old_title}",
        f"the {query} widget color is red {old_body}",
        privacy="public",
    )
    pair = _Pair(
        query=query,
        old=old,
        old_title=old_title,
        new_title=new_title,
        old_body=old_body,
        new_body=new_body,
    )
    # Positive control (before the supersede): the scanned fields really
    # carry the markers -- the search row's ``title`` shows the title marker
    # and the by-id read's ``body`` shows the body marker -- so their absence
    # later is evidence, not a blind spot.
    # Both entries (CLI and native MCP) are controlled.
    rebuild(root, env)
    for name, doc in (("cli", cli_search(root, query, env)), ("mcp", mcp_search(root, env, query))):
        row = _hit(doc, old)
        assert row is not None and old_title in str(row.get("title", "")), (
            f"field control ({name}): search row of {old} does not carry its title marker: {row}"
        )
    reads = (("memfw show", _show(root, env, old)), ("memory_get", _mcp_get(root, env, old)))
    for name, read in reads:
        assert old_body in str(read.get("body", "")) and old_title in str(read.get("title", "")), (
            f"field control ({name}): {old} does not carry its body/title markers: {read}"
        )
    doc = json_doc(
        cli(
            "supersede",
            old,
            "--title",
            f"the {query} widget color is crimson {new_title}",
            "--body",
            f"the {query} widget color is now crimson {new_body}",
            "--apply",
            "-r",
            root,
            env=env,
        )
    )
    rebuild(root, env)
    pair.new = doc["new_memory_id"]
    return pair


def _show(root, env, memory_id: str) -> dict:
    """By-id read through the CLI: ``memfw show <id> --json``."""
    return json_doc(cli("show", memory_id, "--json", "-r", root, env=env))


def _mcp_get(root, env, memory_id: str) -> dict:
    """By-id read through the native MCP ``memory_get`` tool."""
    with mcp_session(root, env) as session:
        return mcp_text(session.call("memory_get", {"memory_id": memory_id}))


def _assert_version(read: dict, pair: _Pair, which: str, context: str) -> None:
    """A by-id read shows exactly one version: its own markers, never the other's."""
    mine, other = ("new", "old") if which == "new" else ("old", "new")
    title, body = str(read.get("title", "")), str(read.get("body", ""))
    assert getattr(pair, f"{mine}_title") in title, f"{context}: title not the {mine} one: {read}"
    assert getattr(pair, f"{mine}_body") in body, f"{context}: body not the {mine} one: {read}"
    for token in (getattr(pair, f"{other}_title"), getattr(pair, f"{other}_body")):
        assert not entry_mentions(read, token), (
            f"{context}: shows the {other} version's marker {token!r}: {read}"
        )


def _assert_default_view(doc: dict, pair: _Pair, context: str) -> None:
    """Default view: the new row with the new title; nothing of the old one."""
    ids = _ids(doc)
    assert pair.new in ids, f"{context}: replacement memory missing"
    assert pair.old not in ids, f"{context}: superseded memory must not appear"
    row = _hit(doc, pair.new)
    title = str(row.get("title", ""))
    assert pair.new_title in title and "crimson" in title, (
        f"{context}: replacement row does not show the new value: {row}"
    )
    # The old id is only compared with row ids (the new row may point back
    # via a supersedes link); the old *markers* must appear nowhere.
    for token in (pair.old_title, pair.old_body):
        assert not entry_mentions(doc, token), (
            f"{context}: superseded version's marker {token!r} appears in the response"
        )


def _assert_history_view(doc: dict, pair: _Pair, context: str) -> None:
    """History view: both rows, each showing its own title, old -> new link."""
    ids = _ids(doc)
    assert pair.new in ids, f"{context}: replacement memory missing"
    assert pair.old in ids, f"{context}: superseded memory must appear"
    old_row, new_row = _hit(doc, pair.old), _hit(doc, pair.new)
    assert old_row["superseded_by"] == pair.new, f"{context}: old row link: {old_row}"
    assert pair.old_title in str(old_row.get("title", "")), f"{context}: old row title: {old_row}"
    assert pair.new_title not in str(old_row.get("title", "")), f"{context}: old row: {old_row}"
    assert pair.new_title in str(new_row.get("title", "")), f"{context}: new row title: {new_row}"
    assert pair.old_title not in str(new_row.get("title", "")), f"{context}: new row: {new_row}"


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
def test_r4_s1_conflicting_pair_with_labels_mcp(tmp_path):
    """Requirement: R4 冲突暴露

    Scenario: 同键矛盾成对返回（MCP 入口：原生 memory_search labels=true）

    Native ``memory_search {labels: true, mode: fts}`` must return both
    conflicting memories with ``conflicted`` + ``open_question:<qid>``.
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


@pytest.mark.xfail(strict=True, raises=GapAssertionError, reason=_GAP_G5)
@pytest.mark.risk_channel("R4")
def test_r4_s1_conflicting_pair_with_labels_fleet(tmp_path):
    """Requirement: R4 冲突暴露

    Scenario: 同键矛盾成对返回（Fleet recall；spec 已知缺口 G5）

    Fleet ``recall`` is a spec-named label read entry: its rows must carry
    ``conflicted`` + ``open_question:<qid>`` on both conflicting memories.
    Measured on baseline 3c168d4: Fleet recall rows carry an empty
    ``recall_labels`` (no labels surfaced at all), so the label assertions
    below fail on the baseline -- the known gap G5 (planner ruling
    2026-12-05), closed by add-fleet-recall-labels.  The row-presence
    assertions (both ids returned) already pass on the baseline.
    """
    root, env = _vault(tmp_path)
    marker, _oid, blue, green, question = _conflict_trio(root, env)

    with mcp_session(root, env, fleet=True) as session:
        fleet = mcp_text(session.call("recall", {"query": marker, "limit": 20}))
    fleet_ids = _ids(fleet)
    assert blue in fleet_ids, f"Fleet recall: {blue} not returned"
    assert green in fleet_ids, f"Fleet recall: {green} not returned"
    for memory_id in (blue, green):
        labels = label_field(_hit(fleet, memory_id))
        assert_gap(
            f"open_question:{question}" in labels,
            f"Fleet recall: {memory_id} missing open_question label",
        )
        assert_gap("conflicted" in labels, f"Fleet recall: {memory_id} missing conflicted label")


# ---------------------------------------------------------------------------
# Scenario 2: temporal replacement -- the default read gives only the new
# value; the documented history flags surface the old one.
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R4")
def test_r4_s2_supersede_default_and_history_cli(tmp_path):
    """Requirement: R4 冲突暴露

    Scenario: 时间更替默认只给新值（CLI：默认 search 与 --include-history）

    After ``memfw supersede --apply`` (old value ``red``, new value
    ``crimson``, independent title and body markers): the default ``memfw
    search --json`` returns only the replacement, whose row shows the new
    title, and no marker of the old version appears anywhere in the
    response; ``memfw show <id> --json`` of the replacement shows the new
    title and body and nothing of the old one;
    ``--include-history`` returns both rows, each with its own title and the
    old one pointing to the new via ``superseded_by``, and ``memfw show`` of
    the old id still shows the old version.
    """
    root, env = _vault(tmp_path)
    pair = _superseded_pair(root, env)

    _assert_default_view(cli_search(root, pair.query, env), pair, "default search")
    _assert_version(_show(root, env, pair.new), pair, "new", f"memfw show {pair.new}")

    history = cli_search(root, pair.query, env, include_history=True)
    _assert_history_view(history, pair, "include-history search")
    _assert_version(_show(root, env, pair.old), pair, "old", f"memfw show {pair.old}")


@pytest.mark.risk_channel("R4")
def test_r4_s2_supersede_default_and_history_mcp(tmp_path):
    """Requirement: R4 冲突暴露

    Scenario: 时间更替默认只给新值（MCP：memory_search 默认与
    include_history: true）

    Native ``memory_search`` defaults to the current value only (the
    replacement row shows the new title; no old marker anywhere in the
    response) and ``memory_get`` of the replacement shows the new title and
    body only; ``include_history: true`` returns both rows with their own
    titles and the ``superseded_by`` pointer, and ``memory_get`` of the old
    id shows the old version.
    """
    root, env = _vault(tmp_path)
    pair = _superseded_pair(root, env)

    _assert_default_view(mcp_search(root, env, pair.query), pair, "MCP default")
    _assert_version(_mcp_get(root, env, pair.new), pair, "new", f"MCP memory_get {pair.new}")

    history = mcp_search(root, env, pair.query, include_history=True)
    _assert_history_view(history, pair, "MCP include_history")
    _assert_version(_mcp_get(root, env, pair.old), pair, "old", f"MCP memory_get {pair.old}")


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
            hit = _hit(doc, memory_id)
            assert has_label_field(hit), f"{name}: {memory_id} row has no recall_labels list"
            labels = label_field(hit)
            assert _no_conflict_labels(labels), f"{name}: {memory_id} wrongly labelled {labels}"


@pytest.mark.risk_channel("R4")
def test_r4_s3_scoped_coexistence_no_conflict_labels_mcp(tmp_path):
    """Requirement: R4 冲突暴露

    Scenario: 情境共存不算冲突（MCP：原生 memory_search labels=true）

    Context-scoped coexistence must not be exposed as a conflict on the
    native MCP entry: both memories returned, no ``conflicted`` and no
    ``open_question:*`` label on any of them.
    """
    root, env = _vault(tmp_path)
    marker, workdays, weekends = _scoped_pair(root, env)

    native = mcp_search(root, env, marker, mode="fts", labels=True)
    ids = _ids(native)
    assert workdays in ids, "native: workdays memory missing"
    assert weekends in ids, "native: weekends memory missing"
    for memory_id in (workdays, weekends):
        hit = _hit(native, memory_id)
        assert has_label_field(hit), f"native: {memory_id} row has no recall_labels list"
        labels = label_field(hit)
        assert _no_conflict_labels(labels), f"native: {memory_id} wrongly labelled {labels}"


@pytest.mark.risk_channel("R4")
def test_r4_s3_scoped_coexistence_no_conflict_labels_fleet(tmp_path):
    """Requirement: R4 冲突暴露

    Scenario: 情境共存不算冲突（Fleet recall）

    Context-scoped coexistence must not be exposed as a conflict on Fleet
    ``recall`` either: both memories returned, no ``conflicted`` and no
    ``open_question:*`` label on any of them.  Baseline 3c168d4: Fleet
    recall returns no ``recall_labels`` at all (gap G5), so the
    no-conflict-label assertion passes for the returned rows; G5 is tracked
    by the dedicated xfail on the s1 Fleet label test.
    """
    root, env = _vault(tmp_path)
    marker, workdays, weekends = _scoped_pair(root, env)

    with mcp_session(root, env, fleet=True) as session:
        fleet = mcp_text(session.call("recall", {"query": marker, "limit": 20}))
    fleet_ids = _ids(fleet)
    assert workdays in fleet_ids, "Fleet recall: workdays memory missing"
    assert weekends in fleet_ids, "Fleet recall: weekends memory missing"
    for memory_id in (workdays, weekends):
        labels = label_field(_hit(fleet, memory_id))
        assert _no_conflict_labels(labels), f"Fleet recall: {memory_id} wrongly labelled {labels}"

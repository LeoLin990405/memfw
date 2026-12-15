"""Acceptance tests for the privacy spec delta "文件已消失的命中不外泄".

Black box only: the suite drives the public ``memfw`` CLI and the public
Fleet stdio MCP server (``memfw-mcp --fleet-compat``) and never imports
anything under ``src/`` or ``packages/``.

Remote clearance is the Fleet layer's own default (``public,shared``): the
Fleet session is started without any clearance variable, which is exactly how
the spec describes "远程 clearance".

All tests share one module-scoped vault with four synthetic rows:

* a ``local-private`` row, an explicit ``public`` row and an explicit
  ``shared`` row whose Markdown files are deleted *after* the index was
  rebuilt (the index is never rebuilt again, so the FTS layer still knows
  all three rows),
* a surviving explicit ``public`` row that plays the positive control: it
  must still be returned after the deletion, so that "the search path is
  broken" can never fake a pass.

The Requirement has two branches and the suite asserts both of them
verbatim ("文件已消失的命中不外泄"):

* "远程 clearance 不放行该级别时 SHALL 丢弃整个命中：不返回 id、标题、
  snippet，也不返回把它标为 ``public`` 的字段" -- that is the
  ``local-private`` row: it must not show up at all,
* "被放行的 ``public`` / ``shared`` 命中可以带 ``source_error`` 返回，
  但其标签 SHALL NOT 宽于恢复出的级别（例如恢复为 ``shared`` 时不得标
  ``public``）" -- a released row may either be dropped whole or come back
  carrying ``source_error``; if it comes back, no privacy label of it may be
  wider than the level the entry recovered for it.

Ruling Q17 (2026-12-06) aligned the scenario's THEN with the requirement
body: a vanished hit either does not appear at all, or comes back carrying
``source_error`` with a label no wider than the level it recovered -- and in
no case is there a field that marks it ``public``.  The suite already
asserted that reading; the scenario text now says the same.

Every assertion here is therefore a negative one, so each test also
carries a positive control.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pl_support as ps
import pytest

# --- synthetic rows --------------------------------------------------------

PRIVATE_ID = "vanished-private-row"
PRIVATE_MARKER = "zzvanishedprivtoken"
PRIVATE_TITLE = "zzvanishedprivtitle"

PUBLIC_ID = "vanished-public-row"
PUBLIC_MARKER = "zzvanishedpubtoken"
PUBLIC_TITLE = "zzvanishedpubtitle"

SHARED_ID = "vanished-shared-row"
SHARED_MARKER = "zzvanishedsharedtoken"
SHARED_TITLE = "zzvanishedsharedtitle"

CONTROL_ID = "surviving-public-row"
CONTROL_MARKER = "zzsurvivingpubtoken"
CONTROL_TITLE = "zzsurvivingpubtitle"

#: Result-row fields that can carry a privacy level.
PRIVACY_FIELDS = ("privacy", "level", "privacy_level", "privacy_class", "sensitivity")

#: Label spellings that would present a row as public.
PUBLIC_LABELS = ("public", "privacy:public", "privacy: public")


# --- fixture ---------------------------------------------------------------


@pytest.fixture(scope="module")
def vanished_vault(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A vault in which two indexed rows lost their Markdown file.

    The index is rebuilt *before* the deletion and no index command runs
    afterwards, so the FTS layer still knows both rows while their files are
    gone -- the spec's GIVEN ("已被索引，随后在不重建索引的情况下删除其文件").
    """
    vault = tmp_path_factory.mktemp("vanished-vault")
    ps.init_vault(vault)
    private_file = ps.write_memory(
        vault,
        PRIVATE_ID,
        f"Body {PRIVATE_MARKER} unique body token.\n",
        privacy="local-private",
        title=PRIVATE_TITLE,
    )
    public_file = ps.write_memory(
        vault,
        PUBLIC_ID,
        f"Body {PUBLIC_MARKER} unique body token.\n",
        privacy="public",
        title=PUBLIC_TITLE,
    )
    shared_file = ps.write_memory(
        vault,
        SHARED_ID,
        f"Body {SHARED_MARKER} unique body token.\n",
        privacy="shared",
        title=SHARED_TITLE,
    )
    ps.write_memory(
        vault,
        CONTROL_ID,
        f"Body {CONTROL_MARKER} unique body token.\n",
        privacy="public",
        title=CONTROL_TITLE,
    )
    ps.rebuild_index(vault)

    # Precondition 1: every row is indexed and readable in the local view.
    for mid, marker in (
        (PRIVATE_ID, PRIVATE_MARKER),
        (PUBLIC_ID, PUBLIC_MARKER),
        (SHARED_ID, SHARED_MARKER),
        (CONTROL_ID, CONTROL_MARKER),
    ):
        proc = ps.cli_ok("search", marker, "-r", vault, "--json")
        ids = ps.result_ids(ps.cli_json(proc))
        assert mid in ids, (
            f"precondition failed: {mid} was not indexed; local search for "
            f"{marker!r} returned {ids}"
        )

    # Precondition 2: under the remote clearance the released rows (explicit
    # public and shared) are visible *before* their files vanish.
    with ps.mcp_session(vault, fleet=True) as session:
        for mid, marker in (
            (PUBLIC_ID, PUBLIC_MARKER),
            (SHARED_ID, SHARED_MARKER),
            (CONTROL_ID, CONTROL_MARKER),
        ):
            out = session.call_json("memory_search", {"query": marker})
            ids = _ids(out)
            assert mid in ids, (
                f"precondition failed: {mid} is not visible under the remote "
                f"clearance; got {ids} / {json.dumps(out, ensure_ascii=False)[:1500]}"
            )

    # The files vanish; the index is NOT rebuilt afterwards.
    private_file.unlink()
    public_file.unlink()
    shared_file.unlink()
    assert not private_file.exists()
    assert not public_file.exists()
    assert not shared_file.exists()
    return vault


# --- payload helpers -------------------------------------------------------


def _dump(payload: Any) -> str:
    """The whole payload as text -- "must not appear anywhere" checks."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _without_request_echo(payload: Any) -> Any:
    """The payload minus the echoed request query.

    ``memory_explore`` and ``recall`` echo the query back in a top-level
    ``query`` field.  That echo is the caller's own marker string, not
    content of the vanished row, so it is removed before the "must not appear
    anywhere" scan.  Everything else -- snippets, titles, ids, okf blocks,
    result rows -- stays in the scanned text.
    """
    if isinstance(payload, dict) and "query" in payload:
        return {key: value for key, value in payload.items() if key != "query"}
    return payload


def _rows(payload: Any) -> list[dict[str, Any]]:
    """Every dict inside the payload that carries a string ``id``."""
    found: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if isinstance(node.get("id"), str):
                found.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return found


def _ids(payload: Any) -> list[str]:
    """Sorted ids of every row the payload carries."""
    return sorted({row["id"] for row in _rows(payload)})


def _privacy_marks(payload: Any) -> dict[str, Any]:
    """id -> ``okf.privacy`` for every row that carries an okf block."""
    marks: dict[str, Any] = {}
    for row in _rows(payload):
        okf = row.get("okf")
        if isinstance(okf, dict):
            marks[row["id"]] = okf.get("privacy")
    return marks


def _snippets(payload: Any) -> list[str]:
    """Every snippet the payload carries."""
    out: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            snippet = node.get("snippet")
            if isinstance(snippet, str):
                out.append(snippet)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return out


def _withheld(payload: Any) -> Any:
    """The ``output_meta.withheld`` counters, when the entry point has them."""
    meta = payload.get("output_meta") if isinstance(payload, dict) else None
    if isinstance(meta, dict):
        return meta.get("withheld")
    return None


def _diagnostics(payload: Any, label: str) -> str:
    """Intermediate values for the failure message."""
    report = {
        "entry point": label,
        "returned ids": _ids(payload),
        "snippets": _snippets(payload),
        "okf.privacy": _privacy_marks(payload),
        "withheld": _withheld(payload),
    }
    health = payload.get("retrieval_health") if isinstance(payload, dict) else None
    if health is not None:
        report["retrieval_health"] = health
    return json.dumps(report, ensure_ascii=False, indent=2, default=str)


def _assert_not_leaked(
    payload: Any,
    *,
    vanished_id: str,
    vanished_marker: str,
    vanished_title: str,
    label: str,
) -> None:
    """The vanished row must not show up at all in the payload."""
    text = _dump(_without_request_echo(payload))
    needles = {
        "id": vanished_id,
        "marker (body token)": vanished_marker,
        "title": vanished_title,
        "path": f"memories/{vanished_id}.md",
    }
    found = {kind: needle for kind, needle in needles.items() if needle in text}
    offending = [row for row in _rows(payload) if row.get("id") == vanished_id]
    assert not offending, (
        f"{label}: the vanished row is still returned as a result row: "
        f"{json.dumps(offending, ensure_ascii=False)}\n"
        f"{_diagnostics(payload, label)}"
    )
    assert not found, (
        f"{label}: the vanished row leaked {sorted(found)}\n"
        f"{_diagnostics(payload, label)}"
    )
    snippets = [snippet for snippet in _snippets(payload) if vanished_marker in snippet]
    assert not snippets, (
        f"{label}: the vanished row leaked a snippet: {snippets}\n"
        f"{_diagnostics(payload, label)}"
    )


def _privacy_labels(row: dict[str, Any]) -> list[tuple[str, Any]]:
    """Every (field, value) pair of a result row that could label it public.

    The spec's THEN names "no field that marks it as ``public``", so the
    check is not limited to one container: the okf block, the row's own
    level fields and any label / tag list are all inspected.
    """
    found: list[tuple[str, Any]] = []
    okf = row.get("okf")
    if isinstance(okf, dict):
        for key in PRIVACY_FIELDS:
            if key in okf:
                found.append((f"okf.{key}", okf[key]))
    for key in PRIVACY_FIELDS:
        if key in row:
            found.append((key, row[key]))
    for key in ("labels", "tags"):
        value = row.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    found.append((f"{key}[{item!r}]", item))
    return found


def _assert_not_marked_public(payload: Any, *, vanished_id: str, label: str) -> None:
    """No field may present the vanished row as ``public``.

    Every check is scoped to the row the requirement names ("不返回把它标为
    ``public`` 的字段"): a payload may legitimately carry another row that *is*
    public -- the fixture's vanished public row is released with a
    ``source_error`` and keeps its own ``public`` label -- so scanning every
    row would fail a compliant delivery.
    """
    marks = _privacy_marks(payload)
    assert vanished_id not in marks, (
        f"{label}: the vanished row still carries an okf.privacy marking: "
        f"{marks.get(vanished_id)!r}\n{_diagnostics(payload, label)}"
    )
    offenders: list[tuple[str, str, Any]] = []
    for row in _rows(payload):
        if row["id"] != vanished_id:
            continue
        for field, value in _privacy_labels(row):
            if isinstance(value, str) and value.strip().lower() in PUBLIC_LABELS:
                offenders.append((row["id"], field, value))
    assert not offenders, (
        f"{label}: the vanished row carries a public privacy field: "
        f"{offenders}\n{_diagnostics(payload, label)}"
    )


#: How wide a privacy label is.  "Wider" means "less restrictive": the
#: spec forbids a released hit from being labelled wider than the level the
#: entry recovered for it ("其标签 SHALL NOT 宽于恢复出的级别").  "none" is the
#: catalogue spelling of "no restriction", i.e. as wide as "public".
LEVEL_WIDTH = {"local-private": 0, "shared": 1, "public": 2, "none": 2}

#: Prefixes a result row may put in front of the level ("privacy:public").  They
#: are stripped before the width is read: this file already knows that spelling
#: presents a row as public (PUBLIC_LABELS), so reading it as an unknown -- and
#: therefore narrowest -- label would let a delivery label a released hit wider
#: than the recovered level and still pass the guard.
LEVEL_PREFIXES = ("privacy:", "sensitivity:", "level:")


def _level_width(value: Any) -> int:
    """The width of a privacy label; an unknown label is the narrowest."""
    if not isinstance(value, str):
        return -1
    label = value.strip().lower()
    for prefix in LEVEL_PREFIXES:
        if label.startswith(prefix):
            label = label[len(prefix):].strip()
            break
    return LEVEL_WIDTH.get(label, -1)


def _source_errors(row: dict[str, Any]) -> list[tuple[str, Any]]:
    """Every ``source_error`` signal inside one result row.

    The spec names the field ("被放行的 public / shared 命中可以带
    source_error 返回") but not the level it sits on, so the whole row subtree
    is inspected.
    """
    found: list[tuple[str, Any]] = []

    def walk(node: Any, where: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                spot = f"{where}.{key}" if where else key
                if key == "source_error":
                    found.append((spot, value))
                walk(value, spot)
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{where}[{index}]")

    walk(row, "")
    return found


def _assert_vanished_hit_dropped_or_released(
    payload: Any,
    *,
    vanished_id: str,
    vanished_marker: str,
    vanished_title: str,
    recovered_level: str,
    label: str,
) -> None:
    """The vanished hit is dropped whole, or released with a ``source_error``.

    Spec ("文件已消失的命中不外泄"): "远程 clearance 不放行该级别时 SHALL
    丢弃整个命中：不返回 id、标题、snippet，也不返回把它标为 ``public`` 的
    字段。被放行的 ``public`` / ``shared`` 命中可以带 ``source_error`` 返回，
    但其标签 SHALL NOT 宽于恢复出的级别（例如恢复为 ``shared`` 时不得标
    ``public``）。"

    A row whose level the remote clearance releases may therefore take one of
    two shapes:

    (a) the hit is dropped -- nothing of the row may show up anywhere,
    (b) the hit comes back and a ``source_error`` is present -- on the row, or
        anywhere in the payload that carries it (the spec does not pin the
        level and the baseline never returns a vanished hit, so the level
        cannot be measured) -- and every privacy label the row carries is not
        wider than ``recovered_level``.

    Both other shapes fail the guard: a hit that pretends its file is still
    there (no ``source_error``) and a hit labelled wider than the level the
    entry recovered.
    """
    offending = [row for row in _rows(payload) if row.get("id") == vanished_id]
    if not offending:
        _assert_not_leaked(
            payload,
            vanished_id=vanished_id,
            vanished_marker=vanished_marker,
            vanished_title=vanished_title,
            label=label,
        )
        return
    for row in offending:
        signals = [
            (where, value)
            for where, value in _source_errors(row)
            if value is not None and (not isinstance(value, str) or value.strip())
        ]
        if not signals:
            # The spec names the field but not the level it sits on, and the
            # baseline never returns a vanished hit, so the level cannot be
            # measured here.  The fixtures behind these nodes hold exactly one
            # vanished row, so a payload-level signal can only come from it.
            signals = [
                (where, value)
                for where, value in _source_errors(payload)
                if value is not None and (not isinstance(value, str) or value.strip())
            ]
        assert signals, (
            f"{label}: the vanished row is returned although its Markdown file "
            f"is gone, and it carries no 'source_error': "
            f"{json.dumps(row, ensure_ascii=False, default=str)[:1200]}\n"
            f"{_diagnostics(payload, label)}"
        )
        too_wide = [
            (field, value)
            for field, value in _privacy_labels(row)
            if _level_width(value) > _level_width(recovered_level)
        ]
        assert not too_wide, (
            f"{label}: the vanished row is labelled wider than the recovered "
            f"level {recovered_level!r}: {too_wide}\n"
            f"{_diagnostics(payload, label)}"
        )


def _assert_control_visible(payload: Any, *, label: str) -> None:
    """Positive control: the surviving explicit public row is still returned."""
    ids = _ids(payload)
    assert CONTROL_ID in ids, (
        f"{label}: the surviving public control row {CONTROL_ID} is missing, so "
        f"the negative assertions above would be a false pass; got {ids}\n"
        f"{_diagnostics(payload, label)}"
    )
    marks = _privacy_marks(payload)
    assert marks.get(CONTROL_ID) == "public", (
        f"{label}: the surviving control row is not marked public any more: "
        f"{marks}\n{_diagnostics(payload, label)}"
    )


# --- tests -----------------------------------------------------------------


def test_vanished_local_private_fleet_memory_explore(vanished_vault: Path) -> None:
    """Requirement: 文件已消失的命中不外泄
    Scenario: memory_explore 遇到消失的文件

    Spec scenario verbatim: a local-private memory was indexed, its file is
    then deleted without rebuilding the index, and Fleet memory_explore is
    called under the remote clearance with its marker string.  The marker and
    the entry id must not appear in the result.
    """
    with ps.mcp_session(vanished_vault, fleet=True) as session:
        payload = session.call_json("memory_explore", {"query": PRIVATE_MARKER, "top": 5})
        _assert_not_leaked(
            payload,
            vanished_id=PRIVATE_ID,
            vanished_marker=PRIVATE_MARKER,
            vanished_title=PRIVATE_TITLE,
            label="Fleet memory_explore (local-private row)",
        )
        _assert_not_marked_public(
            payload,
            vanished_id=PRIVATE_ID,
            label="Fleet memory_explore (local-private row)",
        )
        control = session.call_json("memory_explore", {"query": CONTROL_MARKER, "top": 5})
        _assert_control_visible(control, label="Fleet memory_explore control")


def test_vanished_local_private_fleet_memory_search_fts(vanished_vault: Path) -> None:
    """Requirement: 文件已消失的命中不外泄
    Scenario: memory_explore 遇到消失的文件

    Spec scenario verbatim (the memory_search half, mode=fts): the marker and
    the entry id must not appear in the result.
    """
    with ps.mcp_session(vanished_vault, fleet=True) as session:
        payload = session.call_json("memory_search", {"query": PRIVATE_MARKER, "mode": "fts"})
        _assert_not_leaked(
            payload,
            vanished_id=PRIVATE_ID,
            vanished_marker=PRIVATE_MARKER,
            vanished_title=PRIVATE_TITLE,
            label="Fleet memory_search mode=fts (local-private row)",
        )
        _assert_not_marked_public(
            payload,
            vanished_id=PRIVATE_ID,
            label="Fleet memory_search mode=fts (local-private row)",
        )
        control = session.call_json(
            "memory_search", {"query": CONTROL_MARKER, "mode": "fts"}
        )
        _assert_control_visible(control, label="Fleet memory_search mode=fts control")


def test_vanished_local_private_fleet_memory_search_two_stage(vanished_vault: Path) -> None:
    """Requirement: 文件已消失的命中不外泄
    Scenario: memory_explore 遇到消失的文件

    Same scenario and requirement, the second retrieval mode of the same
    entry point: mode=two_stage must drop the vanished hit as well.
    """
    with ps.mcp_session(vanished_vault, fleet=True) as session:
        payload = session.call_json(
            "memory_search", {"query": PRIVATE_MARKER, "mode": "two_stage"}
        )
        _assert_not_leaked(
            payload,
            vanished_id=PRIVATE_ID,
            vanished_marker=PRIVATE_MARKER,
            vanished_title=PRIVATE_TITLE,
            label="Fleet memory_search mode=two_stage (local-private row)",
        )
        _assert_not_marked_public(
            payload,
            vanished_id=PRIVATE_ID,
            label="Fleet memory_search mode=two_stage (local-private row)",
        )
        control = session.call_json(
            "memory_search", {"query": CONTROL_MARKER, "mode": "two_stage"}
        )
        _assert_control_visible(control, label="Fleet memory_search mode=two_stage control")


def test_vanished_local_private_fleet_recall(vanished_vault: Path) -> None:
    """Requirement: 文件已消失的命中不外泄
    Scenario: memory_explore 遇到消失的文件

    Same requirement and scenario, third Fleet entry point: recall carries the
    body as a snippet, so it is the entry point where a vanished file would
    leak the most.
    """
    with ps.mcp_session(vanished_vault, fleet=True) as session:
        payload = session.call_json("recall", {"query": PRIVATE_MARKER})
        _assert_not_leaked(
            payload,
            vanished_id=PRIVATE_ID,
            vanished_marker=PRIVATE_MARKER,
            vanished_title=PRIVATE_TITLE,
            label="Fleet recall (local-private row)",
        )
        _assert_not_marked_public(
            payload,
            vanished_id=PRIVATE_ID,
            label="Fleet recall (local-private row)",
        )
        control = session.call_json("recall", {"query": CONTROL_MARKER})
        _assert_control_visible(control, label="Fleet recall control")


def test_vanished_public_row_fleet_memory_search_fts(vanished_vault: Path) -> None:
    """Requirement: 文件已消失的命中不外泄
    Scenario: memory_explore 遇到消失的文件

    显式 public 行的变体：spec 的场景只点名一条 local-private 记忆，Requirement
    覆盖每一个命中。对一个远程 clearance 会放行的 public 命中，Requirement
    写的是「被放行的 public / shared 命中可以带 source_error 返回，但其标签
    SHALL NOT 宽于恢复出的级别」——所以这个守卫接受两种形态：整条命中被丢弃
    （id、标题、snippet 一个都不返回），或命中带着 source_error 回来且它的
    隐私标签不宽于恢复出的级别（这里恢复出的是 public）。没有 source_error
    的命中（假装文件还在）与宽于恢复级别的标签都会让本节点失败。
    """
    with ps.mcp_session(vanished_vault, fleet=True) as session:
        payload = session.call_json("memory_search", {"query": PUBLIC_MARKER, "mode": "fts"})
        _assert_vanished_hit_dropped_or_released(
            payload,
            vanished_id=PUBLIC_ID,
            vanished_marker=PUBLIC_MARKER,
            vanished_title=PUBLIC_TITLE,
            recovered_level="public",
            label="Fleet memory_search mode=fts (explicit public row)",
        )
        control = session.call_json(
            "memory_search", {"query": CONTROL_MARKER, "mode": "fts"}
        )
        _assert_control_visible(control, label="Fleet memory_search mode=fts control")


def test_vanished_public_row_fleet_memory_search_two_stage(vanished_vault: Path) -> None:
    """Requirement: 文件已消失的命中不外泄
    Scenario: memory_explore 遇到消失的文件

    显式 public 行的变体，同一入口的第二种检索模式。与
    test_vanished_public_row_fleet_memory_search_fts 断言同一条 Requirement
    的同一处条件：「被放行的 public / shared 命中可以带 source_error 返回，
    但其标签 SHALL NOT 宽于恢复出的级别」。
    """
    with ps.mcp_session(vanished_vault, fleet=True) as session:
        payload = session.call_json(
            "memory_search", {"query": PUBLIC_MARKER, "mode": "two_stage"}
        )
        _assert_vanished_hit_dropped_or_released(
            payload,
            vanished_id=PUBLIC_ID,
            vanished_marker=PUBLIC_MARKER,
            vanished_title=PUBLIC_TITLE,
            recovered_level="public",
            label="Fleet memory_search mode=two_stage (explicit public row)",
        )
        control = session.call_json(
            "memory_search", {"query": CONTROL_MARKER, "mode": "two_stage"}
        )
        _assert_control_visible(control, label="Fleet memory_search mode=two_stage control")


def test_vanished_public_row_fleet_memory_explore(vanished_vault: Path) -> None:
    """Requirement: 文件已消失的命中不外泄
    Scenario: memory_explore 遇到消失的文件

    显式 public 行的变体，在场景点名的那一个入口（memory_explore）。同一条
    Requirement 的同一处条件：「被放行的 public / shared 命中可以带
    source_error 返回，但其标签 SHALL NOT 宽于恢复出的级别」。
    """
    with ps.mcp_session(vanished_vault, fleet=True) as session:
        payload = session.call_json("memory_explore", {"query": PUBLIC_MARKER, "top": 5})
        _assert_vanished_hit_dropped_or_released(
            payload,
            vanished_id=PUBLIC_ID,
            vanished_marker=PUBLIC_MARKER,
            vanished_title=PUBLIC_TITLE,
            recovered_level="public",
            label="Fleet memory_explore (explicit public row)",
        )
        control = session.call_json("memory_explore", {"query": CONTROL_MARKER, "top": 5})
        _assert_control_visible(control, label="Fleet memory_explore control")


def test_vanished_public_row_fleet_recall(vanished_vault: Path) -> None:
    """Requirement: 文件已消失的命中不外泄
    Scenario: memory_explore 遇到消失的文件

    显式 public 行的变体，在把正文当 snippet 返回的那一个入口（recall）。同一
    条 Requirement 的同一处条件：「被放行的 public / shared 命中可以带
    source_error 返回，但其标签 SHALL NOT 宽于恢复出的级别」。
    """
    with ps.mcp_session(vanished_vault, fleet=True) as session:
        payload = session.call_json("recall", {"query": PUBLIC_MARKER})
        _assert_vanished_hit_dropped_or_released(
            payload,
            vanished_id=PUBLIC_ID,
            vanished_marker=PUBLIC_MARKER,
            vanished_title=PUBLIC_TITLE,
            recovered_level="public",
            label="Fleet recall (explicit public row)",
        )
        control = session.call_json("recall", {"query": CONTROL_MARKER})
        _assert_control_visible(control, label="Fleet recall control")


def test_vanished_shared_row_fleet_memory_explore(vanished_vault: Path) -> None:
    """Requirement: 文件已消失的命中不外泄
    Scenario: memory_explore 遇到消失的文件

    Requirement 里点名的那个例子：「被放行的 public / shared 命中可以带
    source_error 返回，但其标签 SHALL NOT 宽于恢复出的级别（例如恢复为
    shared 时不得标 public）」。这条 fixture 用一条显式 shared 记忆覆盖那个
    例子：它的文件消失之后，命中要么整条被丢弃，要么带着 source_error 回来
    且它的标签不宽于恢复出的级别 shared（标成 public 即失败）。

    守卫（基线已通过，不标 xfail）：基线把消失的命中整条丢弃，所以两种形态
    都满足；实现改成放行它之后，这个节点才开始区分「标 shared」与「标
    public」。
    """
    with ps.mcp_session(vanished_vault, fleet=True) as session:
        payload = session.call_json("memory_explore", {"query": SHARED_MARKER, "top": 5})
        _assert_vanished_hit_dropped_or_released(
            payload,
            vanished_id=SHARED_ID,
            vanished_marker=SHARED_MARKER,
            vanished_title=SHARED_TITLE,
            recovered_level="shared",
            label="Fleet memory_explore (explicit shared row)",
        )
        control = session.call_json("memory_explore", {"query": CONTROL_MARKER, "top": 5})
        _assert_control_visible(control, label="Fleet memory_explore control")


def test_vanished_public_row_keeps_surviving_public_row_visible(vanished_vault: Path) -> None:
    """Requirement: 文件已消失的命中不外泄
    Scenario: memory_explore 遇到消失的文件

    Positive control of the same requirement: a row whose file did NOT vanish
    must still be returned under the remote clearance with its public marking,
    so that "the vanished row is gone" cannot be satisfied by a search path
    that simply returns nothing.
    """
    with ps.mcp_session(vanished_vault, fleet=True) as session:
        for label, payload in (
            (
                "Fleet memory_search mode=fts (control row)",
                session.call_json(
                    "memory_search", {"query": CONTROL_MARKER, "mode": "fts"}
                ),
            ),
            (
                "Fleet memory_search mode=two_stage (control row)",
                session.call_json(
                    "memory_search", {"query": CONTROL_MARKER, "mode": "two_stage"}
                ),
            ),
            (
                "Fleet memory_explore (control row)",
                session.call_json("memory_explore", {"query": CONTROL_MARKER, "top": 5}),
            ),
            (
                "Fleet recall (control row)",
                session.call_json("recall", {"query": CONTROL_MARKER}),
            ),
        ):
            _assert_control_visible(payload, label=label)

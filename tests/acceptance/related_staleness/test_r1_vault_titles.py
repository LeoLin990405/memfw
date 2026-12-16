"""Requirement: 判定路径的标题与路径取自 vault (3 scenarios)."""

from __future__ import annotations

import pytest
from _support import (
    ENTRIES,
    TITLE_OTHER_PRIVATE,
    TITLE_SH,
    TITLE_SH_NEW,
    CliRun,
    Request,
    assert_unavailable,
    build_related_db,
    observe,
    parse_related,
    related_cli,
    related_rows_any,
    strip_ansi,
)


def _visible_text(outcome: object) -> str:
    """Everything an entry printed: stdout+stderr, or the reply line and its text."""

    if isinstance(outcome, CliRun):
        return strip_ansi(outcome.stdout + outcome.stderr)
    return outcome.raw + "\n" + outcome.text  # type: ignore[attr-defined]


@pytest.mark.parametrize("entry", ENTRIES)
def test_r1_s1_renamed_title_without_rebuild(scenes, entry: str) -> None:
    """Requirement: 判定路径的标题与路径取自 vault
    Scenario: 改标题未重建

    m-sh is renamed through ``memfw update --title`` after the build and the
    derived database is not rebuilt.  QUESTION 3 (ruled): the new title does
    not contain the old one, so the literal "输出中不出现「合成标题乙」" is
    asserted as written.
    """

    scene = scenes.stale()
    vault = scene.reset()
    # Positive control: the derived database really still stores the old title.
    control = related_cli("m-pub", vault=vault, clearance=None)
    stored = {row["id"]: row for row in parse_related(control)["related"]}
    assert stored["m-sh"]["title"] == TITLE_SH, f"FIXTURE: database not stale: {stored}"

    outcomes, _ = observe(scene, entry, [Request("m-pub")])
    rows = related_rows_any(outcomes[0])
    shared = [row for row in rows if row["id"] == "m-sh"]
    assert len(shared) == 1, f"[{entry}] m-sh must be listed once: {rows}"
    assert shared[0]["title"] == TITLE_SH_NEW, (
        f"[{entry}] the title must come from the vault: {shared[0]}"
    )
    assert TITLE_SH not in _visible_text(outcomes[0]), (
        f"[{entry}] the stale derived title leaked: {_visible_text(outcomes[0])!r}"
    )

    # The path is the one memory-related-build stores after a rebuild.
    rebuilt_vault = scene.reset()
    build_related_db(rebuilt_vault)
    rebuilt = related_cli("m-pub", vault=rebuilt_vault, clearance=None)
    rebuilt_rows = {row["id"]: row for row in parse_related(rebuilt)["related"]}
    assert rebuilt_rows["m-sh"]["title"] == TITLE_SH_NEW, f"FIXTURE: rebuild missed: {rebuilt_rows}"
    assert shared[0]["path"] == rebuilt_rows["m-sh"]["path"], (
        f"[{entry}] path {shared[0]['path']!r} differs from the rebuilt "
        f"{rebuilt_rows['m-sh']['path']!r}"
    )


def test_r1_s2_cross_vault_database_hides_other_title(scenes) -> None:
    """Requirement: 判定路径的标题与路径取自 vault
    Scenario: 跨 vault 派生库不带出对方标题
    """

    scene = scenes.cross_vault()
    vault = scene.reset()
    other_db = scene.live / "B.sqlite"
    # Positive control: B's database stores B's private title for m-sh.
    control = related_cli("m-pub", vault=vault, clearance=None, related_db=other_db)
    assert TITLE_OTHER_PRIVATE in control.stdout, f"FIXTURE: {control.describe()}"

    vault = scene.reset()
    run = related_cli("m-pub", vault=vault, related_db=other_db, root=vault)
    rows = {row["id"]: row for row in parse_related(run)["related"]}
    assert "m-sh" in rows, f"m-sh is shared in vault A and must be listed: {run.describe()}"
    assert rows["m-sh"]["title"] == TITLE_SH, f"title must be vault A's: {rows['m-sh']}"
    assert TITLE_OTHER_PRIVATE not in run.stdout, run.describe()
    assert TITLE_OTHER_PRIVATE not in run.stderr, run.describe()


@pytest.mark.parametrize("entry", ENTRIES)
def test_r1_s3_blob_title_still_fails_closed(scenes, entry: str) -> None:
    """Requirement: 判定路径的标题与路径取自 vault
    Scenario: 派生行 title 列为 BLOB 仍失败关闭（派生库例外）

    Column dependency: related_items.title of the m-sh row.
    """

    scene = scenes.blob_title()
    outcomes, _ = observe(scene, entry, [Request("m-pub")])
    assert_unavailable(outcomes[0], paths=[scene.vault, scene.db])

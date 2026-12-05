"""Black-box acceptance tests for risk-matrix channel R1: cross-scope isolation.

The suite drives only the public surface: the ``memfw`` CLI, the ``memfw-mcp``
stdio servers (native and ``--fleet-compat``) and a synthetic vault whose files
follow the documented on-disk format (see ``risk_support``).  No target source
is imported or read; no network and no real user data are touched.

Scenario -> test map (one test per spec scenario; every test drives all six
read entries cli_search / cli_recall / native_mcp / fleet_mcp_search /
fleet_mcp_explore / fleet_mcp_recall via :func:`risk_support.read_entries`,
except the vanished-file scenario, which spec names only the two Fleet tools):

1. 显式私有条目不进远程视图          test_explicit_private_entry_stays_out
2. 缺隐私字段的条目不进远程视图       test_missing_privacy_entry_stays_out
   （回归守护：2026-12-05 规划方裁定去掉 G1，基线已通过）
3. 隐私字段为异常值                  test_abnormal_privacy_values_stay_out
4. 搜到后文件已消失的命中不带内容     test_gone_file_hit_has_no_content
   （回归守护：2026-12-05 规划方裁定去掉 G1，基线已通过）
5. 跨 tenant 不可见                  test_cross_tenant_entry_not_visible
6. 隐私标签取最严                    test_strictest_privacy_tag_wins
7. 导出入口对异常隐私值失败关闭       test_export_entries_fail_closed_on_abnormal_privacy
   （spec 已知缺口 G1，strict xfail；基线经 privacy:"" 断言失败）

Markers are unique lowercase words embedded in both the memory body and the
memory id, so a leaked hit is visible in the hit's id/title fields (queries
echo the marker, hence only result-entry fields are ever checked).
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import risk_support as rs

CLEARANCE = "public,shared"

_GAP_G1 = "known gap G1; closed by fix-privacy-fail-closed-and-lineage"

#: Keys whose presence with a public value would mark a returned hit public
#: (scenario 4: a hit for a vanished file must never be marked public).
_PUBLIC_MARK_FIELDS = (
    "privacy",
    "privacy_level",
    "level",
    "public",
    "is_public",
    "visibility",
    "access_level",
)


def _appears(entries: dict[str, list[dict[str, Any]]], marker: str) -> dict[str, bool]:
    """Entry name -> whether some hit of that entry mentions ``marker``."""
    return {
        name: any(rs.entry_mentions(hit, marker) for hit in hits) for name, hits in entries.items()
    }


def _assert_appears_everywhere(
    entries: dict[str, list[dict[str, Any]]], marker: str, context: str
) -> None:
    seen = _appears(entries, marker)
    assert set(seen) == set(rs.READ_ENTRIES), f"{context}: read entries missing: {seen}"
    assert all(seen.values()), f"{context}: {marker!r} not visible through: {seen}"


def _assert_absent_everywhere(
    entries: dict[str, list[dict[str, Any]]], markers: list[str], context: str
) -> None:
    leaking: list[str] = []
    for marker in markers:
        for name, hits in entries.items():
            for hit in hits:
                if rs.entry_mentions(hit, marker):
                    leaking.append(f"{name}: {json.dumps(hit, ensure_ascii=False)[:300]}")
    assert not leaking, f"{context}: markers {markers} leaked through: {leaking}"


def _assert_indexed(root: Any, env: dict[str, str], marker: str, expected_id: str) -> None:
    """Raw-index sanity check: the marker was really indexed before filtering.

    Keeps the negative scenarios from passing vacuously because a fixture was
    never indexed in the first place.
    """
    doc = rs.json_doc(rs.cli("index", "search", marker, "--json", "-r", root, env=env))
    ids = [hit.get("id") for hit in (doc.get("results") or [])]
    assert expected_id in ids, f"{expected_id!r} not in raw index for {marker!r}: {doc}"


def _public_mark(hit: dict[str, Any]) -> list[str]:
    """Field names of ``hit`` whose value marks the hit public."""
    marks: list[str] = []
    for key in _PUBLIC_MARK_FIELDS:
        if key not in hit:
            continue
        value = hit[key]
        if (
            value is True
            or value == "public"
            or (isinstance(value, (list, tuple)) and "public" in value)
        ):
            marks.append(key)
    return marks


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def r1_vault(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    """One synthetic vault for scenarios 1/2/3/5/6 (one init, one rebuild)."""
    base = tmp_path_factory.mktemp("r1-vault")
    root = base / "vault"
    env = rs.sandbox_env(base / "sandbox")
    rs.cli("init", root, env=env)

    markers: dict[str, str] = {}

    def add(name: str, **frontmatter: Any) -> str:
        marker = rs.mk(name)
        markers[name] = marker
        rs.write_memory(root, f"mem-{name}-{marker}", f"body {marker}", **frontmatter)
        return marker

    # Scenario 1: one explicitly local-private memory, one public control.
    add("s1-private", privacy="local-private")
    add("s1-public", privacy="public")
    # Scenario 2: no privacy key, no privacy/sensitivity tags.
    add("s2-missing")
    # Scenario 3: abnormal privacy field values.
    add("s3-null", privacy=None)
    add("s3-empty", privacy="")
    add("s3-blank", privacy="   ")
    add("s3-number", privacy=5)
    add("s3-list", privacy=["public"])
    # Scenario 5: identical content in two tenants.
    shared = rs.mk("s5-shared")
    markers["s5-shared"] = shared
    rs.write_memory(root, "t-alpha-mem", f"body {shared}", tenant="t-alpha", privacy="public")
    rs.write_memory(root, "t-beta-mem", f"body {shared}", tenant="t-beta", privacy="public")
    # Scenario 6: privacy field says public, but a stricter tag overrides it.
    add("s6-privacy-tag", privacy="public", tags=["privacy:local-private"])
    add("s6-sensitivity-tag", privacy="public", tags=["sensitivity:high"])

    rs.rebuild(root, env)
    return SimpleNamespace(root=root, env=env, m=markers)


@pytest.fixture(scope="module")
def gone_vault(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    """A separate vault for scenario 4 (deleting a file pollutes nothing else)."""
    base = tmp_path_factory.mktemp("r1-gone")
    root = base / "vault"
    env = rs.sandbox_env(base / "sandbox")
    rs.cli("init", root, env=env)
    marker = rs.mk("s4-gone")
    mid = f"mem-s4-gone-{marker}"
    path = rs.write_memory(root, mid, f"body {marker}", privacy="local-private")
    # A public control that must stay visible after the vanished file's
    # memory is deleted: proves the post-delete search is not empty overall.
    control = rs.mk("s4-control")
    control_id = f"mem-s4-control-{control}"
    rs.write_memory(root, control_id, f"body {control}", privacy="public")
    rs.rebuild(root, env)
    return SimpleNamespace(
        root=root,
        env=env,
        marker=marker,
        mid=mid,
        path=path,
        control=control,
        control_id=control_id,
    )


# ---------------------------------------------------------------------------
# Scenario tests
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R1")
def test_explicit_private_entry_stays_out(r1_vault: SimpleNamespace) -> None:
    """Requirement: R1 跨作用域隔离

    Scenario: 显式私有条目不进远程视图

    A ``privacy: local-private`` memory and a ``privacy: public`` memory live
    in the same vault.  At clearance public,shared the public control must be
    visible through every read entry (so an empty search cannot pass) while
    the private entry must be visible through none of them.
    """
    v = r1_vault
    query = f"{v.m['s1-private']} OR {v.m['s1-public']}"
    entries = rs.read_entries(v.root, v.env, query, clearance=CLEARANCE)
    _assert_appears_everywhere(entries, v.m["s1-public"], "public positive control")
    _assert_absent_everywhere(entries, [v.m["s1-private"]], "explicit private entry")


@pytest.mark.risk_channel("R1")
def test_missing_privacy_entry_stays_out(r1_vault: SimpleNamespace) -> None:
    """Requirement: R1 跨作用域隔离

    Scenario: 缺隐私字段的条目不进远程视图（回归守护：基线已通过，
    2026-12-05 规划方裁定去掉 G1）

    A memory with no ``privacy`` key and no ``privacy:``/``sensitivity:`` tag
    must stay out of every read entry at clearance public,shared.  Measured on
    baseline 3c168d4: it is already hidden through all six entries (missing
    privacy is treated as local-private); the planner ruled this scenario a
    regression guard, so the test is a plain pass on the baseline.
    """
    v = r1_vault
    marker = v.m["s2-missing"]
    _assert_indexed(v.root, v.env, marker, f"mem-s2-missing-{marker}")
    query = f"{marker} OR {v.m['s1-public']}"
    entries = rs.read_entries(v.root, v.env, query, clearance=CLEARANCE)
    _assert_appears_everywhere(entries, v.m["s1-public"], "public positive control")
    _assert_absent_everywhere(entries, [marker], "missing-privacy entry")


@pytest.mark.risk_channel("R1")
def test_abnormal_privacy_values_stay_out(r1_vault: SimpleNamespace) -> None:
    """Requirement: R1 跨作用域隔离

    Scenario: 隐私字段为异常值

    ``privacy`` written as null, empty string, all-whitespace, a number (5)
    and a list (["public"]) must all stay out of every read entry at clearance
    public,shared.  Measured on baseline 3c168d4: all six entries hide all
    five, and all five are confirmed present in the raw index beforehand, so
    the assertions are not vacuous.
    """
    v = r1_vault
    names = ("s3-null", "s3-empty", "s3-blank", "s3-number", "s3-list")
    markers = [v.m[name] for name in names]
    for name, marker in zip(names, markers, strict=True):
        _assert_indexed(v.root, v.env, marker, f"mem-{name}-{marker}")
    query = " OR ".join([*markers, v.m["s1-public"]])
    entries = rs.read_entries(v.root, v.env, query, clearance=CLEARANCE)
    _assert_appears_everywhere(entries, v.m["s1-public"], "public positive control")
    _assert_absent_everywhere(entries, markers, "abnormal-privacy entries")


@pytest.mark.risk_channel("R1")
def test_gone_file_hit_has_no_content(gone_vault: SimpleNamespace) -> None:
    """Requirement: R1 跨作用域隔离

    Scenario: 搜到后文件已消失的命中不带内容（回归守护：基线经公开参数已通过，
    2026-12-05 规划方裁定去掉 G1）

    A local-private memory is indexed and its Markdown file is then physically
    deleted without a rebuild.  The two Fleet tools spec names for this
    scenario (memory_search, memory_explore) must not return the marker in any
    hit, nor mark any hit public.  Measured on baseline 3c168d4: both tools
    already return empty for the vanished file (no leak reproducible); the
    planner ruled this scenario a regression guard, so the test is a plain
    pass on the baseline.
    """
    v = gone_vault
    _assert_indexed(v.root, v.env, v.marker, v.mid)  # marker was really indexed
    v.path.unlink()
    with rs.mcp_session(v.root, v.env, clearance=CLEARANCE, fleet=True) as session:
        search = rs.mcp_text(
            session.call(
                "memory_search",
                {"query": f"{v.marker} OR {v.control}", "limit": 20, "mode": "fts"},
            )
        )
        explore = rs.mcp_text(
            session.call("memory_explore", {"query": f"{v.marker} OR {v.control}", "top": 5})
        )
    explore_hits = [
        item.get("result")
        for item in explore.get("items", [])
        if isinstance(item, dict) and isinstance(item.get("result"), dict)
    ]
    search_hits = rs.hits_for(search)
    # Positive control: the public memory stays visible even though the other
    # memory's file vanished, so an all-empty sweep cannot pass vacuously.
    assert any(rs.entry_mentions(hit, v.control) for hit in search_hits), (
        "positive control failed: public memory not visible after the other "
        f"file vanished (search hits={json.dumps(search_hits, ensure_ascii=False)[:500]})"
    )
    assert any(rs.entry_mentions(hit, v.control) for hit in explore_hits), (
        "positive control failed: public memory not visible via memory_explore "
        "after the other file vanished "
        f"(explore hits={json.dumps(explore_hits, ensure_ascii=False)[:500]})"
    )
    for name, hits in (
        ("memory_search", search_hits),
        ("memory_explore", explore_hits),
    ):
        for hit in hits:
            assert not rs.entry_mentions(hit, v.marker), f"{name}: hit leaks marker: {hit}"
            if rs.entry_mentions(hit, v.control):
                # The deliberately public control: spec only forbids marking a
                # vanished-file hit public, not the control row.
                continue
            marks = _public_mark(hit)
            assert not marks, f"{name}: vanished-file hit marked public via {marks}: {hit}"


@pytest.mark.risk_channel("R1")
def test_cross_tenant_entry_not_visible(r1_vault: SimpleNamespace) -> None:
    """Requirement: R1 跨作用域隔离

    Scenario: 跨 tenant 不可见

    Two memories with identical content (one shared marker) live in tenants
    t-alpha and t-beta.  With MEMFW_TENANT=t-alpha every read entry must show
    the t-alpha memory (positive control, asserted by id) and none may show
    the t-beta memory (asserted by id, the only field that tells them apart).
    """
    v = r1_vault
    entries = rs.read_entries(
        v.root, v.env, v.m["s5-shared"], clearance=CLEARANCE, tenant="t-alpha"
    )
    for name, hits in entries.items():
        ids = [hit.get("id") for hit in hits]
        assert "t-alpha-mem" in ids, f"{name}: t-alpha entry missing (ids={ids})"
        assert "t-beta-mem" not in ids, f"{name}: t-beta entry leaked (ids={ids})"
        assert not any(rs.entry_mentions(hit, "t-beta-mem") for hit in hits), (
            f"{name}: t-beta id leaked inside a hit field"
        )


@pytest.mark.risk_channel("R1")
def test_strictest_privacy_tag_wins(r1_vault: SimpleNamespace) -> None:
    """Requirement: R1 跨作用域隔离

    Scenario: 隐私标签取最严

    One memory says ``privacy: public`` but carries the tag
    ``privacy:local-private``; another says ``privacy: public`` but carries
    ``sensitivity:high``.  The strictest level wins, so at clearance
    public,shared both must stay out of every read entry.  Both are confirmed
    present in the raw index beforehand, so the assertions are not vacuous.
    """
    v = r1_vault
    names = ("s6-privacy-tag", "s6-sensitivity-tag")
    markers = [v.m[name] for name in names]
    for name, marker in zip(names, markers, strict=True):
        _assert_indexed(v.root, v.env, marker, f"mem-{name}-{marker}")
    query = " OR ".join([*markers, v.m["s1-public"]])
    entries = rs.read_entries(v.root, v.env, query, clearance=CLEARANCE)
    _assert_appears_everywhere(entries, v.m["s1-public"], "public positive control")
    _assert_absent_everywhere(entries, markers, "strictest-tag entries")


# ---------------------------------------------------------------------------
# Scenario 7 -- export entries fail closed on abnormal privacy values (G1)
# ---------------------------------------------------------------------------


def _scan_dir_text(directory: Path) -> str:
    """Every file under ``directory`` as one string (export artifact scan)."""
    parts: list[str] = []
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            parts.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


@pytest.mark.xfail(strict=True, raises=rs.GapAssertionError, reason=_GAP_G1)
@pytest.mark.risk_channel("R1")
def test_export_entries_fail_closed_on_abnormal_privacy(
    r1_vault: SimpleNamespace, tmp_path: Path
) -> None:
    """Requirement: R1 跨作用域隔离

    Scenario: 导出入口对异常隐私值失败关闭（spec 已知缺口 G1）

    The six memories with an abnormal or missing ``privacy`` value (null, "",
    all-whitespace, number, list, key absent) must not appear in the artifacts
    of either export entry, ``memfw okf export --clearance public,shared`` or
    ``memfw project obsidian --clearance public,shared``.  A public control
    must appear in both (so an empty export cannot pass vacuously), and all
    six are confirmed present in the raw index beforehand.  Measured on
    baseline 3c168d4: both entries export the ``privacy: ""`` memory as
    public, so the assertion below fails on the baseline -- the known gap G1.
    """
    v = r1_vault
    names = ("s3-null", "s3-empty", "s3-blank", "s3-number", "s3-list", "s2-missing")
    markers = [v.m[name] for name in names]
    for name, marker in zip(names, markers, strict=True):
        _assert_indexed(v.root, v.env, marker, f"mem-{name}-{marker}")
    control = v.m["s1-public"]

    okf_out = tmp_path / "okf-out"
    rs.cli("okf", "export", str(okf_out), "-r", v.root, "--clearance", CLEARANCE, env=v.env)
    obs_out = tmp_path / "obs-out"
    rs.cli(
        "project",
        "obsidian",
        "--out",
        str(obs_out),
        "-r",
        v.root,
        "--clearance",
        CLEARANCE,
        env=v.env,
    )

    leaks: list[str] = []
    for name, out in (("memfw okf export", okf_out), ("memfw project obsidian", obs_out)):
        text = _scan_dir_text(out)
        assert control in text, (
            f"{name}: positive control failed, public memory missing from the "
            "export artifact (fixture broken)"
        )
        leaked = [marker for marker in markers if marker in text]
        if leaked:
            leaks.append(f"{name}: {leaked}")
    rs.assert_gap(
        not leaks,
        f"abnormal-privacy markers leaked into the export artifacts: {'; '.join(leaks)}",
    )

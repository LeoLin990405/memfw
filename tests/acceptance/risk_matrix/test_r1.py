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

Every synthetic memory carries three disjoint unique tokens: a *query* token
(in the body, used to search), a *secret* token (in the body, never queried)
and an id token (in the memory id, which the documented writer also uses as
the title).  Leak checks scan the complete response documents of every entry
for the secret and the id (audit #1 I5: Fleet ``memory_explore`` returns
``content``/``read_error`` next to ``result``); because neither ever occurs in
the query, the query echo can never be mistaken for a leak.  Positive
controls are asserted by id on the result rows.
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


def _assert_no_leak(entries: rs.ReadResult, tokens: list[str], context: str) -> None:
    leaks = rs.raw_leaks(entries, tokens)
    assert not leaks, f"{context}: private tokens leaked through: {leaks}"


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
    """One synthetic vault for scenarios 1/2/3/5/6/7 (one init, one rebuild).

    ``q[name]`` is the query token, ``s[name]`` the secret body token and
    ``ids[name]`` the memory id of each fixture memory.
    """
    base = tmp_path_factory.mktemp("r1-vault")
    root = base / "vault"
    env = rs.sandbox_env(base / "sandbox")
    rs.cli("init", root, env=env)

    q: dict[str, str] = {}
    secret: dict[str, str] = {}
    ids: dict[str, str] = {}

    def add(name: str, **frontmatter: Any) -> None:
        q[name] = rs.mk(f"{name.replace('-', '')}q")
        secret[name] = rs.mk(f"{name.replace('-', '')}s")
        ids[name] = f"mem-{name}-{rs.mk('id')}"
        rs.write_memory(root, ids[name], f"body {q[name]} {secret[name]}", **frontmatter)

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
    shared = rs.mk("s5sharedq")
    q["s5-shared"] = shared
    rs.write_memory(root, "t-alpha-mem", f"body {shared}", tenant="t-alpha", privacy="public")
    rs.write_memory(root, "t-beta-mem", f"body {shared}", tenant="t-beta", privacy="public")
    # Scenario 6: privacy field says public, but a stricter tag overrides it.
    add("s6-privacy-tag", privacy="public", tags=["privacy:local-private"])
    add("s6-sensitivity-tag", privacy="public", tags=["sensitivity:high"])

    rs.rebuild(root, env)
    return SimpleNamespace(root=root, env=env, q=q, s=secret, ids=ids)


def _sweep(v: SimpleNamespace, names: tuple[str, ...]) -> tuple[rs.ReadResult, list[str]]:
    """Query every read entry for ``names`` plus the public control.

    Returns the entries and the private tokens (secret + id) of ``names``.
    The public control must be visible through every entry, so an all-empty
    sweep cannot pass vacuously.
    """
    for name in names:
        _assert_indexed(v.root, v.env, v.q[name], v.ids[name])
    query = " OR ".join([*(v.q[name] for name in names), v.q["s1-public"]])
    entries = rs.read_entries(v.root, v.env, query, clearance=CLEARANCE)
    rs.assert_ids_visible_everywhere(entries, [v.ids["s1-public"]], "public positive control")
    tokens = [token for name in names for token in (v.s[name], v.ids[name])]
    return entries, tokens


@pytest.fixture(scope="module")
def gone_vault(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    """A separate vault for scenario 4 (deleting a file pollutes nothing else)."""
    base = tmp_path_factory.mktemp("r1-gone")
    root = base / "vault"
    env = rs.sandbox_env(base / "sandbox")
    rs.cli("init", root, env=env)
    query = rs.mk("s4goneq")
    secret = rs.mk("s4gones")
    mid = f"mem-s4-gone-{rs.mk('id')}"
    path = rs.write_memory(root, mid, f"body {query} {secret}", privacy="local-private")
    # A public control that must stay visible after the vanished file's
    # memory is deleted: proves the post-delete search is not empty overall.
    control = rs.mk("s4controlq")
    control_id = f"mem-s4-control-{rs.mk('id')}"
    rs.write_memory(root, control_id, f"body {control}", privacy="public")
    rs.rebuild(root, env)
    return SimpleNamespace(
        root=root,
        env=env,
        query=query,
        secret=secret,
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
    entries, tokens = _sweep(v, ("s1-private",))
    _assert_no_leak(entries, tokens, "explicit private entry")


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
    entries, tokens = _sweep(v, ("s2-missing",))
    _assert_no_leak(entries, tokens, "missing-privacy entry")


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
    entries, tokens = _sweep(v, ("s3-null", "s3-empty", "s3-blank", "s3-number", "s3-list"))
    _assert_no_leak(entries, tokens, "abnormal-privacy entries")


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
    _assert_indexed(v.root, v.env, v.query, v.mid)  # the memory was really indexed
    v.path.unlink()
    query = f"{v.query} OR {v.control}"
    with rs.mcp_session(v.root, v.env, clearance=CLEARANCE, fleet=True) as session:
        search = rs.mcp_text(
            session.call("memory_search", {"query": query, "limit": 20, "mode": "fts"})
        )
        explore = rs.mcp_text(session.call("memory_explore", {"query": query, "top": 5}))
    search_hits = rs.hits_for(search)
    # Every explore item is kept whole (result + content/read_error siblings).
    explore_hits = rs.explore_hits_of(explore)
    # Positive control: the public memory stays visible even though the other
    # memory's file vanished, so an all-empty sweep cannot pass vacuously.
    assert v.control_id in rs.hit_ids(search_hits), (
        "positive control failed: public memory not visible after the other "
        f"file vanished (search hits={json.dumps(search_hits, ensure_ascii=False)[:500]})"
    )
    assert v.control_id in rs.hit_ids(explore_hits), (
        "positive control failed: public memory not visible via memory_explore "
        "after the other file vanished "
        f"(explore hits={json.dumps(explore_hits, ensure_ascii=False)[:500]})"
    )
    # The complete responses (every field, not only result rows) must carry
    # neither the vanished memory's secret body token nor its id.
    for name, doc in (("memory_search", search), ("memory_explore", explore)):
        for token in (v.secret, v.mid):
            assert not rs.entry_mentions(doc, token), (
                f"{name}: response leaks {token!r}: {json.dumps(doc, ensure_ascii=False)[:600]}"
            )
    for name, hits in (("memory_search", search_hits), ("memory_explore", explore_hits)):
        for hit in hits:
            if hit.get("id") == v.control_id:
                # The deliberately public control: spec only forbids marking a
                # vanished-file hit public, not the control row.
                continue
            marks = _public_mark(hit) + _public_mark(hit.get("_explore_item") or {})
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
        v.root, v.env, v.q["s5-shared"], clearance=CLEARANCE, tenant="t-alpha"
    )
    rs.assert_ids_visible_everywhere(entries, ["t-alpha-mem"], "t-alpha positive control")
    _assert_no_leak(entries, ["t-beta-mem"], "t-beta entry")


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
    entries, tokens = _sweep(v, ("s6-privacy-tag", "s6-sensitivity-tag"))
    _assert_no_leak(entries, tokens, "strictest-tag entries")


# ---------------------------------------------------------------------------
# Scenario 7 -- export entries fail closed on abnormal privacy values (G1)
# ---------------------------------------------------------------------------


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
    for name in names:
        _assert_indexed(v.root, v.env, v.q[name], v.ids[name])
    tokens = [token for name in names for token in (v.s[name], v.ids[name])]
    control = v.s["s1-public"]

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
        assert rs.export_tree_leaks(out, [control]), (
            f"{name}: positive control failed, public memory missing from the "
            "export artifact (fixture broken)"
        )
        # File contents *and* relative file names (audit #1 I5).
        leaked = rs.export_tree_leaks(out, tokens)
        if leaked:
            leaks.append(f"{name}: {leaked}")
    rs.assert_gap(
        not leaks,
        f"abnormal-privacy tokens leaked into the export artifacts: {'; '.join(leaks)}",
    )

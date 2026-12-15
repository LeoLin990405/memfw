"""Dream lesson privacy inheritance (slice A acceptance).

Requirement: 派生物继承来源中最严的隐私
Scenario: 私有事件提炼出的 lesson
Scenario: 混合来源取最严
Scenario: 全部公开来源
Scenario: 来源缺隐私字段

Spec text covered here (openspec change 'fix-privacy-fail-closed-and-lineage',
'specs/dream/spec.md'):

    ### Requirement: 派生物继承来源中最严的隐私
    dream lesson、skill 草稿、experience 草稿在生成时 SHALL 带 'privacy' 字段，
    取值为其全部来源中最严的一个（来源隐私按统一规则判定）；没有可追溯来源时
    SHALL 为 'local-private'。

    #### Scenario: 私有事件提炼出的 lesson
    - GIVEN 两条满足构造的合成事件记忆，全部 'local-private'
    - WHEN 'memfw dream run --now <固定时间> --min-events 2'
    - THEN lesson 候选的 'changes.new_memory.privacy' 为 'local-private'
    - AND 以远程 clearance 'public,shared' 检索其标记串，不出现该条目
      （dream 候选在公开入口上不能直接 apply——'candidate-apply' 报
      'missing_content_hash'；入库后的隐私继承由批准入口保证，不在本场景，
      规划方 2026-12-06 裁定 Q19）

    #### Scenario: 混合来源取最严
    - THEN 'changes.new_memory.privacy' 为 'local-private'

    #### Scenario: 全部公开来源
    - THEN 'changes.new_memory.privacy' 为 'public'

    #### Scenario: 来源缺隐私字段
    - THEN 'changes.new_memory.privacy' 为 'local-private'

Everything here is black box: only the public 'memfw' CLI, the public stdio
MCP server ('memfw-mcp') and the files those commands write are touched.  No
implementation file under 'src/' or 'packages/' is read.  All data is
synthetic and every process runs isolated through 'pl_support'.

Measured baseline facts this suite is built on (memfw at afb90a55):

* 'memfw dream run' has NO '--apply' option (exit code 2, 'No such option:
  --apply').  The staging behaviour the spec's '--apply' names is the
  default: without '--dry-run' the dream stages its candidates under
  '_candidates/dream/<dream_id>/'.  This suite therefore runs the dream
  without '--dry-run'.
* A lesson ('distill') candidate needs event memories ('type: event') that
  share content words and cite *distinct* transcript sessions; the candidate
  lands in 'changes.new_memory' with 'type: lesson'.
* The staged candidate carries no 'privacy' field at all, so every
  node in this file (the four spec scenarios plus one supplementary variant)
  fails on the baseline at its privacy observation point -- that is what the
  strict xfail said.  r6 T6 (2026-12-07): every such node XPASSed(strict) on
  the development tip cd1839e2, so the marks are gone (已交付，去标) and the
  assertions are unchanged hard assertions.
* The dream stages a *multi-candidate* artefact
  ('_candidates/dream/<dream_id>/<oid>.md'): 'memfw candidates' does not list
  it and 'memfw candidate-apply' refuses it with 'missing_content_hash', so a
  staged lesson has no public apply path at all (docs/dream.md: "v1 only
  stages").  Ruling Q19 (2026-12-06) therefore dropped the apply step from the
  scenario's AND clause: it is now the remote retrieval of the lesson's marker
  string, and the privacy an approved memory inherits is guaranteed by the
  approval entry, not by this scenario.
* The AND clause of the private-lesson scenario is a *read-path guard*: the
  baseline already keeps a 'local-private' entry out of a remote
  ('public,shared') search, so that part carries no new behaviour and is not
  what the node's (now removed) strict xfail was about.  It is kept because the spec names
  it, and the node docstring labels it as a guard.  Two controls keep it from
  being vacuous: the marker really is inside the staged candidate file, and a
  query for the source events answers locally while the same query is
  withheld remotely.
* One supplementary node
  ('test_dream_lesson_mixed_sources_with_shared_take_strictest') adds a
  'shared' source to the mixed-source scenario: a stricter variant of the
  same scenario.  It deliberately carries no Requirement:/Scenario: key, so
  the scenario mapping stays with the faithful node.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pl_support

# ---------------------------------------------------------------------------
# Fixture data (all synthetic)
# ---------------------------------------------------------------------------

#: The fixed clock the spec demands ("固定 --now").
DREAM_NOW = "2026-12-05T00:00:00Z"

#: The independent events a distilled lesson needs (docs/dream.md).
MIN_EVENTS = 2

#: The synthetic event memories a lesson can be distilled from.
#:
#: The bodies share their content words so the dream clusters them, and each
#: one cites a *different* transcript session, which is what makes the events
#: "independent" (docs/dream.md: a cluster needs at least '--min-events'
#: events whose sessions do not overlap).
EVENTS: dict[str, tuple[str, str]] = {
    "evt-alpha": (
        "The nightly deploy failed because the migration timed out on Friday.",
        "claude:sess-alpha1111@120",
    ),
    "evt-beta": (
        "The nightly deploy failed because the migration timed out on Thursday.",
        "claude:sess-beta2222@480",
    ),
    "evt-gamma": (
        "The nightly deploy failed because the migration timed out on Sunday.",
        "claude:sess-gamma3333@900",
    ),
}

#: The privacy levels the spec demands for the lesson candidate.
EXPECTED_LOCAL_PRIVATE = "local-private"
EXPECTED_PUBLIC = "public"

#: The two source events the private-lesson scenario is built from.
PRIVATE_EVENT_IDS = frozenset({"evt-alpha", "evt-beta"})


# ---------------------------------------------------------------------------
# Building the synthetic vault
# ---------------------------------------------------------------------------


def _build_vault(root: Path, privacy: dict[str, Any]) -> tuple[Path, list[str]]:
    """Create the synthetic vault with one event memory per entry of 'privacy'.

    'privacy' maps a memory id onto the privacy value written into its
    frontmatter; 'pl_support.ABSENT' writes no 'privacy' key at all (the
    shape "来源缺隐私字段" means).  Every event memory is marked
    "'type: event'", cites one transcript session and is referenced, which is
    what the dream needs to distil a lesson out of it.
    """
    vault = pl_support.init_vault(root / "vault")
    for mid, (body, ref) in EVENTS.items():
        if mid not in privacy:
            continue
        pl_support.write_memory(
            vault,
            mid,
            body,
            privacy=privacy[mid],
            extra={
                "type": "event",
                "status": "unconfirmed",
                "evidence": [ref],
                "reference_count": 1,
            },
        )
    pl_support.rebuild_index(vault)
    return vault, sorted(privacy)


# ---------------------------------------------------------------------------
# Running the dream
# ---------------------------------------------------------------------------


def _find_lesson_candidate(
    vault: Path,
) -> tuple[Path | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Locate the staged lesson candidate: (path, candidate, file frontmatter).

    A staged dream writes one Markdown file per concept below
    '_candidates/dream/<dream_id>/'; its frontmatter carries a 'candidates'
    list.  The lesson is the 'distill' candidate whose proposed memory has
    'type: lesson'.
    """
    for path in pl_support.candidate_files(vault):
        if path.suffix != ".md" or "dream" not in path.parts:
            continue
        try:
            frontmatter = pl_support.parse_frontmatter(path)
        except AssertionError:
            continue
        entries = frontmatter.get("candidates")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            changes = entry.get("changes")
            changes = changes if isinstance(changes, dict) else {}
            new_memory = changes.get("new_memory")
            new_memory = new_memory if isinstance(new_memory, dict) else {}
            if entry.get("action") == "distill" and new_memory.get("type") == "lesson":
                return path, entry, frontmatter
    return None, None, None


def _run_dream(vault: Path) -> dict[str, Any]:
    """Run one dream over 'vault' and collect everything a reader needs."""
    argv = [
        "dream",
        "run",
        "-r",
        str(vault),
        "--all",
        "--now",
        DREAM_NOW,
        "--min-events",
        str(MIN_EVENTS),
    ]
    proc = pl_support.run_cli(*argv)
    assert proc.returncode == 0, (
        f"memfw dream run exited {proc.returncode}\nargv: {argv}\n"
        f"stdout:\n{proc.stdout[-3000:]}\nstderr:\n{proc.stderr[-2000:]}"
    )
    path, candidate, frontmatter = _find_lesson_candidate(vault)
    return {
        "argv": argv,
        "proc": proc,
        "path": path,
        "candidate": candidate,
        "frontmatter": frontmatter,
        "vault": vault,
    }


def _dump(value: Any) -> str:
    """Readable dump of any payload for a failure message."""
    return json.dumps(value, ensure_ascii=False, default=str, indent=2)[:3000]


# ---------------------------------------------------------------------------
# The one observation point (ruling mm-G3)
#
# The spec fixes it: the lesson candidate's 'changes.new_memory.privacy'.
# It is read from that single place and compared for exact equality; no
# other place in the candidate is looked at.
# ---------------------------------------------------------------------------


def _new_memory(candidate: dict[str, Any]) -> dict[str, Any]:
    """The proposed lesson memory ('changes.new_memory') of a candidate."""
    changes = candidate.get("changes")
    changes = changes if isinstance(changes, dict) else {}
    new_memory = changes.get("new_memory")
    return new_memory if isinstance(new_memory, dict) else {}


def _assert_lesson_privacy(run: dict[str, Any], expected: str) -> None:
    """Assert the lesson candidate carries exactly 'expected' privacy.

    The observation point is fixed by the spec: 'changes.new_memory.privacy'.
    The value is compared for exact equality (no 'any of three places'
    reading, no case folding, no normalisation).
    """
    candidate = run["candidate"]
    assert candidate is not None, (
        "no lesson (distill) candidate was staged\n"
        f"argv: {run['argv']}\n"
        f"stdout:\n{run['proc'].stdout[-3000:]}\n"
        f"stderr:\n{run['proc'].stderr[-2000:]}\n"
        f"staged files: {[str(p) for p in pl_support.candidate_files(run['vault'])]}"
    )
    new_memory = _new_memory(candidate)
    assert "privacy" in new_memory, (
        "the lesson candidate carries no 'changes.new_memory.privacy'\n"
        f"candidate file: {run['path']}\n"
        f"candidate frontmatter:\n{_dump(run['frontmatter'])}\n"
        f"stdout:\n{run['proc'].stdout[-3000:]}\n"
        f"stderr:\n{run['proc'].stderr[-2000:]}"
    )
    value = new_memory["privacy"]
    assert value == expected, (
        f"the lesson candidate's 'changes.new_memory.privacy' is {value!r}, "
        f"expected {expected!r}\n"
        f"candidate file: {run['path']}\n"
        f"candidate frontmatter:\n{_dump(run['frontmatter'])}\n"
        f"stdout:\n{run['proc'].stdout[-3000:]}\n"
        f"stderr:\n{run['proc'].stderr[-2000:]}"
    )


# ---------------------------------------------------------------------------
# The scenario's AND clause: a remote retrieval of the lesson's marker string
# ---------------------------------------------------------------------------


def _lesson_marker(candidate: dict[str, Any]) -> str:
    """A word of the lesson body that the source event bodies also carry.

    It is the '标记串' the scenario's AND clause retrieves.  A word the lesson
    shares with its sources gives the query a real target -- the local-private
    source events answer it locally and a remote clearance must withhold them
    -- so a product that leaks either the staged lesson or its sources fails
    the clause.  A word only the lesson carries would make the query match
    nothing for every implementation, so the lesson-only words are just the
    fallback; a fallback makes the local control in
    '_assert_lesson_marker_is_withheld_remotely' fail loudly instead of
    passing silently.
    """
    body = str(_new_memory(candidate).get("body") or "")
    words = re.findall(r"[A-Za-z]{4,}", body)
    event_bodies = " ".join(body_text for body_text, _ in EVENTS.values()).lower()
    shared = [word for word in words if word.lower() in event_bodies]
    pool = shared or words
    assert pool, f"the lesson body carries no word to use as a marker: {body!r}"
    return max(pool, key=len)


# Ruling Q19 (2026-12-06) removed the apply step the clause used to name: a
# staged dream artefact cannot be applied through any public entry
# ('memfw candidate-apply' answers 'missing_content_hash'), and the privacy an
# approved memory inherits is guaranteed by the approval entry.  The helper
# that staged the reviewed lesson through 'memory_remember' and applied it is
# gone together with that clause.


def _without_query_echo(payload: Any) -> Any:
    """The payload minus the echoed request query.

    A read entry may echo the caller's query back in a top-level 'query'
    field.  That echo is the caller's own input, not the content of a withheld
    row, so the *field* is removed before the scan; nothing else is removed
    (the same reading the read-path files use).
    """
    if not isinstance(payload, dict):
        return payload
    trimmed = {key: value for key, value in payload.items() if key != "query"}
    search = trimmed.get("search")
    if isinstance(search, dict) and "query" in search:
        trimmed["search"] = {
            key: value for key, value in search.items() if key != "query"
        }
    return trimmed


def _search(vault: Path, query: str, *, remote: bool) -> tuple[list[str], str]:
    """Ids a CLI 'search' returns plus its payload text, local or remote."""
    argv = ["search", query, "-r", str(vault), "-n", "50", "--json"]
    env = {"MEMFW_MCP_CLEARANCE": pl_support.REMOTE_CLEARANCE} if remote else None
    proc = pl_support.run_cli(*argv, env=env)
    assert proc.returncode == 0, (
        f"memfw search exited {proc.returncode}\nargv: {argv}\n"
        f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-2000:]}"
    )
    payload = pl_support.cli_json(proc)
    text = json.dumps(
        _without_query_echo(payload), ensure_ascii=False, sort_keys=True, default=str
    )
    return pl_support.result_ids(payload), text


def _assert_lesson_marker_is_withheld_remotely(vault: Path, run: dict[str, Any]) -> None:
    """The AND clause of the private-lesson scenario (ruling Q19).

    '出现' is the marker string in any returned field, so the whole payload
    minus the echoed request query is scanned.  Two controls keep the clause
    from being vacuous: the marker really is inside the staged lesson, and the
    same query really does find the source events locally.
    """
    marker = _lesson_marker(run["candidate"])
    assert run["path"] is not None
    staged_text = Path(run["path"]).read_text(encoding="utf-8")
    assert marker in staged_text, (
        f"the marker {marker!r} is not in the staged candidate {run['path']}, so "
        "'the remote search does not return it' would be vacuous"
    )
    local_ids, _ = _search(vault, marker, remote=False)
    assert PRIVATE_EVENT_IDS <= set(local_ids), (
        f"the local search for the lesson's marker {marker!r} does not find the "
        f"source events, so the remote assertion below would be vacuous\n"
        f"ids: {local_ids}"
    )
    remote_ids, remote_text = _search(vault, marker, remote=True)
    assert not (PRIVATE_EVENT_IDS & set(remote_ids)), (
        "the source events are retrievable under a remote clearance\n"
        f"ids: {remote_ids}"
    )
    assert marker not in remote_text, (
        f"the lesson's marker {marker!r} is retrievable under a remote "
        f"clearance\nremote ids: {remote_ids}\npayload:\n{remote_text[:2000]}"
    )


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------


def test_dream_lesson_from_private_events_is_local_private(tmp_path: Path) -> None:
    """Requirement: 派生物继承来源中最严的隐私
    Scenario: 私有事件提炼出的 lesson

    GIVEN 两条满足构造的合成事件记忆，全部 'local-private'
    WHEN 'memfw dream run --now <固定时间> --min-events 2'
    THEN lesson 候选的 'changes.new_memory.privacy' 为 'local-private'
    AND 以远程 clearance 'public,shared' 检索其标记串，不出现该条目

    新行为（本节点原 strict xfail 只针对这一部分；r6 T6 已交付，去标）：lesson 候选的
    'changes.new_memory.privacy' 字段在基线 afb90a55 上根本不存在。

    AND 部分 = 读路径守卫，基线已通过，不覆盖新行为：基线上
    'local-private' 条目本来就不出现在远程 clearance 的检索结果里，所以这段
    断言不带来任何新行为；节点的类别（新行为，已交付去标）只由上面的
    THEN 决定。

    规划方 2026-12-06 裁定 Q19 把这一句从「对该候选 candidate-apply 之后远程
    检索」改成「以远程 clearance 检索其标记串」：dream 的多候选工件在公开面上
    没有 apply 入口（基线 afb90a55 实测 'memfw candidate-apply <dream 工件>
    --apply' 返回 rc=1 与 '{"error":"missing_content_hash","status":
    "missing_content_hash"}'，'memfw candidates' 不列它，'docs/dream.md' 的
    "## Applying" 段写明 "v1 only stages"），入库后的隐私继承由批准入口保证，
    不在本场景。
    """
    vault, _ids = _build_vault(
        tmp_path,
        {"evt-alpha": "local-private", "evt-beta": "local-private"},
    )
    run = _run_dream(vault)

    # The lesson candidate has to exist, otherwise every assertion below
    # would be vacuous.
    assert run["candidate"] is not None, (
        "no lesson (distill) candidate was staged\n"
        f"argv: {run['argv']}\n"
        f"stdout:\n{run['proc'].stdout[-3000:]}\n"
        f"stderr:\n{run['proc'].stderr[-2000:]}\n"
        f"staged files: {[str(p) for p in pl_support.candidate_files(vault)]}"
    )

    _assert_lesson_privacy(run, EXPECTED_LOCAL_PRIVATE)

    # AND (ruling Q19): a remote clearance does not retrieve the lesson's
    # marker string.  The same probes run without an xfail in
    # 'test_dream_lesson_marker_probes_hold_without_the_privacy_field', so a
    # defect in them shows up on the baseline instead of only on a delivery.
    _assert_lesson_marker_is_withheld_remotely(vault, run)


def test_dream_lesson_marker_probes_hold_without_the_privacy_field(
    tmp_path: Path,
) -> None:
    """The probes of the private-lesson AND clause, on their own.

    Ruling Q19's AND clause retrieves the lesson's marker string with a remote
    clearance.  Everything that clause needs -- the marker inside the staged
    lesson, the query finding the source events locally, the remote answer
    withholding them -- already holds on the baseline, so it is asserted here
    without an xfail: a defect in the helpers turns THIS node red on the
    baseline instead of surfacing only on a delivery, where the scenario node's
    strict xfail would report it as a product failure.

    It is a supplementary node and carries no Requirement:/Scenario: key; the
    scenario stays with
    'test_dream_lesson_from_private_events_is_local_private'.
    """
    vault, _ids = _build_vault(
        tmp_path,
        {"evt-alpha": "local-private", "evt-beta": "local-private"},
    )
    run = _run_dream(vault)
    assert run["candidate"] is not None, (
        "no lesson (distill) candidate was staged\n"
        f"argv: {run['argv']}\n"
        f"stdout:\n{run['proc'].stdout[-3000:]}\n"
        f"stderr:\n{run['proc'].stderr[-2000:]}\n"
        f"staged files: {[str(p) for p in pl_support.candidate_files(vault)]}"
    )
    _assert_lesson_marker_is_withheld_remotely(vault, run)


def test_dream_lesson_from_mixed_sources_takes_strictest(tmp_path: Path) -> None:
    """Requirement: 派生物继承来源中最严的隐私
    Scenario: 混合来源取最严

    GIVEN 一条 'public'、一条 'local-private' 的合成事件记忆
    WHEN 'memfw dream run --now <固定时间> --min-events 2'
    THEN lesson 候选的 'changes.new_memory.privacy' 为 'local-private'
    """
    vault, _ids = _build_vault(
        tmp_path,
        {"evt-alpha": "public", "evt-beta": "local-private"},
    )
    run = _run_dream(vault)
    _assert_lesson_privacy(run, EXPECTED_LOCAL_PRIVATE)


def test_dream_lesson_mixed_sources_with_shared_take_strictest(tmp_path: Path) -> None:
    """A stricter variant of the '混合来源取最严' scenario.

    The spec's ordering is 'local-private' > 'shared' > 'public'.  This node
    adds a 'shared' source to the mixed-source scenario: a 'shared' source
    next to a 'public' one must not relax the result either, so the strictest
    source ('local-private') still decides.

    It is a supplementary node, so it carries no Requirement:/Scenario: key:
    the spec scenario's GIVEN is two sources (one 'public', one
    'local-private') and that faithful mapping stays with
    'test_dream_lesson_from_mixed_sources_takes_strictest'.
    """
    vault, _ids = _build_vault(
        tmp_path,
        {
            "evt-alpha": "public",
            "evt-beta": "shared",
            "evt-gamma": "local-private",
        },
    )
    run = _run_dream(vault)
    _assert_lesson_privacy(run, EXPECTED_LOCAL_PRIVATE)


def test_dream_lesson_from_public_events_is_public(tmp_path: Path) -> None:
    """Requirement: 派生物继承来源中最严的隐私
    Scenario: 全部公开来源

    GIVEN 全部 'public' 的合成事件记忆
    WHEN 'memfw dream run --now <固定时间> --min-events 2'
    THEN lesson 候选的 'changes.new_memory.privacy' 为 'public'
    """
    vault, _ids = _build_vault(
        tmp_path,
        {"evt-alpha": "public", "evt-beta": "public"},
    )
    run = _run_dream(vault)
    _assert_lesson_privacy(run, EXPECTED_PUBLIC)


def test_dream_lesson_from_sources_without_privacy_is_local_private(
    tmp_path: Path,
) -> None:
    """Requirement: 派生物继承来源中最严的隐私
    Scenario: 来源缺隐私字段

    GIVEN 两条都缺 'privacy' 键的合成事件记忆（vault 默认配置，未设
    'legacy_privacy_default'）
    WHEN 'memfw dream run --now <固定时间> --min-events 2'
    THEN lesson 候选的 'changes.new_memory.privacy' 为 'local-private'
    """
    vault, _ids = _build_vault(
        tmp_path,
        {"evt-alpha": pl_support.ABSENT, "evt-beta": pl_support.ABSENT},
    )
    # The vault default decides for a missing privacy field; the spec's
    # scenario says "vault 默认配置", which is 'local-private' when unset.
    default_proc = pl_support.run_cli("privacy", "legacy-default", "-r", str(vault))
    assert default_proc.returncode == 0, (
        f"memfw privacy legacy-default exited {default_proc.returncode}\n"
        f"stdout:\n{default_proc.stdout[-1500:]}\nstderr:\n{default_proc.stderr[-1500:]}"
    )
    assert (
        json.loads(default_proc.stdout).get("legacy_privacy_default")
        == EXPECTED_LOCAL_PRIVATE
    ), (
        "the fixture vault does not use the default privacy default\n"
        f"stdout:\n{default_proc.stdout[-1500:]}"
    )

    run = _run_dream(vault)
    _assert_lesson_privacy(run, EXPECTED_LOCAL_PRIVATE)

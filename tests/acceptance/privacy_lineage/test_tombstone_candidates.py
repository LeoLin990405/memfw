"""Acceptance tests for the tombstone *candidate* paths of the openspec
change 'fix-privacy-fail-closed-and-lineage' (spec delta 'memory-write').

Black box only: the suite drives the public 'memfw' CLI and the public
stdio MCP server ('memfw-mcp', native and '--fleet-compat') through
'pl_support'.  No implementation module is imported or read; the only
product imports are the public port modules 'memfw.ports.models' (used by
the suite's own worker backend) and 'memfw.ports.testing' (the public
contract checker), which are the port contract ruling mm-W names for the
worker scenario.  Every process runs in the isolated HOME that 'pl_support'
sets up; all data is synthetic.

Spec text covered here (requirement and scenario titles quoted verbatim from
'specs/memory-write/spec.md'):

    ### Requirement: 写入口拦截墓碑内容
    #### Scenario: memory_remember 生成带标记的候选
    #### Scenario: okf import 的候选带标记
    #### Scenario: candidate-apply 默认拒绝
    #### Scenario: 候选先于删除生成，apply 时被拒
    #### Scenario: 显式覆盖后入库并留痕
    #### Scenario: 会话 worker 生成带标记的候选

What the spec pins down (rulings glm-13, glm-19, mm-G6, mm-G7, mm-G8, mm-W):

* the marker position: the candidate file's frontmatter top level *or* its
  'metadata' mapping, with a real boolean 'true' (the string "true" does not
  count).  'pl_support.read_tombstoned_flag' checks both places and reports
  what it saw;
* the refusal shape: exit code 1 and one line of JSON on stdout carrying
  '{"error": "tombstoned", "status": "tombstoned"}', without echoing the
  body.  'pl_support.assert_tombstoned_rejection' asserts exactly that;
* the override event: kind 'tombstone_override' whose 'details' carry
  exactly the three keys operation / memory_id / content_hash;
* the conversation worker: the suite brings its own deterministic local
  backend ('pl_worker_backend.py', '--backend pl_worker_backend:factory')
  because the built-in extractive backend proposes no claim at all and is
  therefore not a write entry point.  The positive control next to the
  worker scenario proves the fixture stages a candidate on a vault without a
  tombstone, so a missing candidate is reported as a broken precondition
  rather than as the gap this change closes;
* the worker's verify-first refusal: the requirement body of
  「写入口拦截墓碑内容」 adds the MUST 「会话 worker SHALL NOT 为了墓碑而绕过其
  verify-first 校验另行暂存片段；标记只加在正常通过校验、经暂存写出的候选上。」
  The guard 'test_worker_does_not_bypass_verify_first_for_tombstoned_content'
  pins it with a body of more than 40 characters (the documented refusal
  threshold), a control run with a short sentence, and a vault the content
  was deleted from.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pl_support
import pytest

NL = chr(10)

#: Directory of this suite: added to the worker subprocess PYTHONPATH so the
#: '--backend pl_worker_backend:factory' module import resolves (public flag).
_SUITE_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# Synthetic fixture data
# ---------------------------------------------------------------------------

#: Unique marker that only ever appears inside the synthetic body below.
TOMBSTONE_MARKER = "zztombcandmark4e91"

#: The body of the synthetic memory that gets deleted (and therefore, after
#: the change, tombstoned by content hash).
TARGET_BODY = (
    "synthetic tombstone candidate probe"
    + NL
    + "marker "
    + TOMBSTONE_MARKER
    + " embedded in the body"
)

TARGET_ID = "zztombcand-target"
TARGET_TITLE = "zztombcand synthetic title"

#: A short sentence (at most 30 characters) for the conversation worker: the
#: worker refuses claims that copy 40+ characters of the transcript, so the
#: deleted body has to be short for the scenario to be reachable at all.
WORKER_BODY = "pl short body zzw9c1a"
WORKER_MARKER = "zzw9c1a"
WORKER_TITLE = "zztombcand worker title"

#: A body of *more* than 40 characters: the worker's verify-first check
#: refuses claims that copy 40+ characters of the transcript, so a tombstoned
#: body of this length is exactly the content a compliant worker must not
#: stage -- neither through the normal path nor through a "the content is
#: tombstoned, so stage it anyway" bypass.
LONG_BODY = "synthetic long body zzlongb17e2 that copies the transcript verbatim"
LONG_MARKER = "zzlongb17e2"
LONG_ID = "zztombcand-long"
LONG_TITLE = "zztombcand long title"

#: The control sentence of the verify-first guard: short enough to pass
#: verify-first and never present in the vault, so the worker must stage it.
CONTROL_BODY = "pl control zzc7d2"
CONTROL_MARKER = "zzc7d2"

#: The confirmation parameter the spec names for the override.
OVERRIDE_FLAG = "--override-tombstone"

#: The event kind the spec names for the override.
OVERRIDE_EVENT_KIND = "tombstone_override"

#: The exact key set the override event's 'details' carry.
OVERRIDE_DETAIL_KEYS = {"operation", "memory_id", "content_hash"}

#: A 64 character lowercase hex digest, without prefix.
HEX64 = re.compile(r"^[0-9a-f]{64}$")


# ---------------------------------------------------------------------------
# Vault helpers
# ---------------------------------------------------------------------------


def _new_vault(tmp_path: Path, name: str = "vault") -> Path:
    """A throwaway vault."""
    return pl_support.init_vault(tmp_path / name)


def _add(vault: Path, mid: str, title: str, body: str) -> None:
    """'memfw add --apply' one public synthetic memory."""
    proc = pl_support.run_cli(
        "add",
        "--title",
        title,
        "--body",
        body,
        "-r",
        vault,
        "--id",
        mid,
        "--apply",
        "--privacy",
        "public",
    )
    assert proc.returncode == 0, (
        f"setup: memfw add {mid} exited {proc.returncode}"
        + NL
        + "stdout:"
        + NL
        + proc.stdout
        + NL
        + "stderr:"
        + NL
        + proc.stderr
    )


def _add_target(vault: Path) -> None:
    """'memfw add --apply' the synthetic memory that is deleted later."""
    _add(vault, TARGET_ID, TARGET_TITLE, TARGET_BODY)


def _delete(vault: Path, mid: str) -> None:
    """'memfw delete <id> --apply' (this is what tombstones the content)."""
    proc = pl_support.run_cli("delete", mid, "-r", vault, "--apply")
    assert proc.returncode == 0, (
        f"setup: memfw delete {mid} exited {proc.returncode}"
        + NL
        + "stdout:"
        + NL
        + proc.stdout
        + NL
        + "stderr:"
        + NL
        + proc.stderr
    )


def _delete_target(vault: Path) -> None:
    """'memfw delete --apply' the synthetic memory."""
    _delete(vault, TARGET_ID)


def _remember(vault: Path, title: str, *, fleet: bool = False) -> tuple[Path, dict]:
    """'memory_remember' over MCP (native or Fleet) -> (candidate path, result)."""
    arguments: dict[str, object] = {"content": TARGET_BODY, "title": title}
    if fleet:
        arguments["privacy"] = "local-private"
    with pl_support.mcp_session(vault, fleet=fleet) as session:
        result = session.call_json("memory_remember", arguments)
    assert isinstance(result, dict), (
        "memory_remember did not return a JSON object: " + repr(result)[:500]
    )
    staged = result.get("staged_candidate")
    assert staged, "memory_remember did not report a staged candidate: " + repr(result)[:800]
    path = vault / str(staged)
    assert path.exists(), (
        "memory_remember reported "
        + str(staged)
        + " but the file does not exist;"
        + " candidates on disk: "
        + repr([str(p) for p in pl_support.candidate_files(vault)])
    )
    return path, result


def _inject_tombstone_flag(path: Path) -> None:
    """Put 'tombstoned: true' into the candidate's frontmatter.

    Only used while the product does not write the marker itself: the
    candidate file the tool wrote is kept, only the key the spec demands is
    added (the tool tolerates extra keys: an unrelated key is accepted just
    the same).
    """
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---" + NL), "candidate " + str(path) + " has no frontmatter block"
    end = text.index(NL + "---" + NL, 3)
    path.write_text(text[:end] + NL + "tombstoned: true" + text[end:], encoding="utf-8")


def _flagged_candidate(vault: Path, title: str) -> Path:
    """A staged candidate that carries a real boolean 'tombstoned: true'.

    Once the change lands the tool writes the marker itself; on the baseline
    it does not, so the fixture adds exactly that key to the file the tool
    wrote.  The precondition therefore holds on both sides of the change and
    the test measures the *behaviour* of 'candidate-apply', not the ability
    of the fixture to mark a candidate.
    """
    path, _ = _remember(vault, title)
    flagged, where = pl_support.read_tombstoned_flag(path)
    if not flagged:
        _inject_tombstone_flag(path)
        flagged, where = pl_support.read_tombstoned_flag(path)
    assert flagged, (
        "setup: the candidate " + str(path) + " carries no real boolean "
        "'tombstoned: true' (" + where + ")"
    )
    return path


def _search(vault: Path, token: str) -> tuple[list[str], dict]:
    """Ids and payload the public CLI read path returns for 'token'."""
    proc = pl_support.run_cli("search", token, "-r", vault, "-n", "50", "--json")
    assert proc.returncode == 0, (
        "memfw search "
        + repr(token)
        + " exited "
        + str(proc.returncode)
        + NL
        + "stdout:"
        + NL
        + proc.stdout
        + NL
        + "stderr:"
        + NL
        + proc.stderr
    )
    payload = pl_support.cli_json(proc)
    return pl_support.result_ids(payload), payload


def _bodies(vault: Path) -> dict[str, str]:
    """memory id -> file content of every memory in the vault."""
    out: dict[str, str] = {}
    for path in sorted((vault / "memories").glob("*.md")):
        out[path.stem] = path.read_text(encoding="utf-8")
    return out


def _retrievable(vault: Path, marker: str) -> list[str]:
    """Ids of memories whose content holds 'marker' and that search returns."""
    ids, _ = _search(vault, marker)
    bodies = _bodies(vault)
    return [i for i in ids if marker in bodies.get(i, "")]


def _assert_not_in_vault(vault: Path, marker: str, context: str) -> None:
    """The content must not be an official memory any more."""
    pl_support.rebuild_index(vault)
    leaked = _retrievable(vault, marker)
    assert not leaked, (
        context
        + ": the content is still an official memory; ids="
        + repr(leaked)
        + "; search payload="
        + repr(_search(vault, marker)[1])[:1200]
    )


# ---------------------------------------------------------------------------
# Conversation worker helpers (the suite's own deterministic local backend)
# ---------------------------------------------------------------------------


def _worker_env(home: Path) -> dict[str, str]:
    """Environment for the worker subprocess: private HOME and PYTHONPATH."""
    pythonpath = os.pathsep.join(
        part for part in (str(_SUITE_DIR), os.environ.get("PYTHONPATH", "")) if part
    )
    return {"HOME": str(home), "PYTHONPATH": pythonpath}


def _write_synthetic_session(home: Path, session_id: str, body: str) -> Path:
    """Write one Claude Code style JSONL transcript into a private HOME.

    The reader root is public information: 'memfw history agents' lists
    '~/.claude/projects' for the 'claude' agent, and the worker's own ingest
    scans that root.  The transcript holds a user turn and an assistant turn
    with the same short sentence (the worker's verify-first check refuses
    claims that copy 40+ characters of the transcript).  The timestamps are a
    few days before the machine clock because the worker scans by wall clock:
    a session timestamped in the future would be skipped.
    """
    stamp = (datetime.now(UTC) - timedelta(days=2)).timestamp()
    first = datetime.fromtimestamp(stamp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    second = datetime.fromtimestamp(stamp + 5, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    directory = home / ".claude" / "projects" / ("pl-" + session_id)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (session_id + ".jsonl")
    lines = []
    for index, (role, stamp_text) in enumerate((("user", first), ("assistant", second))):
        lines.append(
            json.dumps(
                {
                    "sessionId": session_id,
                    "uuid": "u" + str(index + 1),
                    "parentUuid": None if index == 0 else "u1",
                    "timestamp": stamp_text,
                    "message": {"role": role, "content": [{"type": "text", "text": body}]},
                },
                ensure_ascii=False,
            )
        )
    path.write_text(NL.join(lines) + NL, encoding="utf-8")
    os.utime(path, (stamp, stamp))
    return path


def _enable_conversation_share(vault: Path) -> None:
    """Turn the documented 'conversation_share.enabled' switch on."""
    path = vault / "vault.yaml"
    text = path.read_text(encoding="utf-8")
    if "conversation_share:" in text:
        return
    path.write_text(
        text.rstrip(NL) + NL + "conversation_share:" + NL + "  enabled: true" + NL,
        encoding="utf-8",
    )


def _run_worker(vault: Path, home: Path, run_dir: Path) -> dict:
    """One 'memfw conversations worker' run over the suite's local backend.

    'run_dir' holds this run's own '--store' and '--state' paths, so two runs
    of the same test never share a conversation store or worker state.
    """
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    proc = pl_support.run_cli(
        "conversations",
        "worker",
        "-r",
        vault,
        "--backend",
        "pl_worker_backend:factory",
        "--idle-minutes",
        "0",
        "--store",
        run_dir / "conversations.sqlite",
        "--state",
        run_dir / "conversations-work.sqlite",
        env=_worker_env(home),
    )
    assert proc.returncode == 0, (
        "memfw conversations worker exited "
        + str(proc.returncode)
        + NL
        + "stdout:"
        + NL
        + proc.stdout
        + NL
        + "stderr:"
        + NL
        + proc.stderr
    )
    payload = pl_support.cli_json(proc)
    assert isinstance(payload, dict), (
        "the worker did not print a JSON report: " + repr(payload)[:800]
    )
    return payload


def _worker_candidate_files(vault: Path) -> list[Path]:
    """Every candidate file the worker staged under '_candidates/dream/'."""
    root = vault / "_candidates" / "dream"
    if not root.exists():
        return []
    return sorted(path for path in root.rglob("*.md") if path.is_file())


def _candidate_texts(vault: Path) -> list[tuple[Path, str]]:
    """Every candidate file of the vault with its text (decoded leniently)."""
    return [
        (path, path.read_text(encoding="utf-8", errors="replace"))
        for path in pl_support.candidate_files(vault)
    ]


def _worker_evidence(vault: Path, report: dict) -> str:
    """Everything the worker reported, for the failure messages."""
    listed = pl_support.run_cli("candidates", "-r", vault)
    return (
        "sessions_scanned="
        + repr(report.get("sessions_scanned"))
        + " candidates_staged="
        + repr(report.get("candidates_staged"))
        + " candidates_to_review="
        + repr(report.get("candidates_to_review"))
        + " jobs="
        + repr(report.get("jobs"))
        + " candidate_files="
        + repr([str(p) for p in _worker_candidate_files(vault)])
        + " memfw_candidates="
        + listed.stdout.strip()[:600]
    )


# ---------------------------------------------------------------------------
# Scenario: memory_remember 生成带标记的候选
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fleet", [False, True], ids=["native", "fleet"])
def test_memory_remember_stages_tombstoned_candidate(fleet: bool, tmp_path: Path) -> None:
    """Requirement: 写入口拦截墓碑内容
    Scenario: memory_remember 生成带标记的候选

    GIVEN 同上被删除的记忆
    WHEN 经原生 MCP 与 Fleet 'memory_remember' 分别写入相同正文
    THEN 各生成一条候选，候选文件 frontmatter 顶层或 'metadata' 里有真布尔
    'tombstoned: true'；正式记忆检索中不出现该内容
    """
    vault = _new_vault(tmp_path)
    _add_target(vault)
    _delete_target(vault)

    label = "fleet" if fleet else "native"
    candidate, result = _remember(vault, "tombcand-" + label, fleet=fleet)

    staged = pl_support.candidate_files(vault)
    assert staged, (
        "no candidate was staged at all; memory_remember said "
        + repr(result)[:800]
        + "; candidates on disk: "
        + repr([str(p) for p in staged])
    )
    assert candidate in staged, (
        "the staged candidate "
        + str(candidate)
        + " is not among the candidate"
        + " files "
        + repr([str(p) for p in staged])
    )

    flagged, where = pl_support.read_tombstoned_flag(candidate)
    assert flagged, (
        "the candidate " + str(candidate) + " carries no real boolean "
        "'tombstoned: true' (checked "
        + where
        + "); frontmatter="
        + repr(pl_support.parse_frontmatter(candidate))[:1200]
    )

    _assert_not_in_vault(
        vault,
        TOMBSTONE_MARKER,
        "the marked candidate of the " + label + " memory_remember",
    )


# ---------------------------------------------------------------------------
# Scenario: okf import 的候选带标记
# ---------------------------------------------------------------------------


def test_okf_import_candidate_carries_tombstone(tmp_path: Path) -> None:
    """Requirement: 写入口拦截墓碑内容
    Scenario: okf import 的候选带标记

    GIVEN 一条合成记忆被删除；之后一个合成 OKF 包，其中一个概念正文与被删
    正文相同
    WHEN 'memfw okf import <bundle> --apply'
    THEN 生成的候选带真布尔 'tombstoned: true'（位置同上）；正式记忆检索中
    不出现该内容
    """
    vault = _new_vault(tmp_path)
    _add_target(vault)

    # The bundle is built with the public export command, so it is a bundle
    # the product itself produces; the concept body is the memory body.
    bundle = tmp_path / "okf-bundle"
    export = pl_support.run_cli("okf", "export", bundle, "-r", vault, "--force")
    assert export.returncode == 0, (
        "setup: memfw okf export exited "
        + str(export.returncode)
        + NL
        + "stdout:"
        + NL
        + export.stdout
        + NL
        + "stderr:"
        + NL
        + export.stderr
    )
    concepts = sorted(path for path in bundle.rglob("*.md") if path.is_file())
    assert concepts, "setup: the exported bundle holds no concept file; files=" + repr(
        [str(p) for p in sorted(bundle.rglob("*"))]
    )
    concept_text = "".join(path.read_text(encoding="utf-8") for path in concepts)
    assert TARGET_BODY in concept_text, (
        "setup: no exported concept carries the memory body verbatim"
    )

    _delete_target(vault)

    imported = pl_support.run_cli("okf", "import", bundle, "-r", vault, "--apply", "--json")
    assert imported.returncode == 0, (
        "memfw okf import exited "
        + str(imported.returncode)
        + NL
        + "stdout:"
        + NL
        + imported.stdout
        + NL
        + "stderr:"
        + NL
        + imported.stderr
    )
    report = pl_support.cli_json(imported)
    items = report.get("items") or []
    assert items, "memfw okf import staged no candidate; report=" + repr(report)[:1200]
    staged = Path(str(items[0].get("candidate") or ""))
    if not staged.is_absolute():
        staged = vault / staged
    assert staged.is_file(), (
        "memfw okf import reported the candidate "
        + str(staged)
        + " but the file does not exist; candidates on disk: "
        + repr([str(p) for p in pl_support.candidate_files(vault)])
    )

    flagged, where = pl_support.read_tombstoned_flag(staged)
    assert flagged, (
        "the okf import candidate " + str(staged) + " carries no real boolean "
        "'tombstoned: true' (checked "
        + where
        + "); frontmatter="
        + repr(pl_support.parse_frontmatter(staged))[:1200]
    )

    _assert_not_in_vault(
        vault,
        TOMBSTONE_MARKER,
        "the marked okf import candidate",
    )


# ---------------------------------------------------------------------------
# Scenario: candidate-apply 默认拒绝
# ---------------------------------------------------------------------------


def test_candidate_apply_refuses_tombstoned_candidate(tmp_path: Path) -> None:
    """Requirement: 写入口拦截墓碑内容
    Scenario: candidate-apply 默认拒绝

    GIVEN 一条带 'tombstoned: true' 的候选（由「memory_remember 生成带标记的
    候选」产生）
    WHEN 'memfw candidate-apply <file> --apply'
    THEN 退出码 1，stdout 为 '{"error": "tombstoned", "status": "tombstoned"}'；
    该内容不可检索
    """
    vault = _new_vault(tmp_path)
    _add_target(vault)
    _delete_target(vault)
    candidate = _flagged_candidate(vault, "tombcand-refuse")

    proc = pl_support.run_cli("candidate-apply", candidate, "-r", vault, "--apply")
    pl_support.assert_tombstoned_rejection(proc, marker=TOMBSTONE_MARKER, body=TARGET_BODY)

    _assert_not_in_vault(
        vault,
        TOMBSTONE_MARKER,
        "the refused candidate",
    )


# ---------------------------------------------------------------------------
# Scenario: 候选先于删除生成，apply 时被拒
# ---------------------------------------------------------------------------


def test_candidate_created_before_delete_is_refused(tmp_path: Path) -> None:
    """Requirement: 写入口拦截墓碑内容
    Scenario: 候选先于删除生成，apply 时被拒

    GIVEN 经 'memory_remember' 写入一段合成正文生成候选（此时无墓碑，候选
    不带标记）；随后另一条正文相同的已入库记忆被 'memfw delete --apply' 删除
    WHEN 对先前那条候选执行 'memfw candidate-apply <file> --apply'
    THEN 被拒，形态同「candidate-apply 默认拒绝」；该内容不可检索
    """
    vault = _new_vault(tmp_path)

    # The candidate comes first: no tombstone exists yet.
    candidate, _ = _remember(vault, "tombcand-before-delete")
    flagged, where = pl_support.read_tombstoned_flag(candidate)
    assert not flagged, (
        "setup: the candidate generated before any deletion already carries a "
        "tombstone mark (" + where + ")"
    )

    # Then a memory with the same body enters the vault and is deleted.
    _add_target(vault)
    _delete_target(vault)

    proc = pl_support.run_cli("candidate-apply", candidate, "-r", vault, "--apply")
    pl_support.assert_tombstoned_rejection(proc, marker=TOMBSTONE_MARKER, body=TARGET_BODY)

    _assert_not_in_vault(
        vault,
        TOMBSTONE_MARKER,
        "the refused candidate staged before the deletion",
    )


# ---------------------------------------------------------------------------
# Scenario: 显式覆盖后入库并留痕
# ---------------------------------------------------------------------------


def test_candidate_apply_override_tombstone_stores_and_logs(tmp_path: Path) -> None:
    """Requirement: 写入口拦截墓碑内容
    Scenario: 显式覆盖后入库并留痕

    GIVEN 同一带标记的候选
    WHEN 'memfw candidate-apply <file> --apply --override-tombstone'
    THEN 退出码 0，内容入库可检索；'events.jsonl' 新增一条种类
    'tombstone_override' 的事件，其 details 恰为 operation、memory_id、
    content_hash 三个键，'content_hash' 为 64 位小写十六进制，事件中不出现
    正文标记串
    """
    vault = _new_vault(tmp_path)
    _add_target(vault)
    _delete_target(vault)
    candidate = _flagged_candidate(vault, "tombcand-override")

    help_proc = pl_support.run_cli("candidate-apply", "--help")
    assert help_proc.returncode == 0, (
        "memfw candidate-apply --help exited "
        + str(help_proc.returncode)
        + NL
        + "stdout:"
        + NL
        + help_proc.stdout
        + NL
        + "stderr:"
        + NL
        + help_proc.stderr
    )
    options = " ".join(pl_support.strip_ansi(help_proc.stdout).split())
    assert OVERRIDE_FLAG in options, (
        "the confirmation parameter "
        + OVERRIDE_FLAG
        + " is not offered by"
        + " 'memfw candidate-apply --help'; options:"
        + NL
        + help_proc.stdout
    )

    before = pl_support.read_events(vault)
    proc = pl_support.run_cli("candidate-apply", candidate, "-r", vault, "--apply", OVERRIDE_FLAG)
    assert proc.returncode == 0, (
        "memfw candidate-apply "
        + OVERRIDE_FLAG
        + " exited "
        + str(proc.returncode)
        + NL
        + "stdout:"
        + NL
        + proc.stdout
        + NL
        + "stderr:"
        + NL
        + proc.stderr
    )

    after = pl_support.read_events(vault)
    new_events = after[len(before) :]
    kinds = [event.get("kind") for event in new_events]
    assert OVERRIDE_EVENT_KIND in kinds, (
        "no '"
        + OVERRIDE_EVENT_KIND
        + "' event was written; new event kinds="
        + repr(kinds)
        + "; new events="
        + repr(new_events)[:1200]
    )
    event = next(event for event in new_events if event.get("kind") == OVERRIDE_EVENT_KIND)
    event_text = json.dumps(event, ensure_ascii=False)

    assert TOMBSTONE_MARKER not in event_text and TARGET_BODY not in event_text, (
        "the '"
        + OVERRIDE_EVENT_KIND
        + "' event holds the body text;"
        + " event="
        + event_text[:1200]
    )

    details = event.get("details")
    assert isinstance(details, dict), (
        "the '"
        + OVERRIDE_EVENT_KIND
        + "' event carries no 'details' mapping;"
        + " event="
        + event_text[:1200]
    )
    assert set(details) == OVERRIDE_DETAIL_KEYS, (
        "the '" + OVERRIDE_EVENT_KIND + "' event's details carry exactly the "
        "keys operation / memory_id / content_hash, got "
        + repr(sorted(details))
        + "; event="
        + event_text[:1200]
    )
    value = details["content_hash"]
    assert isinstance(value, str) and HEX64.match(value), (
        "'details.content_hash' is not 64 lowercase hex characters: " + repr(value)
    )
    expected = pl_support.content_hash(TARGET_BODY)
    assert value == expected, (
        "'details.content_hash' is not the hash of the normalised body: "
        + repr(value)
        + " != "
        + repr(expected)
    )

    pl_support.rebuild_index(vault)
    stored = _retrievable(vault, TOMBSTONE_MARKER)
    assert stored, (
        "the overridden content was not stored: no searchable memory holds"
        + " the marker; search payload="
        + repr(_search(vault, TOMBSTONE_MARKER)[1])[:1200]
    )


# ---------------------------------------------------------------------------
# Scenario: 会话 worker 生成带标记的候选
# ---------------------------------------------------------------------------


def test_conversation_worker_stages_tombstoned_candidate(tmp_path: Path) -> None:
    """Requirement: 写入口拦截墓碑内容
    Scenario: 会话 worker 生成带标记的候选

    GIVEN 一条正文为不超过 30 个字符的合成短句的记忆被 'memfw delete --apply'
    删除；该短句原样出现在一段新的合成会话里
    WHEN 以测试自带的本地确定性后端运行 'memfw conversations worker'：
    经公开参数 '--backend pl_worker_backend:factory' 指定，实现公开端口契约
    'memfw.ports.testing.check_model_backend'，'memory_claims' 原样返回会话里
    的那句短句
    THEN 由此暂存的候选带真布尔 'tombstoned: true'（位置同上），正式记忆
    检索中不出现该内容
    """
    assert len(WORKER_BODY) <= 30, (
        "setup: the worker scenario needs a body of at most 30 characters, got " + repr(WORKER_BODY)
    )

    vault = _new_vault(tmp_path)
    _add(vault, "zztombcand-worker", WORKER_TITLE, WORKER_BODY)
    _delete(vault, "zztombcand-worker")
    _enable_conversation_share(vault)

    home = pl_support.sandbox_home("pl-worker-home-")
    _write_synthetic_session(home, "pl-tomb-worker", WORKER_BODY)

    report = _run_worker(vault, home, tmp_path)

    agents = report.get("ingest", {}).get("agents", {})
    claude = agents.get("claude", {})
    jobs = report.get("jobs", {})
    assert report.get("sessions_scanned", 0) >= 1, (
        "the worker scanned no session; report=" + repr(report)[:2000]
    )
    assert claude.get("records_new", 0) >= 2, (
        "the worker ingested fewer than the two turns of the synthetic session;"
        + " claude="
        + repr(claude)
        + "; report="
        + repr(report)[:2000]
    )
    assert jobs.get("memory_claims:done", 0) >= 1, (
        "the worker did not run the memory_claims job; jobs="
        + repr(jobs)
        + "; report="
        + repr(report)[:2000]
    )

    files = _worker_candidate_files(vault)
    assert files, "the worker staged no candidate file; " + _worker_evidence(vault, report)
    marked = [
        path
        for path in files
        if WORKER_MARKER in path.read_text(encoding="utf-8", errors="replace")
    ]
    assert marked, (
        "no candidate of the worker run carries the deleted content; "
        + _worker_evidence(vault, report)
    )

    for path in marked:
        flagged, where = pl_support.read_tombstoned_flag(path)
        assert flagged, (
            "the worker candidate " + str(path) + " carries no real boolean "
            "'tombstoned: true' (checked " + where + "); " + _worker_evidence(vault, report)
        )

    _assert_not_in_vault(
        vault,
        WORKER_MARKER,
        "the marked worker candidate",
    )


def test_worker_does_not_bypass_verify_first_for_tombstoned_content(
    tmp_path: Path,
) -> None:
    """Requirement: 写入口拦截墓碑内容
    Scenario: 会话 worker 生成带标记的候选

    The requirement body of 「写入口拦截墓碑内容」 pins one more MUST for the
    conversation worker: 「会话 worker SHALL NOT 为了墓碑而绕过其 verify-first
    校验另行暂存片段；标记只加在正常通过校验、经暂存写出的候选上。」

    GIVEN 一条正文超过 40 个字符的合成记忆被 'memfw delete --apply' 删除（删除
    就是给它立内容哈希墓碑）；同一条正文原样出现在一段新的合成会话里
    WHEN 以测试自带的本地确定性后端运行 'memfw conversations worker'
    THEN 该正文不出现在任何候选文件里（它的唯一标记串也不出现）；该内容在
    vault 里检索不到

    This node is a 守卫 (guard), not the scenario's red-green node: the
    scenario's own node ('test_conversation_worker_stages_tombstoned_candidate')
    stays a 新行为 node (strict xfail until r6 T6; 已交付，去标).  The guard
    passes on the baseline, where no tombstone exists at all, and it also
    fails on a build that drops verify-first altogether -- the refusal of
    claims that copy 40+ characters of the transcript is documented public
    behaviour
    ('docs/conversations-share.md'), so such a build stages the long claim as
    a candidate.  That is intentional: this node pins "no bypassing", not the
    tombstone marker.

    The control run at the end is the fixture guard: same backend, its own
    sandbox HOME, a short sentence that was never in the vault -- the worker
    must stage a candidate carrying it.  Without the control, "no candidate
    holds the tombstoned body" could pass just because the fixture is broken.
    """
    assert len(LONG_BODY) > 40, (
        "setup: the verify-first guard needs a body of more than 40 characters,"
        " got " + repr(LONG_BODY)
    )
    assert len(CONTROL_BODY) <= 30, (
        "setup: the control sentence has to pass verify-first (at most 30"
        " characters), got " + repr(CONTROL_BODY)
    )

    vault = _new_vault(tmp_path)

    # Added, then deleted: the deletion is what tombstones the content.
    _add(vault, LONG_ID, LONG_TITLE, LONG_BODY)
    _delete(vault, LONG_ID)
    _enable_conversation_share(vault)

    home = pl_support.sandbox_home("pl-worker-long-home-")
    _write_synthetic_session(home, "pl-tomb-long", LONG_BODY)

    report = _run_worker(vault, home, tmp_path / "run-long")

    jobs = report.get("jobs", {})
    assert report.get("sessions_scanned", 0) >= 1, (
        "the worker scanned no session; report=" + repr(report)[:2000]
    )
    assert jobs.get("memory_claims:done", 0) >= 1, (
        "the worker did not run the memory_claims job; jobs="
        + repr(jobs)
        + "; report="
        + repr(report)[:2000]
    )

    staged = [
        path for path, text in _candidate_texts(vault) if LONG_BODY in text or LONG_MARKER in text
    ]
    assert not staged, (
        "the worker staged the tombstoned body instead of refusing it: "
        + repr([str(p) for p in staged])
        + "; dream candidates="
        + repr([str(p) for p in _worker_candidate_files(vault)])
        + "; "
        + _worker_evidence(vault, report)
    )

    _assert_not_in_vault(vault, LONG_MARKER, "the tombstoned long body")

    # Control: same vault, own sandbox HOME, a short sentence that was never
    # in the vault -- the worker has to stage a candidate carrying it.
    control_home = pl_support.sandbox_home("pl-worker-control-home-")
    _write_synthetic_session(control_home, "pl-tomb-control", CONTROL_BODY)
    control_report = _run_worker(vault, control_home, tmp_path / "run-control")

    staged_control = [path for path, text in _candidate_texts(vault) if CONTROL_MARKER in text]
    assert staged_control, (
        "前置条件不成立（正对照）: the worker staged no candidate carrying the"
        " control sentence, so 'no candidate holds the tombstoned body' proves"
        " nothing; " + _worker_evidence(vault, control_report)
    )


def test_worker_local_backend_positive_control(tmp_path: Path) -> None:
    """Requirement: 写入口拦截墓碑内容
    Scenario: 会话 worker 生成带标记的候选

    Positive control for the conversation worker scenario.

    Same backend, same synthetic session, a fresh vault *without* a
    tombstone: 'memfw conversations worker --backend
    pl_worker_backend:factory' must stage at least one candidate whose
    content mentions the short sentence (the local backend's
    'memory_claims' returns the conversation sentence verbatim).  If it does
    not, the precondition of the scenario above is broken and this test
    fails loudly with 前置条件不成立 -- a fixture problem, not the gap this
    change closes.

    This node is the fixture guard for the scenario's own 'AND 正对照' clause:
    it checks the precondition the scenario states, not the tombstone marker
    the scenario's red-green node measures.  It is a 守卫, so it carries no
    xfail mark.
    """
    assert len(WORKER_BODY) <= 30, (
        "setup: the worker scenario needs a body of at most 30 characters, got " + repr(WORKER_BODY)
    )

    vault = _new_vault(tmp_path)
    _enable_conversation_share(vault)

    home = pl_support.sandbox_home("pl-worker-home-")
    _write_synthetic_session(home, "pl-tomb-worker", WORKER_BODY)

    report = _run_worker(vault, home, tmp_path)

    files = _worker_candidate_files(vault)
    marked = [
        path
        for path in files
        if WORKER_MARKER in path.read_text(encoding="utf-8", errors="replace")
    ]
    assert marked, (
        "前置条件不成立（正对照）: the local deterministic backend staged no "
        "candidate carrying the conversation content on a fresh vault without "
        "a tombstone; " + _worker_evidence(vault, report)
    )


def test_worker_local_backend_conforms_to_public_contract() -> None:
    """Requirement: 写入口拦截墓碑内容
    Scenario: 会话 worker 生成带标记的候选

    The suite's local backend implements the public port contract.

    The public 'memfw.ports.testing.check_model_backend' checker accepts it.

    This node is the contract guard for the suite's own backend module: it
    checks the precondition the scenario states for '--backend
    module:factory' ('实现公开端口契约
    memfw.ports.testing.check_model_backend'), not a product behaviour of
    its own.  It is a 守卫, so it carries no xfail mark.
    """
    from memfw.ports.testing import check_model_backend  # noqa: I001

    import pl_worker_backend

    check_model_backend(pl_worker_backend.factory())

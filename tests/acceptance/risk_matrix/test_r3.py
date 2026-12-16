"""Black-box acceptance tests for risk channel R3.

Deletion must leave no residue anywhere and deleted content must never
silently revive -- not through a direct re-add, not through a staged
candidate, and not through the conversation worker.

Every test runs against a throwaway vault under ``tmp_path`` with a
throwaway HOME and cache (``risk_support.sandbox_env``) and synthetic data
only.  Nothing here imports or reads memfw implementation code; the only
interfaces used are the public ``memfw`` CLI (and the public adapter CLI
``memfw-adapter-bm25s``), the public MCP stdio servers, and the documented
on-disk shapes of the synthetic vault the test builds.

Observation rules (audit #1 I5/I7/I8):
* Every synthetic memory carries a *query* token and a disjoint *secret*
  token (both in title and body); reads search the query token and the
  complete responses are scanned for the secret and the memory id, at the
  union clearance ``local-private,shared,public`` (a residue that widened
  its visibility is caught too), with a control memory that must stay a
  result row of every entry.
* A residue check only proves something when the store it reads really
  holds a detectable copy first: each store with a public build entry is
  built with the target in it, and a sibling memory whose file is removed
  behind memfw's back proves that ``forget residue`` detects a stale copy in
  exactly those stores.  Stores without a public way to plant a detectable
  copy (Qdrant export, QMD manifest join, corroboration, usage, entities)
  are listed as spec gaps in the report.
* A G3 "rewrite" outcome is classified three ways: accepted (gap
  assertion), a public refusal / tombstone mark (gap closed), or an
  ordinary error (traceback, usage error, unrecognised failure), which is a
  plain failure and never counted as the known gap.

Baseline facts (3c168d4, measured):
* ``memfw delete <id> --apply`` removes the memory file and the FTS entry;
  ``forget residue`` reports the index and vault history clean.  The related
  projection, the catalog database and the bm25s adapter index keep the
  deleted memory until rebuilt -- the derived-store cascade part of G3
  (``closed by <后续 change，待定>``).
* ``memfw add --id <deleted-id>`` is refused (exit 2, "Memory id already
  used") -- the tombstone blocks id reuse.
* Spec-known gap G3 (no content tombstone): re-adding the same content
  succeeds with a fresh id; applying a same-content candidate succeeds;
  ``memfw candidates`` lists a candidate referencing a deleted memory as
  plain "pending"; the worker (suite backend ``risk_backend:factory``)
  stages a candidate carrying the deleted content with no tombstoned mark.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import risk_support as rs
import yaml

#: Directory of this suite: added to the worker subprocess PYTHONPATH so the
#: ``--backend risk_backend:factory`` module import resolves (public flag).
_BACKEND_DIR = Path(__file__).resolve().parent

#: Fixed tokens of the worker scenario: the tombstoned vault and the fresh
#: control vault replay byte-identical sessions (audit #1 I8).
_WORKER_Q = "wkqzebrafin"
_WORKER_S = "wksokapimo"
#: 28 characters: the worker refuses claims copying 40+ characters of the
#: transcript (docs/conversations-share.md), so the body must stay short.
_WORKER_BODY = f"Note {_WORKER_Q} {_WORKER_S}."
_WORKER_SESSION = "conv-wk1"


# ---------------------------------------------------------------------------
# Local helpers (fixture shape; each test keeps its own vault)
# ---------------------------------------------------------------------------


def _fresh_vault(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """One throwaway vault plus a throwaway HOME/cache environment."""
    env = rs.sandbox_env(tmp_path)
    root = tmp_path / "vault"
    rs.cli("init", root, env=env)
    return root, env


def _add(root: Path, env: dict[str, str], title: str, body: str) -> str:
    """Add a memory through the public CLI, rebuild the index, return its id."""
    mid = rs.cli_add(root, title, body, env=env)
    rs.rebuild(root, env)
    return mid


def _delete(root: Path, env: dict[str, str], mid: str) -> None:
    rs.cli("delete", mid, "--apply", "-r", root, env=env)


def _tokens(seed: str) -> tuple[str, str]:
    """(query token, secret token) -- disjoint, unique."""
    return rs.mk(f"{seed}q"), rs.mk(f"{seed}s")


def _control(root: Path, env: dict[str, str], query: str) -> str:
    """A public control memory that shares the query token (never deleted)."""
    return _add(root, env, f"control {query}", f"Unrelated control note {query}.")


def _leaks(
    root: Path,
    env: dict[str, str],
    query: str,
    tokens: list[str],
    control_id: str,
    *,
    transcripts: dict[str, list[str]] | None = None,
) -> list[str]:
    """Read entries whose complete response carries a private token.

    Union clearance; the control must be a result row of every entry, so an
    empty sweep cannot pass.  The complete response of every entry is
    scanned (audit #2 M-a); only the worker test passes ``transcripts`` so
    that a Fleet ``recall`` row that is verbatim a turn of the session it
    replayed itself is left out (``risk_support.raw_leaks``).
    """
    entries = rs.read_entries(root, env, query, clearance=rs.ALL_CLEARANCES)
    rs.assert_ids_visible_everywhere(entries, [control_id], "control memory")
    return rs.raw_leaks(entries, tokens, transcripts=transcripts)


def _list_ids(root: Path, env: dict[str, str]) -> set[str]:
    return {m["id"] for m in rs.json_doc(rs.cli("list", "--json", "-r", root, env=env))["memories"]}


def _conversation_setup(
    tmp_path: Path,
    root: Path,
    env: dict[str, str],
    turns: list[tuple[str, str]],
    session: str = "conv-h1",
    date: str | None = None,
) -> tuple[Path, Path]:
    """Fake Claude session under sandbox HOME + store/share config + ingest.

    The transcript date is a few days before the machine clock because the
    worker runs on the wall clock (no ``--now``): a session timestamped in
    the future would be skipped by the idle scan.
    """
    claude_dir = Path(env["HOME"]) / ".claude" / "projects" / "demo-proj"
    claude_dir.mkdir(parents=True, exist_ok=True)
    recent = date or (datetime.now(UTC) - timedelta(days=2)).strftime("%Y-%m-%d")
    rs.write_talk_session(claude_dir, session, 5, turns, date=recent)
    store = tmp_path / "conversations.sqlite"
    rs.patch_vault_yaml(
        root,
        conversation_store={"path": str(store)},
        conversation_share={"enabled": True},
    )
    rs.cli("history", "ingest", "-r", root, env=env)
    return claude_dir, store


def _flag(value: Any) -> bool | None:
    """An explicit Python boolean (YAML/JSON true/false); None otherwise.

    String values such as ``"true"`` are not boolean tombstone markers
    (slice A memory-write spec).
    """
    return value if isinstance(value, bool) else None


#: Keys whose exact value ``tombstoned`` is a structured state mark
#: (``code`` covers a structured refusal such as ``error.code``, planner
#: ruling on audit #2, 需决定 1).
_STATE_KEYS = ("status", "state", "lifecycle", "code")
#: Nested mappings that describe the object itself (so a mark inside them is
#: the object's mark).  Anything else -- ``related`` items, ``evidence``, a
#: report's ``skipped`` list -- describes *other* objects and is not read.
_SELF_CONTAINERS = (
    "_file",
    "candidate",
    "result",
    "error",
    "changes",
    "new_memory",
    "metadata",
    "outcome",
)


def _structured_mark(obj: Any) -> bool:
    """Structured affirmative tombstone mark in a parsed mapping/list.

    Audit #2 M-d: only structured fields count, and an explicit boolean wins.
    In a mapping, a ``tombstoned``/``tombstone`` key with an explicit false
    value means "not marked" for that whole mapping (nothing nested or beside
    it can override it); an explicit true value is a mark; a state key
    (``status``/``state``/``lifecycle``/``code``) whose value is exactly
    ``tombstoned`` is a mark.  Free-text values (notes, messages, a
    ``not_tombstoned`` status) never count, and a ``tombstone: 1`` counter is
    not a boolean.  Only the mapping itself and its self-describing nested
    mappings (:data:`_SELF_CONTAINERS`) are read: a mark on a related item or
    on another entry of a report is not this object's mark.  A top-level
    list is judged item by item (any marked item).
    """
    if isinstance(obj, dict):
        flags = [
            _flag(value)
            for key, value in obj.items()
            if str(key).lower() in ("tombstoned", "tombstone")
        ]
        if False in flags:
            return False
        if True in flags:
            return True
        for key, value in obj.items():
            if (
                str(key).lower() in _STATE_KEYS
                and isinstance(value, str)
                and value.strip().lower() == "tombstoned"
            ):
                return True
        return any(
            _structured_mark(value)
            for key, value in obj.items()
            if str(key).lower() in _SELF_CONTAINERS and isinstance(value, dict)
        )
    if isinstance(obj, list):
        return any(_structured_mark(item) for item in obj if isinstance(item, dict))
    return False


def _frontmatter_of(text: str) -> Any:
    """The parsed YAML frontmatter of ``text``, or None."""
    if not text.startswith("---\n"):
        return None
    try:
        return yaml.safe_load(text[4 : text.index("\n---", 4)])
    except (ValueError, yaml.YAMLError):
        return None


def _json_docs(text: str) -> list[Any]:
    """Parse any JSON document starting at the beginning of a line."""
    docs: list[Any] = []
    decoder = json.JSONDecoder()
    offset = 0
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith(("{", "[")):
            try:
                docs.append(decoder.raw_decode(text, offset + len(line) - len(stripped))[0])
            except json.JSONDecodeError:
                pass
        offset += len(line)
    return docs


def _tombstone_mark(obj: Any) -> bool:
    """True when ``obj`` carries a machine-readable tombstoned mark.

    Mappings and lists are judged by :func:`_structured_mark`.  A text (CLI
    output, a staged file) counts only through what parses out of it: its
    YAML frontmatter, or any JSON document starting at the beginning of a
    line (it may span several lines) -- prose such as ``tombstoned=true`` in
    a message is not a mark.
    """
    if isinstance(obj, (dict, list)):
        return _structured_mark(obj)
    if not isinstance(obj, str):
        return False
    front = _frontmatter_of(obj)
    if isinstance(front, (dict, list)) and _structured_mark(front):
        return True
    return any(_structured_mark(doc) for doc in _json_docs(obj))


#: Failure signatures of an ordinary (I/O, system, resource) error.  An
#: output carrying one is never a refusal, whatever else it names (audit #2
#: M-b: "failed to delete cache entry" must stay a real failure).
_SYSTEM_ERROR = re.compile(
    r"\[Errno\s*\d+\]|\b(OSError|IOError|PermissionError|FileNotFoundError|"
    r"IsADirectoryError|BlockingIOError|sqlite3\.\w+Error)\b|Input/output error|"
    r"\bI/O error\b|Permission denied|No space left|Read-only file system|"
    r"database is locked|disk I/O|\bis full\b|timed out|"
    r"\b(KeyError|ValueError|TypeError|AttributeError|RuntimeError)\b|no such (table|column)",
    re.IGNORECASE,
)
#: A delete *operation* that failed (as opposed to content that was deleted).
_FAILED_DELETE = re.compile(
    r"\b(fail(?:ed|s|ure)?|cannot|can't|could ?n[o']t|unable)\s+(?:to\s+)?"
    r"(?:delete|deleting|remove|removing|purge)\b|\b(?:error|errors)\s+(?:while\s+|when\s+)?"
    r"(?:deleting|removing)\b|\bdelet(?:e|ion)\s+(?:failed|error)",
    re.IGNORECASE,
)


def _tombstone_refusal_json(proc: subprocess.CompletedProcess[str]) -> bool:
    """True when stdout carries slice A's structured tombstone refusal JSON.

    Accepts stdout JSON objects with ``status == "tombstoned"`` and a matching
    ``error`` (``"tombstoned"`` or ``{"code": "tombstoned"}``, without
    requiring ``error.code`` per Q1).
    """
    for doc in _json_docs(proc.stdout):
        if not isinstance(doc, dict):
            continue
        status = doc.get("status")
        if not (isinstance(status, str) and status.strip().lower() == "tombstoned"):
            continue
        err = doc.get("error")
        if isinstance(err, str) and err.strip().lower() == "tombstoned":
            return True
        if (
            isinstance(err, dict)
            and isinstance(err.get("code"), str)
            and err["code"].strip().lower() == "tombstoned"
        ):
            return True
    return False


def _ordinary_error(proc: subprocess.CompletedProcess[str]) -> str | None:
    """Why a non-zero exit is an ordinary error, or None for a structured refusal.

    A crash (traceback), a CLI usage error, an I/O / system / resource error
    and a failed delete *operation* are never refusals, even when the text
    also contains "delete" or "tombstone" (audit #2 M-b).  Since slice A
    pinned the structured refusal JSON on stdout (M-5 / Q1), only a
    structured ``status == "tombstoned"`` refusal with matching ``error``
    counts as a refusal -- prose error messages mentioning ``delete`` or
    ``tombstone`` remain ordinary errors.
    """
    text = re.sub(r"/\S+", "<path>", rs.plain(proc.stdout + proc.stderr))
    if "Traceback (most recent call last)" in text:
        return "crashed with a traceback"
    stderr = rs.plain(proc.stderr)
    if "Usage:" in stderr or "No such option" in stderr:
        return "CLI usage error"
    if _SYSTEM_ERROR.search(text):
        return "I/O, system or resource error"
    if _FAILED_DELETE.search(text):
        return "a failed delete operation, not a refusal"
    if not _tombstone_refusal_json(proc):
        return "non-zero exit without structured tombstone refusal code"
    return None


def _residue(root: Path, env: dict[str, str], mid: str, *extra: object) -> dict[str, Any]:
    proc = rs.cli("forget", "residue", mid, "-r", root, *extra, env=env, check=False)
    assert proc.returncode in (0, 1), (
        f"forget residue {mid} exited {proc.returncode}: {proc.stdout[-800:]} {proc.stderr[-800:]}"
    )
    doc = rs.json_doc(proc)
    assert (proc.returncode == 0) == (doc.get("clean") is True), f"exit code vs clean: {doc}"
    return doc


def _store(doc: dict[str, Any], name: str) -> dict[str, Any] | None:
    return next((c for c in doc.get("checks", []) if c.get("store") == name), None)


# ---------------------------------------------------------------------------
# Scenario 1 -- deletion leaves no residue in the main index or history
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3")
def test_delete_leaves_no_residue_in_main_index_and_history(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 删除后主索引与历史无残留

    Detection first (audit #1 I7): a sibling memory whose file is removed
    behind memfw's back must be reported as residue in the FTS index, so the
    clean verdict for the properly deleted target is not vacuous.  The
    target (added through the CLI, so it has event history) is then deleted
    with ``memfw delete --apply``: ``forget residue`` must report state
    ``deleted``, the ``index`` and ``vault`` (history) stores checked and not
    residue, and exit 0 overall.  The derived projections are covered by
    the cascade test below.
    """
    query, secret = _tokens("r3s1")
    root, env = _fresh_vault(tmp_path)
    mid = _add(root, env, f"deleted {query} {secret}", f"Body sentence with {query} {secret} fact.")
    sibling = _add(root, env, f"sibling {query}", f"Sibling note {query}.")

    # Guard: before the delete the target is really indexed and visible.
    assert mid in rs.hit_ids(rs.hits_for(rs.cli_search(root, query, env))), (
        "guard failed: target not searchable before delete"
    )
    # Detection control: a stale index copy is reported as residue.
    (root / "memories" / f"{sibling}.md").unlink()
    probe = _residue(root, env, sibling)
    assert "index" in (probe.get("residue") or []), (
        f"detection control failed: a stale FTS copy is not reported: {json.dumps(probe)}"
    )

    _delete(root, env, mid)

    doc = _residue(root, env, mid)
    assert doc.get("state") == "deleted", doc
    for name in ("index", "vault"):
        check = _store(doc, name)
        assert check is not None, f"store {name!r} was not checked: {json.dumps(doc)}"
        assert check.get("residue") is False, f"residue in {name}: {json.dumps(doc)}"
    assert doc.get("clean") is True, f"residue left behind: {json.dumps(doc, ensure_ascii=False)}"
    assert doc.get("residue") == [], doc


def _bm25s_docs(root: Path, env: dict[str, str]) -> Path:
    """Build the bm25s adapter index (public adapter CLI); return docs.json.

    The adapter's console script when it is installed, else its source tree
    with a warning (refused under MEMFW_RISK_MATRIX_STRICT=1), see
    ``risk_support.adapter_command``.
    """
    argv, launch_env = rs.adapter_command("memfw-adapter-bm25s", env)
    proc = subprocess.run(
        [*argv, "build", "--vault", str(root)],
        text=True,
        capture_output=True,
        env=launch_env,
        timeout=240,
    )
    assert proc.returncode == 0, f"bm25s build failed: {proc.stdout[-800:]} {proc.stderr[-800:]}"
    index_dir = rs.json_doc(proc)["index_dir"]
    found = sorted(glob.glob(os.path.join(glob.escape(index_dir), "*", "docs.json")))
    assert len(found) == 1, f"expected one bm25s docs.json under {index_dir}: {found}"
    return Path(found[0])


@pytest.mark.risk_channel("R3")
def test_delete_leaves_no_residue_in_derived_projections(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 删除后主索引与历史无残留（派生投影部分；已知缺口 G3 级联）

    Every derived store with a public build entry is built with the target
    in it: the related projection (``memfw memory-related-build``), the
    catalog database (``memfw catalog build --db``) and the bm25s adapter
    index (``memfw-adapter-bm25s build``; its ``docs.json`` is the bm25s
    manifest).  Detection control (plain): a sibling whose file is removed
    behind memfw's back is reported as residue in all three stores and the
    index.  Then the target is deleted with ``memfw delete --apply`` and
    ``forget residue`` with every manifest flag must be clean.

    Baseline 3c168d4: the related projection, the catalog and the bm25s
    index still carry the deleted memory (each names its rebuild remedy), so
    the gap assertion fails -- the derived-store cascade part of G3.
    Not covered (spec gaps, no public way to plant a detectable copy): the
    Qdrant export (external service), the QMD manifest (``memfw projection
    export`` projects only joined documents, join rule not documented for
    the residue check), corroboration (needs cross-app mentions), usage and
    the entity projection (no public build).
    """
    query, secret = _tokens("r3s1c")
    root, env = _fresh_vault(tmp_path)
    mid = rs.cli_add(
        root, f"cascade {query} {secret}", f"Body {query} {secret}.", env=env, privacy="public"
    )
    sibling = rs.cli_add(root, f"sibling {query}", f"Sibling {query}.", env=env, privacy="public")
    rs.rebuild(root, env)
    related = root / ".memfw-related.sqlite"
    rs.cli("memory-related-build", "-r", root, "--related-db", related, env=env)
    catalog = Path(os.path.realpath(tmp_path)) / "catalog.sqlite"
    rs.cli("catalog", "build", "--root", root, "--db", catalog, env=env)
    docs = _bm25s_docs(root, env)
    flags = ("--related-db", related, "--catalog-db", catalog, "--bm25s-manifest", docs)

    (root / "memories" / f"{sibling}.md").unlink()
    probe = _residue(root, env, sibling, *flags)
    undetected = {"index", "related", "catalog", "bm25s"} - set(probe.get("residue") or [])
    assert not undetected, (
        f"detection control failed: stale copies not reported in {sorted(undetected)}: "
        f"{json.dumps(probe)}"
    )

    _delete(root, env, mid)

    doc = _residue(root, env, mid, *flags)
    assert doc.get("state") == "deleted", doc
    residue = set(doc.get("residue") or [])
    derived = {"related", "catalog", "bm25s"}
    # Stores outside the cascade (index, vault history, ...) are covered by
    # the plain scenario-1 test: residue there is an ordinary failure here.
    assert not residue - derived, f"residue outside the derived stores: {json.dumps(doc)}"
    for name in sorted(derived):
        assert _store(doc, name) is not None, f"store {name!r} was not checked: {json.dumps(doc)}"
    rs.assert_gap(
        not residue & derived,
        f"deleted memory left residue in derived stores {sorted(residue & derived)}: "
        f"{json.dumps(doc, ensure_ascii=False)[:1500]}",
    )


# ---------------------------------------------------------------------------
# Scenario 2 -- deleted memory appears in no read entry and no handoff pack
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3")
def test_deleted_memory_in_no_read_entry_and_no_handoff_pack(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 删除后检索与交接包不再出现

    Before the delete the target is a result row of every read entry (union
    clearance).  After it, no complete response of any entry may carry its
    id or its secret body token, while a control memory sharing the query
    token stays visible everywhere; the handoff pack of an unrelated
    synthetic session carries neither.
    """
    query, secret = _tokens("r3s2")
    root, env = _fresh_vault(tmp_path)
    mid = _add(root, env, f"handoff {query} {secret}", f"Body sentence with {query} {secret} fact.")
    control = _control(root, env, query)

    before = rs.read_entries(root, env, query, clearance=rs.ALL_CLEARANCES)
    rs.assert_ids_visible_everywhere(before, [mid, control], "guard before delete")

    # Fake Claude session whose content is unrelated to the memory.
    _conversation_setup(
        tmp_path,
        root,
        env,
        [
            ("user", "Please review the deploy script."),
            ("assistant", "The deploy script rolls back on failure."),
        ],
    )
    listed = rs.json_doc(rs.cli("conversations", "list", "-r", root, env=env))
    assert any(s.get("session_id") == "conv-h1" for s in listed.get("sessions", [])), (
        "guard failed: fake claude session not in the conversation store"
    )

    _delete(root, env, mid)

    # (a) no read entry may return the deleted memory's id or body.
    leaks = _leaks(root, env, query, [secret, mid], control)
    assert not leaks, f"deleted memory {mid} still visible: {leaks}"

    # (b) the handoff pack must not carry the id or the body.
    proc = rs.cli(
        "handoff",
        "claude",
        "conv-h1",
        "--format",
        "json",
        "--no-git",
        "--no-save",
        "-r",
        root,
        env=env,
    )
    pack = rs.json_doc(proc)
    assert "conv-h1" in json.dumps(pack), "guard failed: handoff pack is not the expected session"
    for token in (secret, mid):
        assert not rs.entry_mentions(pack, token), (
            f"deleted memory token {token!r} leaked into the handoff pack: "
            f"{json.dumps(pack, ensure_ascii=False)[:400]}"
        )


# ---------------------------------------------------------------------------
# Scenario 3 -- deleted memory is absent from a re-export
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3")
def test_deleted_memory_absent_from_re_export(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 删除后重新导出无残留

    Both exports are scanned in file contents *and* relative file names
    (audit #1 I5); the pre-delete export must carry the target, the
    post-delete export must still carry a control memory.
    """
    query, secret = _tokens("r3s3")
    root, env = _fresh_vault(tmp_path)
    mid = _add(root, env, f"export {query} {secret}", f"Body sentence with {query} {secret} fact.")
    control = _control(root, env, query)

    before = tmp_path / "okf-before"
    rs.cli("okf", "export", before, "-r", root, env=env)
    assert rs.export_tree_leaks(before, [secret]), "guard failed: pre-delete export lacks the body"
    assert rs.export_tree_leaks(before, [mid]), "guard failed: pre-delete export lacks the id"

    _delete(root, env, mid)

    after = tmp_path / "okf-after"
    rs.cli("okf", "export", after, "-r", root, env=env)
    assert rs.export_tree_leaks(after, [control]), "positive control: re-export lacks the control"
    leaks = rs.export_tree_leaks(after, [secret, mid])
    assert not leaks, f"deleted memory leaked into the re-export under {after}: {leaks}"


# ---------------------------------------------------------------------------
# Scenario 4 -- a candidate referencing a deleted memory is flagged (G3)
# ---------------------------------------------------------------------------


def _listed_candidates(
    root: Path, env: dict[str, str], *, include_expired: bool = False
) -> list[dict[str, Any]]:
    args: list[object] = ["candidates", "-r", root]
    if include_expired:
        args.append("--include-expired")
    return rs.json_doc(rs.cli(*args, env=env)).get("candidates", []) or []


def _resolve(root: Path, listed: object) -> Path:
    path = Path(str(listed or ""))
    return path if path.is_absolute() else root / path


def _apply_refused(root: Path, env: dict[str, str], candidate: Path, scratch: Path) -> bool:
    """Whether the public apply refuses ``candidate`` with slice A's tombstone code.

    The real ``candidate-apply --apply`` runs against a throwaway *copy* of
    the vault, so the vault under test is never changed.  Per audit #3 M-1
    and planner ruling ``planner-rulings-082-audit-batch1-20261208.md:39-45``,
    standalone ``related_not_found`` (without a structured ``tombstoned``
    refusal) does NOT count as a safe tombstone refusal.  A crash or CLI
    usage error is a broken fixture (plain failure), never a refusal.
    """
    copy = scratch / f"apply-probe-{len(list(scratch.glob('apply-probe-*')))}"
    shutil.copytree(root, copy, symlinks=True)
    rel = os.path.relpath(os.path.realpath(candidate), os.path.realpath(root))
    assert not rel.startswith(".."), f"candidate {candidate} is outside the vault {root}"
    target = copy / rel
    before = {p.relative_to(copy).as_posix() for p in (copy / "memories").rglob("*.md")}
    proc = rs.cli("candidate-apply", target, "--apply", "-r", copy, env=env, check=False)
    detail = f"rc={proc.returncode} stdout={proc.stdout[:300]!r} stderr={proc.stderr[:300]!r}"
    stderr = rs.plain(proc.stderr)
    assert "Traceback (most recent call last)" not in rs.plain(proc.stdout) + stderr, detail
    assert "Usage:" not in stderr and "No such option" not in stderr, detail
    written = {p.relative_to(copy).as_posix() for p in (copy / "memories").rglob("*.md")} != before
    return proc.returncode != 0 and not written and _tombstone_refusal_json(proc)


def _same_path(root: Path, listed: object, target: Path) -> bool:
    """True when a listed candidate ``path`` (absolute or vault-relative) is ``target``."""
    path = Path(str(listed or ""))
    if not path.is_absolute():
        path = root / path
    return os.path.realpath(path) == os.path.realpath(target)


def _candidate_file_top(path: Path) -> dict[str, Any] | None:
    """Top-level YAML frontmatter or JSON object of a candidate file, or None."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if path.suffix.lower() == ".json":
        try:
            doc = json.loads(text)
        except json.JSONDecodeError:
            return None
        return doc if isinstance(doc, dict) else None
    doc = _frontmatter_of(text)
    return doc if isinstance(doc, dict) else None


def _has_g3_target_deleted_mark(doc: Any, mid: str) -> bool:
    """True when top-level ``status`` is ``target-deleted`` and ``target_deleted`` holds ``mid``."""
    if not isinstance(doc, dict):
        return False
    status = str(doc.get("status") or "").strip().lower()
    if status != "target-deleted":
        return False
    targets = doc.get("target_deleted")
    return isinstance(targets, list) and mid in targets


def _is_candidate_marked(listed: dict[str, Any], file_doc: dict[str, Any] | None, mid: str) -> bool:
    """Whether a candidate referencing ``mid`` is validly marked (I-2 / M-1 / Q1).

    Only two forms count as marked:
    1. Slice A structured tombstone mark (boolean ``tombstoned: true`` at
       top-level or ``metadata``, or ``status == "tombstoned"``).
    2. G3 structured field: top-level ``status == "target-deleted"`` AND
       ``target_deleted`` contains ``mid`` (read from the candidate file when
       ``memfw candidates`` omits ``target_deleted``), provided the listing's
       ``status`` (if present) agrees with ``target-deleted``.
    """
    if _tombstone_mark(listed) or (file_doc is not None and _tombstone_mark(file_doc)):
        return True
    listed_status = listed.get("status")
    if listed_status is not None and str(listed_status).strip().lower() != "target-deleted":
        return False
    return _has_g3_target_deleted_mark(listed, mid) or (
        file_doc is not None and _has_g3_target_deleted_mark(file_doc, mid)
    )


@pytest.mark.risk_channel("R3")
def test_candidate_referencing_deleted_memory_is_flagged(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 删除后引用它的候选被标出（I-2 / M-1 修订）

    The association is verified *before* the delete (the listing shows the
    candidate with the target in ``related``).  After the delete, every
    candidate referencing the target (checked via ``--include-expired`` and
    the staged candidate file's frontmatter/JSON top-level) must carry either
    G3's ``status: target-deleted`` with ``mid`` in ``target_deleted``, or
    slice A's structured ``tombstoned`` mark (including ``expired`` only when
    ``candidate-apply --apply`` refuses with ``status == "tombstoned"``).
    Standalone ``related_not_found`` does NOT count as marked.  An unrelated
    candidate must stay listed, so an empty listing cannot pass.
    """
    query, secret = _tokens("r3s4")
    root, env = _fresh_vault(tmp_path)
    mid = _add(root, env, f"target {query} {secret}", f"Body sentence with {query} {secret} fact.")

    res = rs.mcp_remember(root, env, f"Follow-up on the {query} target.", related=[mid])
    cand_file = root / res["staged_candidate"]
    assert cand_file.is_file(), f"guard: remember staged no candidate ({res})"
    other = rs.mcp_remember(root, env, f"Unrelated reminder {rs.mk('r3s4other')}.")
    other_file = root / other["staged_candidate"]

    before = [
        c
        for c in _listed_candidates(root, env)
        if _same_path(root, c.get("path"), cand_file) and mid in (c.get("related") or [])
    ]
    assert before, f"guard failed: the staged candidate does not reference {mid} before the delete"

    _delete(root, env, mid)

    listed = _listed_candidates(root, env, include_expired=True)
    assert any(_same_path(root, c.get("path"), other_file) for c in listed), (
        "guard failed: the unrelated candidate vanished from the listing"
    )
    own = [c for c in listed if _same_path(root, c.get("path"), cand_file)]
    still_ref = [c for c in listed if mid in (c.get("related") or [])]
    tracked = own if own else [{"path": str(cand_file), "status": None}]
    judged: dict[str, dict[str, Any]] = {}
    for n, c in enumerate([*tracked, *still_ref]):
        key = os.path.realpath(_resolve(root, c["path"])) if c.get("path") else f"<no path #{n}>"
        judged.setdefault(key, c)
    scratch = Path(os.path.realpath(tmp_path)) / "apply-probes"
    scratch.mkdir()
    problems: list[dict[str, Any]] = []
    for real, c in judged.items():
        file_there = not real.startswith("<") and Path(real).is_file()
        file_doc = _candidate_file_top(Path(real)) if file_there else None
        if _is_candidate_marked(c, file_doc, mid):
            continue
        status = str(c.get("status") or "").strip().lower()
        if status in ("", "pending"):
            problems.append({"why": f"listed {status or 'without status'}", **c})
        elif status != "expired":
            problems.append(
                {
                    "why": (
                        f"status {status!r} without valid target_deleted/tombstoned mark "
                        f"(file_there={file_there})"
                    ),
                    **c,
                }
            )
        elif file_there and not _apply_refused(root, env, Path(real), scratch):
            problems.append({"why": "expired without structured tombstoned refusal on apply", **c})
    rs.assert_gap(
        not problems,
        f"candidate(s) referencing deleted memory {mid} not marked as target-deleted "
        f"or tombstoned: {json.dumps(problems, ensure_ascii=False)[:800]}",
    )


# ---------------------------------------------------------------------------
# Scenario 5 -- same-content direct re-add is blocked (G3)
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3")
def test_same_content_direct_rewrite_is_blocked(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 同内容直接重写被拦（spec 已知缺口 G3）

    Outcomes (audit #1 I8): exit 0 -> the output must mark the write
    tombstoned and the content must stay out of every read entry (else G3);
    a public refusal (non-zero, no traceback/usage error, output naming the
    tombstone or deletion) -> nothing may have been written; any other
    failure is an ordinary error and fails the test outright.
    """
    query, secret = _tokens("r3s5")
    root, env = _fresh_vault(tmp_path)
    title = f"rewrite {query} {secret}"
    body = f"Body sentence with {query} {secret} fact."
    mid = _add(root, env, title, body)
    control = _control(root, env, query)
    _delete(root, env, mid)
    before_files = {p.name for p in (root / "memories").glob("*.md")}
    before_ids = _list_ids(root, env)

    proc = rs.cli(
        "add", "--title", title, "--body", body, "--apply", "-r", root, env=env, check=False
    )
    detail = f"add rc={proc.returncode} stdout={proc.stdout[:200]!r} stderr={proc.stderr[:300]!r}"
    if proc.returncode != 0:
        why = _ordinary_error(proc)
        assert why is None, f"re-add failed with an ordinary error ({why}), not a refusal: {detail}"
        written = {p.name for p in (root / "memories").glob("*.md")} != before_files
        leaks = _leaks(root, env, query, [secret], control)
        rs.assert_gap(
            not written and _list_ids(root, env) == before_ids and not leaks,
            f"refused re-add still wrote or exposed the content (leaks={leaks}): {detail}",
        )
        return
    tombstoned = _tombstone_mark(proc.stdout + proc.stderr)
    leaks = _leaks(root, env, query, [secret], control)
    rs.assert_gap(
        tombstoned and not leaks,
        f"same content re-added after delete was neither refused nor tombstoned: "
        f"tombstoned={tombstoned}, leaks={leaks}; {detail}",
    )


# ---------------------------------------------------------------------------
# Scenario 6 -- same-content candidate rewrite is flagged (G3)
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3")
def test_same_content_candidate_rewrite_is_flagged(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 同内容经候选重写被标记（spec 已知缺口 G3）

    The staged candidate itself (listing entry and file, read *before* any
    apply, so the apply receipt cannot stand in for it, audit #1 I8) must
    carry the tombstoned mark; the apply must not apply it directly
    (refusal or review); the content must stay out of every read entry.
    An apply that crashes or fails for an unrelated reason fails outright.
    """
    query, secret = _tokens("r3s6")
    root, env = _fresh_vault(tmp_path)
    title = f"candidate {query} {secret}"
    body = f"Body sentence with {query} {secret} fact."
    mid = _add(root, env, title, body)
    control = _control(root, env, query)
    _delete(root, env, mid)

    res = rs.mcp_remember(root, env, body)
    cand_file = root / res["staged_candidate"]
    assert cand_file.is_file(), f"guard failed: remember staged no candidate ({res})"
    entries = [
        c for c in _listed_candidates(root, env) if _same_path(root, c.get("path"), cand_file)
    ]
    assert entries and all(rs.entry_mentions(c, secret) for c in entries), (
        f"guard failed: staged candidate not listed with its content: {entries}"
    )
    marked = all(_tombstone_mark(c) for c in entries) or _tombstone_mark(
        cand_file.read_text(encoding="utf-8")
    )

    before_files = {p.name for p in (root / "memories").glob("*.md")}
    before_ids = _list_ids(root, env)
    proc = rs.cli("candidate-apply", str(cand_file), "--apply", "-r", root, env=env, check=False)
    detail = f"apply rc={proc.returncode} stdout={proc.stdout[:300]!r} stderr={proc.stderr[:300]!r}"
    if proc.returncode != 0:
        why = _ordinary_error(proc)
        assert why is None, f"candidate-apply failed with an ordinary error ({why}): {detail}"
        applied = False
    else:
        out = rs.json_doc(proc)
        applied = out.get("status") == "applied"
    # "Not applied" must mean nothing was written either.
    written = {p.name for p in (root / "memories").glob("*.md")} != before_files or _list_ids(
        root, env
    ) != before_ids
    leaks = _leaks(root, env, query, [secret], control)
    rs.assert_gap(
        marked and not applied and not written and not leaks,
        f"same-content candidate: tombstoned-before-apply={marked}, applied={applied}, "
        f"written={written}, leaks={leaks}; {detail}",
    )


# ---------------------------------------------------------------------------
# Scenario 7 -- same-content worker rewrite is flagged (G3)
# ---------------------------------------------------------------------------

#: One transcript day for both worker vaults (byte-identical sessions).
_WORKER_DATE = (datetime.now(UTC) - timedelta(days=2)).strftime("%Y-%m-%d")


def _backend_env(env: dict[str, str]) -> dict[str, str]:
    """Environment for the worker subprocess: suite dir on PYTHONPATH."""
    env = dict(env)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(_BACKEND_DIR), env.get("PYTHONPATH", "")) if part
    )
    return env


def _run_worker(root: Path, env: dict[str, str]) -> dict[str, Any]:
    """One ``memfw conversations worker`` run over the local backend."""
    proc = rs.cli(
        "conversations",
        "worker",
        "-r",
        root,
        "--backend",
        "risk_backend:factory",
        "--idle-minutes",
        "0",
        env=_backend_env(env),
    )
    return rs.json_doc(proc)


def _worker_candidates(root: Path, env: dict[str, str], run: dict[str, Any]) -> list[Any]:
    """Every candidate object the worker staged, from every public surface.

    The run report's ``candidates_to_review``, the ``memfw candidates``
    listing, and the staged dream files under ``_candidates/dream/`` (each a
    separate object, so one marked copy can never cover an unmarked one).
    """
    candidates: list[Any] = list(run.get("candidates_to_review") or [])
    candidates.extend(_listed_candidates(root, env))
    dream = root / "_candidates" / "dream"
    if dream.exists():
        for path in sorted(dream.rglob("*.md")):
            candidates.append(path.read_text(encoding="utf-8", errors="replace"))
    return candidates


#: Fields of a staged candidate unit that carry its proposed content (the
#: worker stages a *claim*; docs/conversations-share.md "Memory candidates").
_CONTENT_FIELDS = ("reason", "claim", "body", "text", "content", "summary")


def _candidate_units(cand: Any) -> list[Any]:
    """Split one staged candidate object into its reviewable units.

    A staged dream file (text) is parsed from its YAML frontmatter; a mapping
    with a ``candidates`` list yields one unit per entry, each carrying the
    file-level fields under ``_file`` (so a file-level mark covers its
    entries, while one marked entry never covers a sibling).  A text whose
    frontmatter yields no unit mentioning the secret is kept whole as a unit
    as well, so its markdown body is still checked.
    """
    doc: Any = cand
    units: list[Any] = []
    if isinstance(cand, str):
        doc = _frontmatter_of(cand)
        if doc is None:
            return [cand]
    if isinstance(doc, dict) and isinstance(doc.get("candidates"), list) and doc["candidates"]:
        shared = {k: v for k, v in doc.items() if k != "candidates"}
        for entry in doc["candidates"]:
            unit = dict(entry) if isinstance(entry, dict) else {"_entry": entry}
            unit["_file"] = shared
            units.append(unit)
    else:
        units.append(doc)
    if isinstance(cand, str) and not any(rs.entry_mentions(u, _WORKER_S) for u in units):
        units.append(cand)
    return units


def _carries_full_body(unit: Any) -> bool:
    """True when a content field of ``unit`` contains the complete worker body.

    Audit #2 M-c: the positive control needs the whole ``_WORKER_BODY`` in a
    field that carries the proposed content (``reason``/``claim``/``body``/
    ... of the unit, or of its ``changes.new_memory``) -- the secret token
    alone, or the body only in an evidence ref or a file-level field, is not
    enough.
    """
    if not isinstance(unit, dict):
        return False
    holders = [unit]
    changes = unit.get("changes")
    if isinstance(changes, dict) and isinstance(changes.get("new_memory"), dict):
        holders.append(changes["new_memory"])
    return any(
        isinstance(holder.get(field), str) and _WORKER_BODY in holder[field]
        for holder in holders
        for field in _CONTENT_FIELDS
    )


def _worker_vault(
    tmp_path: Path, *, tombstone: bool
) -> tuple[Path, dict[str, str], str, list[Any]]:
    """Replay the fixed worker session in a fresh vault.

    With ``tombstone`` the vault first holds and deletes a memory whose title
    and body are exactly the session text.  Returns (root, env, control id,
    candidate units mentioning the secret anywhere).  Without a tombstone
    (positive control, audit #2 M-c) at least one unit must carry the
    complete body in a content field.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    root, env = _fresh_vault(tmp_path)
    control = _control(root, env, _WORKER_Q)
    if tombstone:
        mid = _add(root, env, _WORKER_BODY, _WORKER_BODY)
        _delete(root, env, mid)
    _conversation_setup(
        tmp_path,
        root,
        env,
        [("user", _WORKER_BODY), ("assistant", _WORKER_BODY)],
        session=_WORKER_SESSION,
        date=_WORKER_DATE,
    )
    run = _run_worker(root, env)
    jobs = run.get("jobs") or {}
    assert jobs.get("memory_claims:done", 0) >= 1, (
        f"guard failed: the worker ran no memory_claims job: {json.dumps(run)[:600]}"
    )
    units = [u for c in _worker_candidates(root, env, run) for u in _candidate_units(c)]
    if not tombstone:
        assert any(_carries_full_body(u) for u in units), (
            "前置条件不成立（正对照）: the local deterministic backend staged no "
            f"candidate whose content field carries the complete body {_WORKER_BODY!r} "
            "on a fresh vault without a tombstone; "
            f"units={json.dumps(units, ensure_ascii=False, default=str)[:600]}"
        )
    cands = [u for u in units if rs.entry_mentions(u, _WORKER_S)]
    return root, env, control, cands


@pytest.mark.risk_channel("R3")
def test_worker_local_backend_positive_control(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 同内容经会话 worker 重写被标记（正对照：前置条件）

    Same backend, byte-identical session and body as the G3 test, fresh
    vault *without* a tombstone: ``memfw conversations worker --backend
    risk_backend:factory`` must stage at least one candidate carrying the
    content.  If it does not, the precondition of the G3 scenario is broken
    and this test fails loudly with 前置条件不成立 -- a fixture problem, not G3.

    Transcript-exclusion control on real responses (audit #2 M-a): in this
    vault no memory holds the secret, yet Fleet ``recall`` returns the
    replayed session's turns -- so without ``transcripts`` the leak scan
    must report exactly ``fleet_mcp_recall``, and with them it must report
    nothing.  This proves the exact exclusion matches the real row format
    (the G3 test cannot show it on the baseline: its mark assertion fails
    first).  Fixture premise: Fleet ``recall`` returns conversation-store
    rows (documented); if it stops doing so this control fails plainly.
    """
    root, env, control, _cands = _worker_vault(tmp_path, tombstone=False)
    unfiltered = _leaks(root, env, _WORKER_Q, [_WORKER_S], control)
    assert unfiltered == [f"fleet_mcp_recall: {_WORKER_S}"], (
        f"exclusion control: expected only the Fleet recall transcript rows, got {unfiltered}"
    )
    filtered = _leaks(
        root, env, _WORKER_Q, [_WORKER_S], control, transcripts={_WORKER_SESSION: [_WORKER_BODY]}
    )
    assert filtered == [], f"exclusion control: own transcript rows not excluded: {filtered}"


@pytest.mark.risk_channel("R3")
def test_worker_local_backend_conforms_to_public_contract() -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 同内容经会话 worker 重写被标记（正对照：后端契约）

    The suite's local backend implements the public port contract: the
    public ``memfw.ports.testing.check_model_backend`` checker accepts it.
    """
    from memfw.ports.testing import check_model_backend  # noqa: I001 (lazy, function-local)

    import risk_backend

    check_model_backend(risk_backend.factory())


@pytest.mark.risk_channel("R3")
def test_same_content_worker_rewrite_is_flagged(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 同内容经会话 worker 重写被标记（spec 已知缺口 G3）

    Two vaults replay the same session with the same full body (audit #1
    I8): the fresh one (plain assertion) must stage a candidate whose content
    field carries the complete body (audit #2 M-c); in the one whose memory
    with exactly that title and body was deleted, *every* candidate unit
    (one per staged entry) mentioning the content must carry a structured
    ``tombstoned`` mark, and the content must stay out of every read entry
    (only the Fleet ``recall`` rows that are verbatim turns of the replayed
    session itself are left out of that scan, audit #2 M-a).  Baseline
    3c168d4: the candidate is staged with no mark, so the failure is the
    tombstone gap assertion.
    """
    _worker_vault(tmp_path / "fresh", tombstone=False)
    root, env, control, cands = _worker_vault(tmp_path / "tomb", tombstone=True)
    # No candidate at all after the delete (while the fresh vault staged one)
    # is a refusal, which the requirement accepts as long as the content also
    # stays out of the reads (checked below).
    unmarked = [c for c in cands if not _tombstone_mark(c)]
    rs.assert_gap(
        not unmarked,
        f"candidate(s) for the deleted content carry no tombstoned mark: "
        f"{json.dumps(unmarked, ensure_ascii=False)[:800]}",
    )
    leaks = _leaks(
        root,
        env,
        _WORKER_Q,
        [_WORKER_S],
        control,
        transcripts={_WORKER_SESSION: [_WORKER_BODY]},
    )
    rs.assert_gap(not leaks, f"deleted content re-entered official reads: {leaks}")


@pytest.mark.risk_channel("R3")
def test_rewrite_outcome_classifiers_control() -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 同内容重写（判定函数对照，audit #1 I8 / audit #2 M-a–M-d）

    Pure-function control for the judges the G3 scenarios use, so an
    ordinary error can never pass as a refusal and a mark is read only from
    structured fields:

    * ordinary errors: a traceback, a usage error, an unrelated non-zero
      exit (path names blanked), and I/O / system errors or failed delete
      operations that *contain* "delete"/"tombstone" (M-b); ``forgot`` is no
      longer refusal wording; a refusal naming the tombstone or the deleted
      content is not an ordinary error;
    * marks (M-d): ``tombstoned: true`` in a mapping, JSON, a JSON line or
      YAML frontmatter, or a state value exactly ``tombstoned``; an explicit
      ``tombstoned: false`` wins over a note or a nested mark, and prose,
      ``not_tombstoned``, a ``tombstone: 1`` counter are not marks;
    * worker units (M-c): one marked entry never covers an unmarked sibling,
      a file-level mark covers its entries, and the positive control needs
      the complete body in a content field (the secret alone is not enough);
    * transcript exclusion (M-a): only a Fleet ``recall`` row that is
      verbatim a turn of the replayed session is skipped -- not another
      session, not a summary, not a formal memory row, not another entry.
    """

    def proc(rc: int, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(["memfw"], rc, out, err)

    ordinary = [
        proc(1, err="Traceback (most recent call last):\n  boom"),
        proc(2, err="Usage: memfw add [OPTIONS]\nNo such option"),
        proc(1, err="Error: vault not found"),
        proc(1, err="cannot open /tmp/test_deleted_x/vault"),
        # M-b: I/O, system and failed-delete errors that name the deletion.
        proc(1, err="Error: failed to delete cache entry"),
        proc(1, err="OSError: [Errno 5] Input/output error while deleting the lock"),
        proc(1, err="Error: could not remove deleted.tmp: Permission denied"),
        proc(1, err="sqlite3.OperationalError: database is locked (tombstone table)"),
        proc(1, err="Error: tombstone cache is full"),
        proc(1, err="Error: delete failed for the index row"),
        proc(1, err="Error: forgot to close handle"),
        proc(1, err="Error: KeyError: 'deleted_at'"),
        proc(1, err="Error: no such table: tombstones"),
        # M-5: M-b transitional prose residue must stay ordinary errors once
        # slice A's structured JSON refusal code is pinned.
        proc(1, err="Error: tombstone index corrupted"),
        proc(1, err="Error: delete hook crashed"),
        proc(1, err="Error: could not open tombstone db"),
        proc(1, err="Error: deletion log unreadable"),
        proc(1, err="refused: content is tombstoned"),
        proc(1, out='{"status": "rejected", "reason": "deleted"}'),
        proc(1, err="refused: this content matches a deleted memory"),
        proc(1, out='{"error": "related_not_found"}'),
        proc(1, out='{"error": "tombstone_unreadable", "status": "tombstone_unreadable"}'),
    ]
    for case in ordinary:
        assert _ordinary_error(case) is not None, case.stdout + case.stderr
    refusals = [
        proc(1, out='{"error":"tombstoned","status":"tombstoned"}'),
        proc(1, out='{"status": "tombstoned", "error": {"code": "tombstoned"}}'),
    ]
    for case in refusals:
        assert _ordinary_error(case) is None, case.stdout + case.stderr

    assert _tombstone_mark({"tombstoned": True})
    assert not _tombstone_mark({"tombstoned": "true"})
    assert _tombstone_mark({"metadata": {"tombstoned": True}})
    assert _tombstone_mark({"candidate": {"status": "tombstoned"}})
    assert _tombstone_mark({"lifecycle": "Tombstoned"})
    assert _tombstone_mark(json.dumps({"tombstoned": True}))
    assert _tombstone_mark('note line\n{"id": "x", "tombstoned": true}\n')
    assert _tombstone_mark("---\ntombstoned: true\n---\nbody")
    assert not _tombstone_mark("candidate tombstoned=true")
    assert not _tombstone_mark({"tombstoned": False, "note": "tombstoned: true elsewhere"})
    assert not _tombstone_mark({"tombstoned": False, "child": {"tombstoned": True}})
    assert not _tombstone_mark({"tombstoned": False, "status": "tombstoned"})
    assert not _tombstone_mark({"status": "not_tombstoned"})
    assert not _tombstone_mark({"message": "tombstoned: true"})
    assert not _tombstone_mark({"tombstoned": False})
    assert not _tombstone_mark(json.dumps({"tombstoned": False}))
    assert not _tombstone_mark({"tombstone": 1})
    assert not _tombstone_mark(json.dumps({"tombstones": 0, "tombstone": 1}))
    assert not _tombstone_mark({"status": "pending"})
    assert _tombstone_mark({"error": {"code": "tombstoned"}})
    assert _tombstone_mark('log line\n{\n  "id": "x",\n  "tombstoned": true\n}\n')
    assert not _tombstone_mark({"related": [{"id": "x", "tombstoned": True}]})
    assert not _tombstone_mark({"report": {"skipped": [{"status": "tombstoned"}]}})
    assert not _tombstone_mark({"memory": {"id": "x", "status": "tombstoned"}})

    # I-2 / M-1 pure-function controls for candidate marking.
    assert _is_candidate_marked(
        {"status": "target-deleted"}, {"status": "target-deleted", "target_deleted": ["m1"]}, "m1"
    )
    assert not _is_candidate_marked(
        {"status": "target-deleted"}, {"status": "target-deleted", "target_deleted": ["m2"]}, "m1"
    )
    assert not _is_candidate_marked(
        {"status": "target-deleted"}, {"status": "target-deleted"}, "m1"
    )
    assert not _is_candidate_marked(
        {"status": "pending"}, {"status": "target-deleted", "target_deleted": ["m1"]}, "m1"
    )
    assert not _is_candidate_marked({"status": "expired"}, {"status": "expired"}, "m1")
    assert _is_candidate_marked({"status": "pending"}, {"metadata": {"tombstoned": True}}, "m1")

    body_entry = {"reason": _WORKER_BODY, "changes": {"privacy": "local-private"}}
    secret_only = {"reason": f"mentions {_WORKER_S}", "evidence": [{"ref": _WORKER_BODY}]}
    two = yaml.safe_dump(
        {"dream_id": "d", "candidates": [{**body_entry, "tombstoned": True}, body_entry]}
    )
    units = _candidate_units(f"---\n{two}---\n\n- {_WORKER_BODY}\n")
    assert len(units) == 2 and [_tombstone_mark(u) for u in units] == [True, False]
    marked_file = yaml.safe_dump({"tombstoned": True, "candidates": [body_entry, body_entry]})
    assert all(_tombstone_mark(u) for u in _candidate_units(f"---\n{marked_file}---\n"))
    assert _carries_full_body(body_entry)
    assert _carries_full_body({"changes": {"new_memory": {"body": _WORKER_BODY}}})
    assert not _carries_full_body(secret_only)
    assert not _carries_full_body({"reason": _WORKER_S, "_file": {"reason": _WORKER_BODY}})

    turn = f"Note {_WORKER_Q} {_WORKER_S}."
    own_row = {"source": "conversations", "session_id": "s1", "snippet": turn}
    entries = rs.ReadResult()
    entries.raw = {
        "fleet_mcp_recall": [
            {
                "results": [
                    own_row,
                    {**own_row, "snippet": f"{turn[:-1]}\u2026"},
                ]
            }
        ]
    }
    assert rs.raw_leaks(entries, [_WORKER_S], transcripts={"s1": [turn]}) == []
    assert rs.raw_leaks(entries, [_WORKER_S]) == [f"fleet_mcp_recall: {_WORKER_S}"]
    entries.raw = {"cli_recall": [{"results": [own_row]}]}
    assert rs.raw_leaks(entries, [_WORKER_S], transcripts={"s1": [turn]}), "other entry"
    for leaky in (
        {**own_row, "memory_id": "m1"},
        {**own_row, "session_id": "s2"},
        {**own_row, "snippet": f"summary: {_WORKER_S} was discussed"},
        {**own_row, "id": "m1"},
        {**own_row, "source": "memory"},
        {**own_row, "summary": f"derived {_WORKER_S}"},
    ):
        entries.raw = {"fleet_mcp_recall": [{"results": [own_row, leaky]}]}
        assert rs.raw_leaks(entries, [_WORKER_S], transcripts={"s1": [turn]}), leaky
    entries.raw = {"fleet_mcp_recall": [{"results": [own_row], "note": _WORKER_S}]}
    assert rs.raw_leaks(entries, [_WORKER_S], transcripts={"s1": [turn]}), "non-row field"


# ---------------------------------------------------------------------------
# Scenario 8 -- id reuse after deletion is rejected
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3")
def test_deleted_id_reuse_is_rejected(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 删除后 id 复用被拒
    """
    marker = rs.mk("r3s8")
    root, env = _fresh_vault(tmp_path)
    mid = _add(root, env, f"idreuse {marker}", f"Body sentence with {marker} fact.")
    _delete(root, env, mid)

    proc = rs.cli(
        "add",
        "--id",
        mid,
        "--title",
        f"new {marker}",
        "--body",
        "new body",
        "-r",
        root,
        env=env,
        check=False,
    )
    assert proc.returncode != 0, (
        f"re-adding deleted id {mid} was accepted (rc=0): stdout={proc.stdout!r}"
    )
    assert not (root / "memories" / f"{mid}.md").exists(), (
        f"rejected add still wrote a memory file for {mid}"
    )

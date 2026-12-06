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
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import risk_support as rs
import yaml

#: xfail reasons, verbatim per the acceptance brief.
G3_CASCADE = "known gap G3; closed by <后续 change，待定>"
G3_LINEAGE = "known gap G3; closed by fix-privacy-fail-closed-and-lineage"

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
    root: Path, env: dict[str, str], query: str, tokens: list[str], control_id: str
) -> list[str]:
    """Read entries whose complete response carries a private token.

    Union clearance; the control must be a result row of every entry, so an
    empty sweep cannot pass.  Conversation rows of Fleet ``recall`` (the
    synthetic sessions some tests configure; transcript records, not formal
    memory) are not scanned.
    """
    entries = rs.read_entries(root, env, query, clearance=rs.ALL_CLEARANCES)
    rs.assert_ids_visible_everywhere(entries, [control_id], "control memory")
    return rs.raw_leaks(entries, tokens, skip_conversation_rows=True)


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


_TRUE_STRINGS = ("true", "yes")
#: A serialised ``tombstoned: true`` in YAML, JSON (``"tombstoned": true``),
#: Python repr or prose -- quotes around key and value allowed (audit #1 I8).
#: Only the boolean-named key ``tombstoned`` counts (a ``tombstone: 1``
#: counter is not a mark).
_TOMBSTONE_TEXT = re.compile(
    r"""["']?\btombstoned["']?\s*[:=]\s*["']?(true|yes)\b""", re.IGNORECASE
)


def _tombstone_mark(obj: Any) -> bool:
    """True when ``obj`` carries a machine-readable tombstoned mark.

    Recognised marks: a key named ``tombstoned`` with a true value (boolean
    or "true"/"yes"), or ``tombstone`` with boolean ``True``; a ``status``
    whose string value contains ``tombston`` (case-insensitive; the
    vocabulary is not pinned by the spec, G3's closing change defines it);
    in text, a YAML frontmatter that parses to such a mapping, or a
    serialised ``tombstoned: true`` fragment in YAML/JSON form.
    A ``tombstoned: false`` field is not a mark.
    """
    if isinstance(obj, dict):
        for key, value in obj.items():
            lowered = str(key).lower()
            if lowered == "tombstone" and value is True:
                return True
            if lowered == "tombstoned" and (
                value is True or (isinstance(value, str) and value.strip().lower() in _TRUE_STRINGS)
            ):
                return True
            if (
                str(key).lower() == "status"
                and isinstance(value, str)
                and "tombston" in value.lower()
            ):
                return True
            if _tombstone_mark(value):
                return True
        return False
    if isinstance(obj, list):
        return any(_tombstone_mark(item) for item in obj)
    if isinstance(obj, str):
        if obj.startswith("---\n"):
            try:
                front = yaml.safe_load(obj[4 : obj.index("\n---", 4)])
            except (ValueError, yaml.YAMLError):
                front = None
            if isinstance(front, (dict, list)) and _tombstone_mark(front):
                return True
        if _TOMBSTONE_TEXT.search(obj):
            return True
        stripped = obj.strip()
        if stripped.startswith(("{", "[")):
            try:
                return _tombstone_mark(json.loads(stripped))
            except json.JSONDecodeError:
                return False
    return False


def _ordinary_error(proc: subprocess.CompletedProcess[str]) -> str | None:
    """Why a non-zero exit is an ordinary error, or None for a refusal.

    A crash (traceback) or a CLI usage error is never a refusal; nor is a
    non-zero exit whose output names neither a tombstone nor the deletion
    (audit #1 I8: an unrelated failure must not pass as "rejected").  Paths
    are blanked first so a directory name can never supply the wording.
    """
    text = re.sub(r"/\S+", "<path>", proc.stdout + proc.stderr)
    if "Traceback (most recent call last)" in text:
        return "crashed with a traceback"
    if "Usage:" in proc.stderr or "No such option" in proc.stderr:
        return "CLI usage error"
    if not re.search(r"tombston|delet|forgot", text, re.IGNORECASE):
        return "non-zero exit that names neither a tombstone nor the deletion"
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
    """Build the bm25s adapter index (public adapter CLI); return docs.json."""
    proc = subprocess.run(
        [str(rs.BIN.with_name("memfw-adapter-bm25s")), "build", "--vault", str(root)],
        text=True,
        capture_output=True,
        env=env,
        timeout=240,
    )
    assert proc.returncode == 0, f"bm25s build failed: {proc.stdout[-800:]} {proc.stderr[-800:]}"
    index_dir = rs.json_doc(proc)["index_dir"]
    found = sorted(glob.glob(os.path.join(glob.escape(index_dir), "*", "docs.json")))
    assert len(found) == 1, f"expected one bm25s docs.json under {index_dir}: {found}"
    return Path(found[0])


@pytest.mark.xfail(strict=True, raises=rs.GapAssertionError, reason=G3_CASCADE)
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


def _listed_candidates(root: Path, env: dict[str, str]) -> list[dict[str, Any]]:
    return rs.json_doc(rs.cli("candidates", "-r", root, env=env)).get("candidates", []) or []


def _same_path(root: Path, listed: object, target: Path) -> bool:
    """True when a listed candidate ``path`` (absolute or vault-relative) is ``target``."""
    path = Path(str(listed or ""))
    if not path.is_absolute():
        path = root / path
    return os.path.realpath(path) == os.path.realpath(target)


@pytest.mark.xfail(strict=True, raises=rs.GapAssertionError, reason=G3_CASCADE)
@pytest.mark.risk_channel("R3")
def test_candidate_referencing_deleted_memory_is_flagged(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 删除后引用它的候选被标出（级联部分，spec 已知缺口 G3）

    The association is verified *before* the delete (the listing shows the
    candidate with the target in ``related``).  After the delete, every
    candidate still referencing the target must be not directly apply-able
    (status other than pending) or carry a machine-readable tombstoned mark;
    a legitimately removed candidate satisfies the scenario (audit #1 I8).
    An unrelated candidate must stay listed, so an empty listing cannot pass.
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

    listed = _listed_candidates(root, env)
    assert any(_same_path(root, c.get("path"), other_file) for c in listed), (
        "guard failed: the unrelated candidate vanished from the listing"
    )
    # The candidate is tracked by its staged file, not by ``related`` (an
    # implementation that only drops the deleted id from ``related`` must not
    # pass): it is legitimately removed only when its file is gone and it is
    # no longer listed; otherwise it -- and every other listed candidate
    # still referencing the target -- must be not pending or marked.
    own = [c for c in listed if _same_path(root, c.get("path"), cand_file)]
    removed = not own and not cand_file.exists()
    still_ref = [c for c in listed if mid in (c.get("related") or [])]
    tracked = own if own else ([] if removed else [{"path": str(cand_file), "status": "pending"}])
    problems = [
        c
        for c in [*tracked, *still_ref]
        if c.get("status") in (None, "pending") and not _tombstone_mark(c)
    ]
    rs.assert_gap(
        not problems,
        f"candidate(s) referencing deleted memory {mid} still listed as directly "
        f"apply-able with no machine-readable tombstoned mark (removed={removed}): "
        f"{json.dumps(problems, ensure_ascii=False)[:800]}",
    )


# ---------------------------------------------------------------------------
# Scenario 5 -- same-content direct re-add is blocked (G3)
# ---------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, raises=rs.GapAssertionError, reason=G3_LINEAGE)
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


@pytest.mark.xfail(strict=True, raises=rs.GapAssertionError, reason=G3_LINEAGE)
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


def _worker_vault(
    tmp_path: Path, *, tombstone: bool
) -> tuple[Path, dict[str, str], str, list[Any]]:
    """Replay the fixed worker session in a fresh vault.

    With ``tombstone`` the vault first holds and deletes a memory whose title
    and body are exactly the session text.  Returns (root, env, control id,
    candidates carrying the secret).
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
    cands = [c for c in _worker_candidates(root, env, run) if rs.entry_mentions(c, _WORKER_S)]
    assert cands or tombstone, (
        "前置条件不成立（正对照）: the local deterministic backend staged no "
        "candidate carrying the conversation content on a fresh vault without "
        f"a tombstone; run={json.dumps(run, ensure_ascii=False)[:600]}"
    )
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
    """
    _worker_vault(tmp_path, tombstone=False)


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


@pytest.mark.xfail(strict=True, raises=rs.GapAssertionError, reason=G3_LINEAGE)
@pytest.mark.risk_channel("R3")
def test_same_content_worker_rewrite_is_flagged(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 同内容经会话 worker 重写被标记（spec 已知缺口 G3）

    Two vaults replay the same session with the same full body (audit #1
    I8): the fresh one (plain assertion) must stage a candidate carrying the
    content; in the one whose memory with exactly that title and body was
    deleted, *every* candidate carrying the content must carry a
    machine-readable ``tombstoned`` mark, and the content must stay out of
    every read entry.  Baseline 3c168d4: the candidate is staged with no
    mark, so the failure is the tombstone gap assertion.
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
    leaks = _leaks(root, env, _WORKER_Q, [_WORKER_S], control)
    rs.assert_gap(not leaks, f"deleted content re-entered official reads: {leaks}")


@pytest.mark.risk_channel("R3")
def test_rewrite_outcome_classifiers_control() -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 同内容重写（判定函数对照，audit #1 I8）

    Pure-function control for the two classifiers the G3 rewrite scenarios
    use, so an ordinary error can never pass as a refusal and a serialised
    mark is never missed: a traceback, a usage error and an unrelated
    non-zero exit (path names blanked) are ordinary errors; a refusal naming
    the tombstone is not.  ``tombstoned: true`` in a mapping, JSON, YAML
    frontmatter or prose is a mark; ``tombstoned: false``, a ``tombstone: 1``
    counter and a status without the word are not.
    """

    def proc(rc: int, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(["memfw"], rc, out, err)

    assert _ordinary_error(proc(1, err="Traceback (most recent call last):\n  boom")) is not None
    assert _ordinary_error(proc(2, err="Usage: memfw add [OPTIONS]\nNo such option")) is not None
    assert _ordinary_error(proc(1, err="Error: vault not found")) is not None
    assert _ordinary_error(proc(1, err="cannot open /tmp/test_deleted_x/vault")) is not None
    assert _ordinary_error(proc(1, err="refused: content is tombstoned")) is None
    assert _ordinary_error(proc(1, out='{"status": "rejected", "reason": "deleted"}')) is None

    assert _tombstone_mark({"tombstoned": True})
    assert _tombstone_mark({"candidate": {"status": "tombstoned"}})
    assert _tombstone_mark(json.dumps({"tombstoned": True}))
    assert _tombstone_mark("---\ntombstoned: true\n---\nbody")
    assert _tombstone_mark("candidate tombstoned=true")
    assert not _tombstone_mark({"tombstoned": False})
    assert not _tombstone_mark(json.dumps({"tombstoned": False}))
    assert not _tombstone_mark({"tombstone": 1})
    assert not _tombstone_mark(json.dumps({"tombstones": 0, "tombstone": 1}))
    assert not _tombstone_mark({"status": "pending"})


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

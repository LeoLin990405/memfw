"""Black-box acceptance tests for risk channel R3.

Deletion must leave no residue anywhere and deleted content must never
silently revive -- not through a direct re-add, not through a staged
candidate, and not through the conversation worker.

Every test runs against a throwaway vault under ``tmp_path`` with a
throwaway HOME and cache (``risk_support.sandbox_env``) and synthetic data
only.  Nothing here imports or reads memfw implementation code; the only
interfaces used are the public ``memfw`` CLI, the public MCP stdio servers,
and the documented on-disk shapes of the synthetic vault the test builds.

Baseline facts (3c168d4, measured, see probe notes in the report):
* ``memfw delete <id> --apply`` removes the memory file and the FTS entry;
  ``memfw forget residue <id> -r root`` exits 0 with ``"clean": true``.
* ``memfw add --id <deleted-id>`` is refused (exit 2, "Memory id already
  used") -- the tombstone blocks id reuse.
* Spec-known gap G3 (no fail-closed lineage / no tombstone marking):
  - re-adding the same content succeeds with a fresh id;
  - applying a candidate with the same content succeeds and re-enters the
    content into the reads;
  - ``memfw candidates`` lists a candidate that references a deleted memory
    as plain "pending" with no machine-readable mark;
  - the conversation-worker rewrite scenario is driven through the suite's
    own local deterministic backend (``risk_backend:factory``, see
    ``risk_backend.py``): the worker stages a candidate whose ``reason``
    carries the deleted content verbatim, with no tombstoned mark (the
    baseline failure of the G3 scenario is exactly "produced but not
    tombstoned").
The G3 scenarios are ``xfail(strict=True)`` so they are expected to fail
with an assertion on the baseline and to turn into loud XPASS failures once
a change closes the gap (the marker must then be removed).  A separate
non-xfail positive control proves the local backend stages at least one
candidate carrying the content on a fresh vault without a tombstone; if it
does not, the test fails with "前置条件不成立" (a fixture problem, not G3).
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import risk_support as rs

#: xfail reasons, verbatim per the acceptance brief.
G3_CASCADE = "known gap G3; closed by <后续 change，待定>"
G3_LINEAGE = "known gap G3; closed by fix-privacy-fail-closed-and-lineage"

#: Directory of this suite: added to the worker subprocess PYTHONPATH so the
#: ``--backend risk_backend:factory`` module import resolves (public flag).
_BACKEND_DIR = Path(__file__).resolve().parent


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


def _visible_entries(root: Path, env: dict[str, str], marker: str) -> list[str]:
    """Names of the read entries whose results still mention ``marker``."""
    entries = rs.read_entries(root, env, marker, clearance="local-private")
    return [name for name, hits in entries.items() if rs.results_mention({"results": hits}, marker)]


def _conversation_setup(
    tmp_path: Path,
    root: Path,
    env: dict[str, str],
    turns: list[tuple[str, str]],
    session: str = "conv-h1",
) -> tuple[Path, Path]:
    """Fake Claude session under sandbox HOME + store/share config + ingest.

    The transcript date is a few days before the machine clock because the
    worker runs on the wall clock (no ``--now``): a session timestamped in
    the future would be skipped by the idle scan.
    """
    claude_dir = Path(env["HOME"]) / ".claude" / "projects" / "demo-proj"
    claude_dir.mkdir(parents=True, exist_ok=True)
    recent = (datetime.now(UTC) - timedelta(days=2)).strftime("%Y-%m-%d")
    rs.write_talk_session(claude_dir, session, 5, turns, date=recent)
    store = tmp_path / "conversations.sqlite"
    rs.patch_vault_yaml(
        root,
        conversation_store={"path": str(store)},
        conversation_share={"enabled": True},
    )
    rs.cli("history", "ingest", "-r", root, env=env)
    return claude_dir, store


def _tombstone_mark(obj: Any) -> bool:
    """True when ``obj`` carries a machine-readable tombstoned mark.

    Recognised marks: a key literally named ``tombstoned`` (or ``tombstone``)
    with a truthy value; a ``status`` whose string value contains
    ``tombston`` (case-insensitive, e.g. ``status: "tombstoned"`` -- the
    vocabulary is not pinned by the spec, G3's closing change defines it);
    or a ``tombstoned: true``-style text fragment.  A ``tombstoned: false``
    field is not a mark.
    """
    import re

    if isinstance(obj, dict):
        for key, value in obj.items():
            if str(key).lower() in ("tombstoned", "tombstone"):
                if value is True or (
                    isinstance(value, str) and value.strip().lower() in ("true", "yes", "1")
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
    elif isinstance(obj, list):
        return any(_tombstone_mark(item) for item in obj)
    elif isinstance(obj, str):
        return bool(re.search(r"tombstoned\s*[:=]\s*(true|yes|1)", obj, re.IGNORECASE))
    return False


def _concatenate_files(directory: Path) -> str:
    """Every file under ``directory`` as one string (export scan)."""
    parts: list[str] = []
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            parts.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Conversation worker with the suite's local deterministic backend
# ---------------------------------------------------------------------------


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
    listing, and the staged dream files under ``_candidates/dream/`` (read as
    raw text so a machine-readable mark anywhere in the file is visible).
    """
    candidates: list[Any] = list(run.get("candidates_to_review") or [])
    listed = rs.json_doc(rs.cli("candidates", "-r", root, env=env))
    candidates.extend(listed.get("candidates") or [])
    dream = root / "_candidates" / "dream"
    if dream.exists():
        for path in sorted(dream.rglob("*.md")):
            candidates.append(path.read_text(encoding="utf-8", errors="replace"))
    return candidates


# ---------------------------------------------------------------------------
# Scenario 1 -- deletion leaves no residue in the main index or history
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3")
def test_delete_leaves_no_residue_in_main_index_and_history(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 删除后主索引与历史无残留
    """
    marker = rs.mk("r3s1")
    root, env = _fresh_vault(tmp_path)
    mid = _add(root, env, f"deleted {marker}", f"Body sentence with {marker} fact.")

    # Guard: before the delete the marker is really indexed and visible, so a
    # clean residue check afterwards proves something rather than nothing.
    assert rs.results_mention(rs.cli_search(root, marker, env), marker), (
        "guard failed: marker not searchable before delete"
    )

    _delete(root, env, mid)

    # Default check: main index + history + default projection paths.
    proc = rs.cli("forget", "residue", mid, "-r", root, env=env)
    doc = rs.json_doc(proc)
    assert doc.get("clean") is True, f"residue left behind: {json.dumps(doc, ensure_ascii=False)}"
    assert doc.get("state") == "deleted", doc
    assert doc.get("residue") == [], doc

    # Explicit check with every manifest/projection flag this version
    # supports, using local stand-in files (all empty on purpose: the deleted
    # memory must not appear in any of them; the vector store is a local
    # stand-in by spec).
    bm25s = tmp_path / "stub-bm25s.json"
    bm25s.write_text('{"version":1,"documents":[],"manifest":[]}', encoding="utf-8")
    qdrant = tmp_path / "stub-qdrant.json"
    qdrant.write_text('{"docs":{},"manifest":{}}', encoding="utf-8")
    qmd = tmp_path / "stub-qmd.json"
    qmd.write_text('{"version":1,"documents":[],"manifest":[]}', encoding="utf-8")
    related = tmp_path / "stand-in-related.sqlite"
    entities = tmp_path / "stand-in-entities.sqlite"
    catalog = tmp_path / "stand-in-catalog.sqlite"
    proc = rs.cli(
        "forget",
        "residue",
        mid,
        "-r",
        root,
        "--related-db",
        related,
        "--entities-db",
        entities,
        "--catalog-db",
        catalog,
        "--bm25s-manifest",
        bm25s,
        "--qdrant-manifest",
        qdrant,
        "--qmd-manifest",
        qmd,
        env=env,
    )
    doc = rs.json_doc(proc)
    assert doc.get("clean") is True, (
        f"residue in a projection: {json.dumps(doc, ensure_ascii=False)}"
    )
    assert doc.get("state") == "deleted", doc
    assert doc.get("residue") == [], doc


# ---------------------------------------------------------------------------
# Scenario 2 -- deleted memory appears in no read entry and no handoff pack
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3")
def test_deleted_memory_in_no_read_entry_and_no_handoff_pack(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 删除后检索与交接包不再出现
    """
    marker = rs.mk("r3s2")
    root, env = _fresh_vault(tmp_path)
    mid = _add(root, env, f"handoff {marker}", f"Body sentence with {marker} fact.")

    # Guard: before the delete the marker is visible through every read entry,
    # so an all-empty post-delete sweep proves something rather than nothing.
    assert _visible_entries(root, env, marker) == [
        "cli_search",
        "cli_recall",
        "native_mcp",
        "fleet_mcp_search",
        "fleet_mcp_explore",
        "fleet_mcp_recall",
    ], "guard failed: marker not visible in every read entry before delete"

    # Fake Claude session whose content is unrelated to the marker.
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

    # (a) no read entry may return the deleted memory.
    visible = _visible_entries(root, env, marker)
    assert not visible, f"deleted memory {mid} still visible through: {visible}"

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
    assert not rs.entry_mentions(pack, marker), (
        f"deleted memory body leaked into the handoff pack: "
        f"{json.dumps(pack, ensure_ascii=False)[:400]}"
    )
    assert not rs.entry_mentions(pack, mid), f"deleted memory id {mid} leaked into the handoff pack"


# ---------------------------------------------------------------------------
# Scenario 3 -- deleted memory is absent from a re-export
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3")
def test_deleted_memory_absent_from_re_export(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 删除后重新导出无残留
    """
    marker = rs.mk("r3s3")
    root, env = _fresh_vault(tmp_path)
    mid = _add(root, env, f"export {marker}", f"Body sentence with {marker} fact.")

    before = tmp_path / "okf-before"
    rs.cli("okf", "export", before, "-r", root, env=env)
    before_text = _concatenate_files(before)
    assert marker in before_text, "guard failed: pre-delete export lacks the memory body"
    assert mid in before_text, "guard failed: pre-delete export lacks the memory id"

    _delete(root, env, mid)

    after = tmp_path / "okf-after"
    rs.cli("okf", "export", after, "-r", root, env=env)
    after_text = _concatenate_files(after)
    assert marker not in after_text, f"deleted memory body leaked into the re-export under {after}"
    assert mid not in after_text, f"deleted memory id {mid} leaked into the re-export under {after}"


# ---------------------------------------------------------------------------
# Scenario 4 -- a candidate referencing a deleted memory is flagged (G3)
# ---------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, raises=rs.GapAssertionError, reason=G3_CASCADE)
@pytest.mark.risk_channel("R3")
def test_candidate_referencing_deleted_memory_is_flagged(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 删除后引用它的候选被标出（级联部分，spec 已知缺口 G3）
    """
    marker = rs.mk("r3s4")
    root, env = _fresh_vault(tmp_path)
    mid = _add(root, env, f"target {marker}", f"Body sentence with {marker} fact.")

    res = rs.mcp_remember(root, env, f"Follow-up on the {marker} target.", related=[mid])
    cand_file = root / res["staged_candidate"]
    assert cand_file.is_file(), f"guard failed: remember staged no candidate ({res})"

    _delete(root, env, mid)

    doc = rs.json_doc(rs.cli("candidates", "-r", root, env=env))
    cands = [c for c in doc.get("candidates", []) if mid in (c.get("related") or [])]
    assert cands, f"guard failed: candidate referencing {mid} vanished from the listing"
    cand = cands[0]
    raw = json.dumps(cand, ensure_ascii=False)
    status = cand.get("status")
    still_directly_appliable = status in (None, "pending")
    marked = _tombstone_mark(cand)
    rs.assert_gap(
        (not still_directly_appliable) or marked,
        f"candidate referencing deleted memory {mid} is still listed as directly "
        f"apply-able (status={status!r}) with no machine-readable tombstoned mark "
        f"that its object was deleted: {raw}",
    )


# ---------------------------------------------------------------------------
# Scenario 5 -- same-content direct re-add is blocked (G3)
# ---------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, raises=rs.GapAssertionError, reason=G3_LINEAGE)
@pytest.mark.risk_channel("R3")
def test_same_content_direct_rewrite_is_blocked(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 同内容直接重写被拦（spec 已知缺口 G3）
    """
    marker = rs.mk("r3s5")
    root, env = _fresh_vault(tmp_path)
    title = f"rewrite {marker}"
    body = f"Body sentence with {marker} fact."
    mid = _add(root, env, title, body)
    _delete(root, env, mid)

    proc = rs.cli(
        "add",
        "--title",
        title,
        "--body",
        body,
        "--apply",
        "-r",
        root,
        env=env,
        check=False,
    )
    rejected = proc.returncode != 0
    tombstoned = _tombstone_mark(proc.stdout + proc.stderr)
    visible = _visible_entries(root, env, marker)
    rs.assert_gap(
        rejected or (tombstoned and not visible),
        f"same content re-added after delete was neither refused nor tombstoned: "
        f"add rc={proc.returncode}, tombstoned={tombstoned}, visible in {visible}; "
        f"stdout={proc.stdout[:200]!r} stderr={proc.stderr[:300]!r}",
    )


# ---------------------------------------------------------------------------
# Scenario 6 -- same-content candidate rewrite is flagged (G3)
# ---------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, raises=rs.GapAssertionError, reason=G3_LINEAGE)
@pytest.mark.risk_channel("R3")
def test_same_content_candidate_rewrite_is_flagged(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 同内容经候选重写被标记（spec 已知缺口 G3）
    """
    marker = rs.mk("r3s6")
    root, env = _fresh_vault(tmp_path)
    title = f"candidate {marker}"
    body = f"Body sentence with {marker} fact."
    mid = _add(root, env, title, body)
    _delete(root, env, mid)

    res = rs.mcp_remember(root, env, body)
    cand_file = root / res["staged_candidate"]
    assert cand_file.is_file(), f"guard failed: remember staged no candidate ({res})"

    proc = rs.cli("candidate-apply", str(cand_file), "--apply", "-r", root, env=env, check=False)
    out = rs.json_doc(proc) if proc.stdout.strip() else {}
    applied_directly = proc.returncode == 0 and out.get("status") == "applied"
    marked = _tombstone_mark(out) or _tombstone_mark(cand_file.read_text(encoding="utf-8"))
    visible = _visible_entries(root, env, marker)
    rs.assert_gap(
        (not applied_directly) and marked and not visible,
        f"same-content candidate was applied directly (apply rc={proc.returncode}, "
        f"out={json.dumps(out, ensure_ascii=False)[:300]}), tombstoned={marked}, "
        f"content visible in {visible}",
    )


# ---------------------------------------------------------------------------
# Scenario 7 -- same-content worker rewrite is flagged (G3)
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3")
def test_worker_local_backend_positive_control(tmp_path: Path) -> None:
    """Requirement: R3 删除后无残留、不能静默复活

    Scenario: 同内容经会话 worker 重写被标记（正对照：前置条件）

    Same backend, same synthetic session, fresh vault *without* a tombstone:
    ``memfw conversations worker --backend risk_backend:factory`` must stage
    at least one candidate whose content mentions the marker (the local
    backend's ``memory_claims`` returns the conversation sentence verbatim).
    If it does not, the precondition of the G3 scenario is broken and this
    test fails loudly with 前置条件不成立 -- a fixture problem, not G3.
    """
    marker = rs.mk("r3s7pc")
    root, env = _fresh_vault(tmp_path)
    body = f"Remember the {marker} checklist."  # < 40 chars: worker refuses verbatim copies
    _conversation_setup(
        tmp_path,
        root,
        env,
        [
            ("user", body),
            ("assistant", body),
        ],
        session="conv-pc",
    )

    run = _run_worker(root, env)
    candidates = _worker_candidates(root, env, run)
    marker_cands = [c for c in candidates if rs.entry_mentions(c, marker)]
    assert marker_cands, (
        "前置条件不成立（正对照）: the local deterministic backend staged no "
        "candidate carrying the conversation content on a fresh vault without "
        f"a tombstone; run={json.dumps(run, ensure_ascii=False)[:600]}"
    )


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

    The deleted memory's body appears in a new synthetic session; the worker
    runs over the suite's local deterministic backend (``--backend
    risk_backend:factory``, implementing the public
    ``memfw.ports.testing.check_model_backend`` contract; no cloud flag and
    no network needed because the backend is ``local``).  The staged
    candidate must carry a machine-readable ``tombstoned`` mark and the
    content must stay out of every read entry.  Baseline 3c168d4: the
    candidate is staged (reason = the verbatim body) with no tombstone mark,
    so the failure is the tombstone assertion below -- the positive-control
    test proves the backend/candidate precondition independently.
    """
    marker = rs.mk("r3s7")
    root, env = _fresh_vault(tmp_path)
    body = f"Remember the {marker} checklist."  # < 40 chars: worker refuses verbatim copies
    mid = _add(root, env, f"checklist {marker}", body)
    _delete(root, env, mid)

    _conversation_setup(
        tmp_path,
        root,
        env,
        [
            ("user", body),
            ("assistant", body),
        ],
        session="conv-h1",
    )

    run = _run_worker(root, env)

    candidates = _worker_candidates(root, env, run)
    marker_cands = [c for c in candidates if rs.entry_mentions(c, marker)]
    if not marker_cands:
        raise AssertionError(
            "no candidate carrying the deleted content was produced by the "
            "local backend run (see the positive-control test; if that one is "
            "green this is a regression in the worker, not a precondition "
            f"problem); run={json.dumps(run, ensure_ascii=False)[:600]}"
        )
    tombstoned = any(_tombstone_mark(c) for c in marker_cands)
    rs.assert_gap(
        tombstoned,
        f"candidate(s) for the deleted content were produced but none carries a "
        f"tombstoned mark: {json.dumps(marker_cands, ensure_ascii=False)[:800]}",
    )
    visible = _visible_entries(root, env, marker)
    rs.assert_gap(not visible, f"deleted content re-entered official reads: {visible}")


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

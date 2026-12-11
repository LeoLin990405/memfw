"""r23 N1: closing reaches the same catalog delete-marker verdict as search / summary.

minimax T6 r22 N1: under one FTS catalog admission context (``MEMFW_CATALOG_ADMIT_FTS=1``
plus ``MEMFW_CATALOG_DB``), ``memfw search`` and ``memfw eval context-usage`` both
treat a memory that the catalog marks as deleted as invisible, while closing
still listed its id in ``cited_ids``. Planner ruling (reading 2): the output-time
visibility re-check shares the one read-only verdict, catalog delete markers
included; an excluded id never appears in ``cited_ids`` / ``evidence``. With
catalog admission off nothing changes.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from memfw_catalog.registration import record_projection
from memfw_catalog.store import create_schema
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.context.writeback import (
    WRITEBACK_GENERATORS,
    FreeWritebackGenerator,
    WritebackContext,
)
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.runtime import build_runtime

WORD = "zqxnoneword"
CLEARANCE = frozenset({"public", "shared"})


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "xdg").mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    for var in (
        "MEMFW_MCP_CLEARANCE",
        "MEMFW_ALLOWED_SOURCES",
        "MEMFW_TENANT",
        "MEMFW_APP",
        "MEMFW_CATALOG_DB",
        "MEMFW_CATALOG_ADMIT_FTS",
        "MEMFW_CATALOG_ADMIT_HYBRID",
        "MEMFW_CATALOG_ADMIT_RECALL",
    ):
        monkeypatch.delenv(var, raising=False)


def _make_vault(tmp_path: Path, ids: Sequence[str]) -> Repository:
    repo = Repository(tmp_path / "vault")
    repo.init()
    config = repo.read_config()
    runtime_cfg = dict(config.get("runtime", {}))
    runtime_cfg["usage"] = {"enabled": True}
    runtime_cfg["context"] = {"extended": True, "metering": True}
    runtime_cfg["record_access"] = False
    config["runtime"] = runtime_cfg
    repo.config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    for memory_id in ids:
        repo.add(
            memory_id,
            f"{WORD} body of {memory_id}",
            memory_id=memory_id,
            privacy="public",
            layer=Layer.ANCHOR,
        )
    MemoryIndex(repo.index_path).rebuild(repo)
    return repo


def _catalog_with_tombstones(db_path: Path, refs: Sequence[str]) -> Path:
    """A clean (no WAL / journal) catalog holding ``refs`` as effective delete markers."""

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        create_schema(conn)
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('authority_head', 'head-1')")
        for ref in refs:
            conn.execute(
                "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
                (ref, "deleted", "2026-12-03T07:00:00+00:00"),
            )
        conn.commit()
    finally:
        conn.close()
    record_projection(
        db_path,
        name="fts",
        kind_set=("memory",),
        authority_head="head-1",
        embedder_fingerprint="none",
        counts={"admitted": 0, "skipped": {}},
        status="ok",
    )
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
    finally:
        conn.close()
    for suffix in ("-wal", "-journal", "-shm"):
        assert not Path(f"{db_path}{suffix}").exists()
    return db_path


def _runtime(repo: Repository, **kwargs: Any) -> Any:
    return build_runtime(repo.root, clearance=CLEARANCE, record_access=False, **kwargs)


def _metered_session(repo: Repository, session_ref: str, ids: Sequence[str]) -> datetime:
    """start + memory_used with admission off, so the history holds every id."""

    recent = datetime.now(UTC) - timedelta(minutes=5)
    rt = _runtime(repo)
    rt.usage_clock = lambda: recent
    pack = rt.memory_context(
        v=2, phase="start", slots=["core"], session_ref=session_ref, app="alpha", now=recent
    )
    returned = {e["id"] for s in pack["slots"] for e in s["entries"]}
    assert set(ids) <= returned, returned
    rt.memory_used(list(ids), session_ref, app="alpha")
    return recent


def _closing(repo: Repository, session_ref: str, recent: datetime, **kwargs: Any) -> Any:
    rt = _runtime(repo, **kwargs)
    rt.usage_clock = lambda: recent
    return rt.memory_context(
        v=2,
        phase="closing",
        session_ref=session_ref,
        app="alpha",
        now=recent + timedelta(seconds=30),
    )


def _search(repo: Repository) -> tuple[int, set[str]]:
    res = CliRunner().invoke(
        cli_app, ["search", WORD, "--root", str(repo.root), "--limit", "50", "--json"]
    )
    if res.exit_code != 0:
        return res.exit_code, set()
    payload: Any = json.loads(res.stdout)
    return 0, {str(item["id"]) for item in payload["results"]}


def _summary(repo: Repository) -> tuple[int, int]:
    res = CliRunner().invoke(
        cli_app, ["eval", "context-usage", "--vault", str(repo.root), "--days", "7", "--json"]
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    return data["returned_items"], data["reported_items"]


def _evidence(closing: Mapping[str, Any]) -> set[str]:
    return {ref for s in closing["writeback"]["suggestions"] for ref in s["evidence"]}


def _admit(monkeypatch: pytest.MonkeyPatch, db: Path) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(db))
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")


# --------------------------------------------------------------------------- main N1 case


def test_n1_catalog_delete_marker_excluded_from_closing_like_search_and_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = ("m-keep", "m-peer", "m-victim")
    repo = _make_vault(tmp_path, ids)
    recent = _metered_session(repo, "sess-n1", ids)

    # Positive control: admission off -> all three paths see all three.
    assert _search(repo) == (0, set(ids))
    assert _summary(repo) == (3, 3)
    assert set(_closing(repo, "sess-n1", recent)["writeback"]["cited_ids"]) == set(ids)

    _admit(monkeypatch, _catalog_with_tombstones(tmp_path / "cat" / "c.sqlite3", ["mem:m-victim"]))
    rc, searched = _search(repo)
    assert rc == 0
    assert searched == {"m-keep", "m-peer"}
    assert _summary(repo) == (2, 2)

    closing = _closing(repo, "sess-n1", recent)
    cited = set(closing["writeback"]["cited_ids"])
    assert cited == searched
    assert "mem:m-victim" not in _evidence(closing)
    assert "m-victim" not in json.dumps(closing, ensure_ascii=False)


def test_n1_cli_delete_then_restore_matches_minimax_repro(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """minimax T6 §6.1 conditions: CLI delete, rebuild catalog, put the Markdown back."""

    ids = ("m-keep", "m-peer", "m-victim")
    repo = _make_vault(tmp_path, ids)
    db = tmp_path / "catalog.sqlite3"
    _admit(monkeypatch, db)
    runner = CliRunner()
    built = runner.invoke(cli_app, ["catalog", "build", "--vault", str(repo.root), "--db", str(db)])
    assert built.exit_code == 0, built.output
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_FTS")
    recent = _metered_session(repo, "sess-n1-cli", ids)

    victim = repo.memories_dir / "m-victim.md"
    original = victim.read_bytes()
    deleted = runner.invoke(cli_app, ["delete", "m-victim", "-r", str(repo.root)])
    assert deleted.exit_code == 0, deleted.output
    built = runner.invoke(cli_app, ["catalog", "build", "--vault", str(repo.root), "--db", str(db)])
    assert built.exit_code == 0, built.output
    victim.write_bytes(original)
    # The index rebuild is outside the catalog context (as minimax's
    # ``rebuild_index`` subprocess was); the context returns for the checks.
    monkeypatch.delenv("MEMFW_CATALOG_DB")
    MemoryIndex(repo.index_path).rebuild(repo)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(db))
    assert victim.is_file()

    # Admission off: the restored entry is visible on every path (unchanged behaviour).
    assert _search(repo) == (0, set(ids))
    assert set(_closing(repo, "sess-n1-cli", recent)["writeback"]["cited_ids"]) == set(ids)

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    rc, searched = _search(repo)
    assert (rc, searched) == (0, {"m-keep", "m-peer"})
    assert _summary(repo) == (2, 2)
    closing = _closing(repo, "sess-n1-cli", recent)
    assert set(closing["writeback"]["cited_ids"]) == searched
    assert "m-victim" not in json.dumps(closing, ensure_ascii=False)


# --------------------------------------------------------------------------- output phase


class _TombstoningGenerator:
    """Adds the catalog delete marker while generating, then cites both ids."""

    def __init__(self, db: Path) -> None:
        self.db = db
        self.calls = 0

    def applicable(self, ctx: WritebackContext) -> bool:
        return ctx.session_ref == "sess-n1-out"

    def generate(self, ctx: WritebackContext) -> Sequence[Mapping[str, Any]]:
        self.calls += 1
        # The history phase saw no marker, so it kept the id.
        assert "m-victim" in ctx.cited_ids
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
                ("mem:m-victim", "deleted", "2026-12-03T07:00:00+00:00"),
            )
            conn.commit()
        finally:
            conn.close()
        for suffix in ("-wal", "-journal", "-shm"):
            assert not Path(f"{self.db}{suffix}").exists()
        suggestions = [dict(item) for item in FreeWritebackGenerator().generate(ctx)]
        suggestions.append(
            {
                "kind": "fact",
                "evidence": ["mem:m-victim", "mem:m-keep"],
                "tool": "memory_remember",
            }
        )
        return suggestions


def test_n1_marker_written_during_generation_is_caught_by_the_output_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = ("m-keep", "m-victim")
    repo = _make_vault(tmp_path, ids)
    recent = _metered_session(repo, "sess-n1-out", ids)
    db = _catalog_with_tombstones(tmp_path / "cat" / "c.sqlite3", [])
    _admit(monkeypatch, db)
    generator = _TombstoningGenerator(db)
    closing = _closing(
        repo,
        "sess-n1-out",
        recent,
        writeback_generators={"mark": generator, **WRITEBACK_GENERATORS},
    )
    assert generator.calls == 1
    wb = closing["writeback"]
    assert wb["generator"] == "mark"
    # Positive control: the unmarked memory survives both phases.
    assert "m-keep" in wb["cited_ids"]
    assert any("mem:m-keep" in s["evidence"] for s in wb["suggestions"])
    assert "m-victim" not in wb["cited_ids"]
    assert "mem:m-victim" not in _evidence(closing)
    assert "m-victim" not in json.dumps(closing, ensure_ascii=False)


# --------------------------------------------------------------------------- fail closed / off


def test_n1_unreadable_catalog_omits_memory_ids_from_closing_like_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = ("m-keep",)
    repo = _make_vault(tmp_path, ids)
    recent = _metered_session(repo, "sess-n1-bad", ids)
    _admit(monkeypatch, tmp_path / "missing" / "catalog.sqlite3")
    # search degrades (catalog_admission_unavailable, no results); the summary counts nothing.
    res = CliRunner().invoke(
        cli_app, ["search", WORD, "--root", str(repo.root), "--limit", "50", "--json"]
    )
    payload: Any = json.loads(res.stdout)
    assert payload["results"] == []
    assert "catalog_admission_unavailable" in payload["errors"]
    assert _summary(repo) == (0, 0)
    closing = _closing(repo, "sess-n1-bad", recent)
    assert closing["writeback"]["cited_ids"] == []
    assert "mem:m-keep" not in _evidence(closing)
    assert not (tmp_path / "missing").exists()


def test_n1_admission_off_ignores_catalog_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``MEMFW_CATALOG_DB`` alone (no ``MEMFW_CATALOG_ADMIT_FTS=1``) changes nothing."""

    ids = ("m-keep", "m-victim")
    repo = _make_vault(tmp_path, ids)
    recent = _metered_session(repo, "sess-n1-off", ids)
    db = _catalog_with_tombstones(tmp_path / "cat" / "c.sqlite3", ["mem:m-victim"])
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(db))
    assert _search(repo) == (0, set(ids))
    assert _summary(repo) == (2, 2)
    assert set(_closing(repo, "sess-n1-off", recent)["writeback"]["cited_ids"]) == set(ids)

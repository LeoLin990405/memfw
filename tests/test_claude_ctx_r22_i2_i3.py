"""r22 I2 + I3: ``memfw eval context-usage`` counts exactly what ``memfw search`` shows.

I2 (planner ruling): the source normalisation of search/index is the only rule
(``source``, else the ``MemoryDocument`` default; the legacy ``source_app``
extension key is ignored on both sides). Superseded/expired entries and catalog
tombstones reach one shared read-only verdict for the summary and search; an
unconfirmable verdict omits the id. The legacy ``memory_used`` report keeps its
existing semantics.

I3: a frontmatter block the ordinary writer accepts (70,476 B in the audit) must
be readable by the shared auth-metadata reader on all three paths, still stopping
at the closing delimiter.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from memfw_catalog.registration import record_projection
from memfw_catalog.store import create_schema
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.ports.usage import UsageSignal
from memfw.runtime import build_runtime
from memfw.runtime.auth_meta import read_vault_memory_auth_meta
from memfw.usage import SqliteUsageSink, projection_path

WORD = "zqxsearchable"
BODY_MARKER = "ZQX-r22-i3-body"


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


def _make_vault(tmp_path: Path) -> Repository:
    repo = Repository(tmp_path / "vault")
    repo.init()
    config = repo.read_config()
    runtime_cfg = dict(config.get("runtime", {}))
    runtime_cfg["usage"] = {"enabled": True}
    runtime_cfg["context"] = {"extended": True, "metering": True}
    runtime_cfg["search"] = {"record_access": False}
    config["runtime"] = runtime_cfg
    repo.config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return repo


def _seed_usage(repo: Repository, ids: list[str]) -> None:
    moment = datetime.now(UTC) - timedelta(minutes=5)
    sink = SqliteUsageSink(projection_path(repo.root))
    sink.record_context_assembly(
        at=moment,
        app="alpha",
        session_ref="sess-r22",
        phase="start",
        pack_version="2",
        call_id="call-r22",
        slots=[("core", 60, 0, "", 2000, tuple(ids))],
    )
    sink.record(UsageSignal(tuple(ids), "sess-r22", "alpha", moment))


def _summary(repo: Repository) -> tuple[int, int]:
    res = CliRunner().invoke(
        cli_app, ["eval", "context-usage", "--vault", str(repo.root), "--days", "7", "--json"]
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    return data["returned_items"], data["reported_items"]


def _search_ids(repo: Repository) -> set[str]:
    res = CliRunner().invoke(
        cli_app, ["search", WORD, "--root", str(repo.root), "--limit", "50", "--json"]
    )
    assert res.exit_code == 0, res.output
    payload: Any = json.loads(res.stdout)
    return {str(item["id"]) for item in payload["results"]}


def _assert_consistent(repo: Repository, seeded: list[str]) -> set[str]:
    visible = _search_ids(repo) & set(seeded)
    assert _summary(repo) == (len(visible), len(visible))
    return visible


def _write_legacy(repo: Repository, memory_id: str, extra: str) -> None:
    (repo.memories_dir / f"{memory_id}.md").write_text(
        "---\n"
        f"id: {memory_id}\n"
        f"title: Legacy {memory_id}\n"
        "layer: anchor\n"
        "privacy: public\n"
        f"{extra}"
        "created_at: '2026-11-01T00:00:00+00:00'\n"
        "updated_at: '2026-11-01T00:00:00+00:00'\n"
        "---\n\n"
        f"{WORD} legacy body\n",
        encoding="utf-8",
    )


# --------------------------------------------------------------------------- I2 source


@pytest.mark.parametrize(
    ("allowed", "expected"),
    [("ext-app", set()), ("manual", {"m-legacy"}), ("manual,ext-app", {"m-legacy"})],
)
def test_i2_source_app_only_record_uses_the_search_source_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allowed: str, expected: set[str]
) -> None:
    repo = _make_vault(tmp_path)
    _write_legacy(repo, "m-legacy", "source_app: ext-app\n")
    MemoryIndex(repo.index_path).rebuild(repo)
    _seed_usage(repo, ["m-legacy"])
    monkeypatch.setenv("MEMFW_ALLOWED_SOURCES", allowed)
    assert _assert_consistent(repo, ["m-legacy"]) == expected
    meta = read_vault_memory_auth_meta(repo.root, "m-legacy")
    assert meta is not None
    assert meta.source == repo.get("m-legacy").source == "manual"


def test_i2_explicit_source_still_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_vault(tmp_path)
    _write_legacy(repo, "m-both", "source: import-ext\nsource_app: ext-app\n")
    MemoryIndex(repo.index_path).rebuild(repo)
    _seed_usage(repo, ["m-both"])
    monkeypatch.setenv("MEMFW_ALLOWED_SOURCES", "import-ext")
    assert _assert_consistent(repo, ["m-both"]) == {"m-both"}
    monkeypatch.setenv("MEMFW_ALLOWED_SOURCES", "ext-app")
    assert _assert_consistent(repo, ["m-both"]) == set()


# --------------------------------------------------------------------------- I2 currency


def test_i2_superseded_entry_counts_like_default_search(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    repo.add("Old", f"{WORD} old body", memory_id="m-old", privacy="public", layer=Layer.ANCHOR)
    repo.supersede("m-old", "New", f"{WORD} new body", memory_id_new="m-new")
    assert repo.get("m-old").superseded_by == "m-new"
    MemoryIndex(repo.index_path).rebuild(repo)
    _seed_usage(repo, ["m-old", "m-new"])
    assert _assert_consistent(repo, ["m-old", "m-new"]) == {"m-new"}


def test_i2_expired_entry_counts_like_default_search(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    _write_legacy(repo, "m-expired", "valid_to: '2026-01-01T00:00:00+00:00'\n")
    _write_legacy(repo, "m-current", "")
    MemoryIndex(repo.index_path).rebuild(repo)
    _seed_usage(repo, ["m-expired", "m-current"])
    assert _assert_consistent(repo, ["m-expired", "m-current"]) == {"m-current"}


def test_i2_legacy_memory_used_keeps_counting_superseded_ids(tmp_path: Path) -> None:
    """The old report entry keeps v0.8.0 semantics (it never filtered history)."""

    repo = _make_vault(tmp_path)
    repo.add("Old", f"{WORD} old", memory_id="m-old", privacy="public", layer=Layer.ANCHOR)
    repo.supersede("m-old", "New", f"{WORD} new", memory_id_new="m-new")
    signals: list[Any] = []

    class _Sink:
        def record(self, signal: Any) -> None:
            signals.append(signal)

    rt = build_runtime(repo.root, usage_sink=_Sink(), record_access=False)
    rt.memory_used(["m-old", "m-new"], "sess-legacy", app="alpha")
    assert [s.memory_ids for s in signals] == [("m-old", "m-new")]


# --------------------------------------------------------------------------- I2 catalog


def _clean_catalog(tmp_path: Path, tombstone_ref: str) -> Path:
    db_path = tmp_path / "catalog" / "catalog.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        create_schema(conn)
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('authority_head', 'head-1')")
        conn.execute(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            (tombstone_ref, "deleted", "2026-12-03T07:00:00+00:00"),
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


def test_i2_catalog_tombstone_counts_like_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path)
    repo.add("Live", f"{WORD} live", memory_id="m-live", privacy="public", layer=Layer.ANCHOR)
    repo.add("Tomb", f"{WORD} tomb", memory_id="m-tomb", privacy="public", layer=Layer.ANCHOR)
    MemoryIndex(repo.index_path).rebuild(repo)
    _seed_usage(repo, ["m-live", "m-tomb"])
    # Positive control: without admission both count and both are searchable.
    assert _assert_consistent(repo, ["m-live", "m-tomb"]) == {"m-live", "m-tomb"}

    monkeypatch.setenv("MEMFW_CATALOG_DB", str(_clean_catalog(tmp_path, "mem:m-tomb")))
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    assert _assert_consistent(repo, ["m-live", "m-tomb"]) == {"m-live"}


def test_i2_unreadable_catalog_omits_memory_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path)
    repo.add("Live", f"{WORD} live", memory_id="m-live", privacy="public", layer=Layer.ANCHOR)
    MemoryIndex(repo.index_path).rebuild(repo)
    _seed_usage(repo, ["m-live"])
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(tmp_path / "missing" / "catalog.sqlite3"))
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    assert _summary(repo) == (0, 0)
    assert not (tmp_path / "missing").exists()


# --------------------------------------------------------------------------- I3


def _large_header_memory(repo: Repository) -> int:
    limitations = [f"limitation-{i:04d}-" + ("x" * 120) for i in range(520)]
    repo.add(
        "Large",
        f"{WORD} {BODY_MARKER}",
        memory_id="m-large",
        privacy="public",
        layer=Layer.ANCHOR,
        limitations=limitations,
    )
    raw = (repo.memories_dir / "m-large.md").read_bytes()
    header_len = raw.index(b"\n---\n", 4) + len(b"\n---\n")
    return header_len


def test_i3_large_frontmatter_is_visible_on_all_three_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path)
    header_len = _large_header_memory(repo)
    assert header_len > 65_536 + 4096
    MemoryIndex(repo.index_path).rebuild(repo)

    # Search (reference) sees it.
    assert "m-large" in _search_ids(repo)

    # Shared reader: parses it, still stops at the closing delimiter (zero body bytes).
    real_read = os.read
    seen: list[bytes] = []

    def _spy(fd: int, n: int) -> bytes:
        data = real_read(fd, n)
        seen.append(data)
        return data

    monkeypatch.setattr(os, "read", _spy)
    meta = read_vault_memory_auth_meta(repo.root, "m-large")
    monkeypatch.setattr(os, "read", real_read)
    assert meta is not None and meta.memory_id == "m-large"
    assert sum(len(chunk) for chunk in seen) == header_len
    assert BODY_MARKER.encode() not in b"".join(seen)

    # memory_used report + closing + CLI summary all count it.
    recent = datetime.now(UTC) - timedelta(minutes=5)
    rt = build_runtime(repo.root, clearance=frozenset({"public", "shared"}), record_access=False)
    rt.usage_clock = lambda: recent
    pack = rt.memory_context(
        v=2, phase="start", slots=["core"], session_ref="sess-i3", app="alpha", now=recent
    )
    assert "m-large" in {e["id"] for s in pack["slots"] for e in s["entries"]}
    rt.memory_used(["m-large"], "sess-i3", app="alpha")
    closing = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-i3",
        app="alpha",
        now=recent + timedelta(seconds=30),
    )
    assert closing["writeback"]["cited_ids"] == ["m-large"]
    assert _summary(repo) == (1, 1)


def test_i3_frontmatter_without_closing_delimiter_still_fails_closed(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    (repo.memories_dir / "m-open.md").write_text(
        "---\nid: m-open\ntitle: t\nprivacy: public\n" + ("tags: []\n" * 10), encoding="utf-8"
    )
    assert read_vault_memory_auth_meta(repo.root, "m-open") is None

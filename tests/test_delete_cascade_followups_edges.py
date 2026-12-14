"""Canon TDD tests for typed-edge cascade cleanup and forget residue checks (agy-g3f)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core.repository import Repository
from memfw.edges import projection_path
from memfw.graph_health.projections import load_typed_projection
from memfw.index import MemoryIndex
from memfw.storage import cascade

_PROXY_VARS = ("http_proxy", "https_proxy", "all_proxy")
SECRET_TEXT = "syntheticsecretbodyphrase991"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.delenv("MEMFW_CACHE_DIR", raising=False)
    return path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _cli(home: Path, *args: str, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("MEMFW_") and k.lower() not in _PROXY_VARS
    }
    env["HOME"] = str(home)
    binary = Path(sys.executable).with_name("memfw")
    return subprocess.run(
        [str(binary), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _setup_vault(tmp_path: Path, *, with_incoming_related: bool = True) -> Repository:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.config_path.write_text(
        repo.config_path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )
    repo.add("Ev note", "evidence body", memory_id="m-ev", privacy="public")
    repo.add("New note", "replacement body", memory_id="m-new", privacy="public")
    repo.add("Other note", "other body", memory_id="m-other", privacy="public", about=["c-alpha"])
    repo.add(
        "Other2 note",
        "other2 body",
        memory_id="m-other2",
        privacy="public",
        about=["c-alpha"],
        related=["m-ev"],
    )
    repo.add(
        "Delete target",
        f"target body {SECRET_TEXT}",
        memory_id="m-del",
        privacy="local-private",
        about=["c-alpha"],
        evidence=["m-ev"],
    )
    del_path = repo.memories_dir / "m-del.md"
    _, head, body = del_path.read_text(encoding="utf-8").split("---\n", 2)
    meta = yaml.safe_load(head)
    meta["superseded_by"] = "m-new"
    del_path.write_text(
        "---\n" + yaml.safe_dump(meta, sort_keys=False) + "---\n" + body,
        encoding="utf-8",
    )
    keep_kwargs: dict[str, Any] = {"about": ["m-del"]}
    if with_incoming_related:
        keep_kwargs["related"] = ["m-del"]
    repo.add("Keep note", "keep body", memory_id="m-keep", privacy="shared", **keep_kwargs)
    MemoryIndex(repo.index_path).rebuild(repo)
    return repo


def _rebuild_graph(home: Path, repo: Repository) -> Path:
    res = _cli(home, "graph", "rebuild", "-r", str(repo.root))
    assert res.returncode == 0, res.stderr
    return projection_path(repo.root, home=home)


def _edge_rows(db_path: Path) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        return conn.execute(
            "SELECT relation, source, target, source_kind, target_kind, field, "
            "source_tenant, target_tenant, source_privacy, target_privacy "
            "FROM edges ORDER BY relation, source, target"
        ).fetchall()


def _edge_version(db_path: Path) -> str:
    with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
        assert row is not None
        return str(row[0])


def _endpoint_rows(rows: list[tuple[Any, ...]], memory_id: str) -> list[tuple[Any, ...]]:
    return [
        r
        for r in rows
        if (r[3] == "memory" and r[1] == memory_id) or (r[4] == "memory" and r[2] == memory_id)
    ]


def _checks(report: dict[str, Any], store: str) -> list[dict[str, Any]]:
    return [c for c in report["checks"] if c["store"] == store]


def _set_cascade(repo: Repository, enabled: bool) -> None:
    lines = [
        line
        for line in repo.config_path.read_text(encoding="utf-8").splitlines()
        if not line.startswith("delete:") and "cascade_derived" not in line
    ]
    lines.extend(["delete:", f"  cascade_derived: {'true' if enabled else 'false'}"])
    repo.config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_delete_clears_memory_endpoint_edges_and_preserves_concept_and_other_rows(
    tmp_path: Path, home: Path
) -> None:
    repo = _setup_vault(tmp_path)
    db = _rebuild_graph(home, repo)

    before_rows = _edge_rows(db)
    before_version = _edge_version(db)
    before_endpoints = _endpoint_rows(before_rows, "m-del")
    assert len(before_endpoints) == 4  # 3 outgoing from m-del + 1 incoming related from m-keep
    expected_remaining = [r for r in before_rows if r not in before_endpoints]
    # Counterexample Q1: about: [m-del] creates target_kind='concept', preserved!
    assert any(
        r[0] == "about" and r[1] == "m-keep" and r[2] == "m-del" and r[4] == "concept"
        for r in expected_remaining
    )

    deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
    assert deleted.returncode == 0, deleted.stderr
    assert deleted.stdout == "Deleted m-del; rollback is unavailable\n"
    assert deleted.stderr == ""

    after_rows = _edge_rows(db)
    assert _endpoint_rows(after_rows, "m-del") == []
    assert after_rows == expected_remaining
    # Q7: meta.version untouched so graph_health keeps detecting stale.
    assert _edge_version(db) == before_version
    status, _ = load_typed_projection(Repository(repo.root))
    assert status.status == "stale"

    residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    assert residue.returncode == 0, (residue.stdout, residue.stderr)
    assert residue.stderr == ""
    report = json.loads(residue.stdout)
    assert report["clean"] is True
    assert "edges" not in report["residue"]
    (edge_check,) = _checks(report, "edges")
    assert edge_check["present"] is True
    assert edge_check["rows"] == {"outgoing": 0, "incoming": 0}
    assert edge_check["residue"] is False
    assert edge_check["retained"] is False


def test_residue_reports_outgoing_and_incoming_memory_edges_after_disabled_delete(
    tmp_path: Path, home: Path
) -> None:
    repo = _setup_vault(tmp_path)
    _rebuild_graph(home, repo)
    _set_cascade(repo, False)
    deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
    assert deleted.returncode == 0, deleted.stderr
    _set_cascade(repo, True)

    residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    assert residue.returncode == 1, residue.stdout
    assert residue.stderr == ""
    assert SECRET_TEXT not in residue.stdout
    assert str(tmp_path) not in residue.stdout
    report = json.loads(residue.stdout)
    assert report["clean"] is False
    assert "edges" in report["residue"]
    (edge_check,) = _checks(report, "edges")
    assert edge_check["present"] is True
    assert edge_check["rows"]["outgoing"] >= 3
    assert edge_check["rows"]["incoming"] >= 1
    assert edge_check["residue"] is True
    assert edge_check["remedy"] == "memfw graph rebuild"


def test_residue_incoming_only_memory_edge_is_residue_q2(tmp_path: Path, home: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.config_path.write_text(
        repo.config_path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )
    repo.add("Target", "target body", memory_id="m-del", privacy="local-private")
    repo.add("Keep", "keep body", memory_id="m-keep", privacy="shared", related=["m-del"])
    MemoryIndex(repo.index_path).rebuild(repo)
    _rebuild_graph(home, repo)

    _set_cascade(repo, False)
    assert _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root)).returncode == 0
    _set_cascade(repo, True)

    residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    assert residue.returncode == 1, residue.stdout
    report = json.loads(residue.stdout)
    assert "edges" in report["residue"]
    (edge_check,) = _checks(report, "edges")
    assert edge_check["rows"] == {"outgoing": 0, "incoming": 1}
    assert edge_check["residue"] is True
    assert edge_check["remedy"] == "memfw graph rebuild"


def test_residue_concept_and_external_after_rebuild_are_clean(tmp_path: Path, home: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.config_path.write_text(
        repo.config_path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )
    repo.add("Target", "target", memory_id="m-del", privacy="public")
    repo.add(
        "Keep",
        "keep",
        memory_id="m-keep",
        privacy="shared",
        about=["m-del"],
        evidence=["mem:m-del"],
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    _rebuild_graph(home, repo)

    assert _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root)).returncode == 0
    _rebuild_graph(home, repo)

    residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    assert residue.returncode == 0, residue.stdout
    report = json.loads(residue.stdout)
    assert report["clean"] is True
    (edge_check,) = _checks(report, "edges")
    assert edge_check["rows"] == {"outgoing": 0, "incoming": 0}
    assert edge_check["residue"] is False


def test_residue_never_rebuilt_live_and_closed_states(tmp_path: Path, home: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.config_path.write_text(
        repo.config_path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )
    repo.add("Target", "target body", memory_id="m-del", privacy="local-private", about=["c-alpha"])
    repo.add("Keep", "keep body", memory_id="m-keep", privacy="shared", related=["m-del"])
    MemoryIndex(repo.index_path).rebuild(repo)

    # 1. Live, never rebuilt
    res_missing = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    assert res_missing.returncode == 3
    rep_missing = json.loads(res_missing.stdout)
    (edge_missing,) = _checks(rep_missing, "edges")
    assert edge_missing["present"] is False
    assert edge_missing["residue"] is False
    assert "edges" not in rep_missing["residue"]

    # 2. Live, rebuilt
    _rebuild_graph(home, repo)
    res_live = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    assert res_live.returncode == 3
    rep_live = json.loads(res_live.stdout)
    assert rep_live["clean"] is None
    (edge_live,) = _checks(rep_live, "edges")
    assert edge_live["present"] is True
    assert edge_live["rows"] == {"outgoing": 1, "incoming": 1}
    assert edge_live["residue"] is False
    assert edge_live["retained"] is False

    # 3. Closed (valid_to set on m-del) -> retained, not residue
    md = repo.memories_dir / "m-del.md"
    md.write_text(
        md.read_text(encoding="utf-8").replace(
            "---\n", "---\nvalid_to: '2026-11-01T00:00:00+00:00'\n", 1
        ),
        encoding="utf-8",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    res_closed = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    assert res_closed.returncode == 0, res_closed.stdout
    rep_closed = json.loads(res_closed.stdout)
    assert rep_closed["clean"] is True
    (edge_closed,) = _checks(rep_closed, "edges")
    assert edge_closed["rows"] == {"outgoing": 1, "incoming": 1}
    assert edge_closed["retained"] is True
    assert edge_closed["residue"] is False


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions enforced for a non-root user",
)
@pytest.mark.parametrize(
    ("mode", "expected_reason"),
    [
        ("file-0000", "permission_denied"),
        ("dir-0000", "permission_denied"),
        ("symlink", "os_error"),
        ("not-sqlite", "parse_error"),
        ("wrong-identity", "parse_error"),
        ("wrong-schema", "parse_error"),
        ("missing-columns", "parse_error"),
    ],
)
def test_edges_fail_closed_matrix_on_delete_and_residue(
    tmp_path: Path, home: Path, mode: str, expected_reason: str
) -> None:
    repo = _setup_vault(tmp_path)
    db = _rebuild_graph(home, repo)

    cleanup = lambda: None  # noqa: E731
    watched: list[Path] = []
    if mode == "file-0000":
        watched.append(db)
        before_hashes = {p: _sha256(p) for p in watched}
        db.chmod(0)
        cleanup = lambda: db.chmod(0o600)  # noqa: E731
    elif mode == "dir-0000":
        watched.append(db)
        before_hashes = {p: _sha256(p) for p in watched}
        db.parent.chmod(0)
        cleanup = lambda: db.parent.chmod(0o700)  # noqa: E731
    elif mode == "symlink":
        target = tmp_path / "external_edges.sqlite3"
        shutil.copyfile(db, target)
        db.unlink()
        db.symlink_to(target)
        watched.append(target)
        before_hashes = {p: _sha256(p) for p in watched}
    elif mode == "not-sqlite":
        db.write_bytes(b"definitely not sqlite bytes\x00\xff" * 16)
        watched.append(db)
        before_hashes = {p: _sha256(p) for p in watched}
    elif mode == "wrong-identity":
        other_repo = Repository(tmp_path / "other_vault")
        other_repo.init()
        other_repo.add("X", "x body", memory_id="m-x")
        other_db = _rebuild_graph(home, other_repo)
        shutil.copyfile(other_db, db)
        watched.append(db)
        before_hashes = {p: _sha256(p) for p in watched}
    elif mode == "wrong-schema":
        db.unlink()
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("INSERT INTO meta VALUES ('schema_version', '1')")
        watched.append(db)
        before_hashes = {p: _sha256(p) for p in watched}
    else:  # missing-columns
        db.unlink()
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("INSERT INTO meta VALUES ('schema_version', '2')")
            conn.execute("CREATE TABLE edges (relation TEXT, source TEXT, target TEXT)")
        watched.append(db)
        before_hashes = {p: _sha256(p) for p in watched}

    try:
        deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
        residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    finally:
        cleanup()

    assert deleted.returncode == 0, deleted.stderr
    assert not (repo.memories_dir / "m-del.md").exists()
    del_lines = deleted.stderr.strip().splitlines()
    assert len(del_lines) == 1, deleted.stderr
    assert del_lines[0].startswith(
        "warning: some derived stores may still carry the deleted memory ("
    )
    assert "edges" in del_lines[0]
    assert "Traceback" not in deleted.stderr
    assert str(tmp_path) not in deleted.stderr

    assert residue.returncode == 1, residue.stdout
    res_lines = residue.stderr.strip().splitlines()
    assert len(res_lines) == 1, residue.stderr
    assert res_lines[0].startswith("warning: some derived stores could not be read (")
    assert f"edges: {expected_reason}" in res_lines[0]
    assert "Traceback" not in residue.stderr
    assert str(tmp_path) not in residue.stdout + residue.stderr

    report = json.loads(residue.stdout)
    assert report["clean"] is False
    assert "edges" in report["residue"]
    edge_checks = _checks(report, "edges")
    default_edges = [c for c in edge_checks if c.get("origin") != cascade.OTHER_KEY_ORIGIN]
    assert len(default_edges) == 1
    edge_check = default_edges[0]
    assert edge_check["error"] == "unverified"
    assert edge_check["reason"] == expected_reason
    assert edge_check["residue"] is True
    assert edge_check["remedy"] == "memfw graph rebuild"
    if mode == "dir-0000":
        other_edges = [c for c in edge_checks if c.get("origin") == cascade.OTHER_KEY_ORIGIN]
        assert len(other_edges) >= 1
        assert all(
            c["error"] == "unverified" and c["reason"] == expected_reason for c in other_edges
        )
    assert {p: _sha256(p) for p in watched} == before_hashes


def test_edges_kill_before_step_and_recover_is_idempotent(tmp_path: Path, home: Path) -> None:
    repo = _setup_vault(tmp_path)
    db = _rebuild_graph(home, repo)
    before_rows = _edge_rows(db)
    before_endpoints = _endpoint_rows(before_rows, "m-del")
    expected_remaining = [r for r in before_rows if r not in before_endpoints]

    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("MEMFW_") and k.lower() not in _PROXY_VARS
    }
    env["HOME"] = str(home)
    script = (
        "import os\n"
        "from memfw.cli import app\n"
        "from memfw.storage import cascade\n"
        "cascade._STEP_HOOK = lambda name: os._exit(9) if name == 'edges' else None\n"
        f"app(['delete', 'm-del', '--apply', '-r', {str(repo.root)!r}], standalone_mode=False)\n"
    )
    proc = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
    assert proc.returncode == 9, (proc.returncode, proc.stderr)
    assert not (repo.memories_dir / "m-del.md").exists()
    assert len(_endpoint_rows(_edge_rows(db), "m-del")) == 4

    rec1 = _cli(home, "recover", "-r", str(repo.root))
    assert rec1.returncode == 0, rec1.stderr
    assert rec1.stderr == ""
    assert _endpoint_rows(_edge_rows(db), "m-del") == []
    assert _edge_rows(db) == expected_remaining

    def snapshot() -> dict[str, str]:
        files: dict[str, str] = {}
        for base in (repo.root, home):
            for p in sorted(base.rglob("*")):
                if p.is_file():
                    files[str(p)] = _sha256(p)
        return files

    before_second = snapshot()
    rec2 = _cli(home, "recover", "-r", str(repo.root))
    assert rec2.returncode == 0, rec2.stderr
    assert rec2.stderr == ""
    assert snapshot() == before_second


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions enforced for a non-root user",
)
def test_other_step_failure_does_not_include_edges_in_warning_q5(
    tmp_path: Path, home: Path
) -> None:
    repo = _setup_vault(tmp_path)
    db = _rebuild_graph(home, repo)
    ext_related = tmp_path / "external" / "rel.sqlite"
    ext_related.parent.mkdir(parents=True)
    built = _cli(
        home, "memory-related-build", "-r", str(repo.root), "--related-db", str(ext_related)
    )
    assert built.returncode == 0, built.stderr

    ext_related.chmod(0)
    try:
        deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
        residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    finally:
        ext_related.chmod(0o600)

    assert deleted.returncode == 0
    lines = deleted.stderr.strip().splitlines()
    assert len(lines) == 1
    assert "(related)" in lines[0]
    assert "edges" not in lines[0]
    assert _endpoint_rows(_edge_rows(db), "m-del") == []

    assert residue.returncode == 1
    res_lines = residue.stderr.strip().splitlines()
    assert len(res_lines) == 1
    assert "related: permission_denied" in res_lines[0]
    assert "edges" not in res_lines[0]
    (edge_check,) = _checks(json.loads(residue.stdout), "edges")
    assert edge_check["rows"] == {"outgoing": 0, "incoming": 0}
    assert edge_check["residue"] is False


def test_other_key_edges_projection_left_untouched_and_reported(tmp_path: Path, home: Path) -> None:
    repo = _setup_vault(tmp_path)
    old_key = "b" * 24
    other_db = home / ".local" / "share" / "memfw" / "edges" / f"{old_key}.sqlite3"
    other_db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(other_db)) as conn, conn:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute(
            "CREATE TABLE edges (relation TEXT, source TEXT, target TEXT, "
            "source_kind TEXT, target_kind TEXT)"
        )
        conn.execute("INSERT INTO edges VALUES ('related', 'm-keep', 'm-del', 'memory', 'memory')")
    before_digest = _sha256(other_db)

    deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
    assert deleted.returncode == 0
    assert "edges" in deleted.stderr
    assert _sha256(other_db) == before_digest

    residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    assert residue.returncode == 1
    report = json.loads(residue.stdout)
    other = [c for c in report["checks"] if c.get("origin") == cascade.OTHER_KEY_ORIGIN]
    assert len(other) == 1
    assert other[0]["store"] == "edges"
    assert other[0]["residue"] is True
    assert other[0]["detail"] == f"vault key {old_key}"


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions enforced for a non-root user",
)
def test_other_key_unreadable_edges_projection_is_unverified(tmp_path: Path, home: Path) -> None:
    repo = _setup_vault(tmp_path)
    old_key = "c" * 24
    other_db = home / ".local" / "share" / "memfw" / "edges" / f"{old_key}.sqlite3"
    other_db.parent.mkdir(parents=True, exist_ok=True)
    other_db.write_bytes(b"unreadable")
    other_db.chmod(0)
    try:
        deleted = _cli(home, "delete", "m-del", "--apply", "-r", str(repo.root))
        residue = _cli(home, "forget", "residue", "m-del", "-r", str(repo.root))
    finally:
        other_db.chmod(0o600)

    assert deleted.returncode == 0
    assert "edges" in deleted.stderr
    assert residue.returncode == 1
    assert "edges: permission_denied" in residue.stderr
    report = json.loads(residue.stdout)
    (other,) = [c for c in report["checks"] if c.get("origin") == cascade.OTHER_KEY_ORIGIN]
    assert other["store"] == "edges"
    assert other["error"] == "unverified"
    assert other["reason"] == "permission_denied"
    assert other["residue"] is True

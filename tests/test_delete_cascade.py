"""Delete cascade into derived stores (fix-delete-derived-cascade, gap G3).

A hard delete must also clean the related projection, the catalog, the bm25s
builds, the corroboration and usage projections, and mark pending candidates
that reference the memory; ``forget residue`` must then report them clean.
The vault switch ``delete: {cascade_derived: false}`` restores the earlier
behaviour. Synthetic data only; HOME is a temporary directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core import local_data
from memfw.core.repository import Repository
from memfw.curation.residue import projection_residue
from memfw.index import MemoryIndex
from memfw.related import RelatedIndex
from memfw.storage import cascade
from memfw.storage.candidate_files import read_candidate, staged_candidate_paths
from memfw.storage.candidate_staging import body_content_hash
from tests._case_fs import skip_or_fail_case_insensitive

runner = CliRunner()

TARGET = "mem-target"
OTHER = "mem-other"
SECRET = "zebrafinquokkasecret"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.delenv("MEMFW_CACHE_DIR", raising=False)
    return path


@pytest.fixture(autouse=True)
def _no_step_hook() -> Iterator[None]:
    yield
    cascade._STEP_HOOK = None


def _vault(tmp_path: Path, *, switch: object = None) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    # Synthetic memories carry no privacy field; make them public so the bm25s
    # adapter (default clearance public,shared) indexes them.
    repository.config_path.write_text(
        repository.config_path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )
    if switch is not None:
        _set_switch(repository, switch)
    repository.add(
        "Target note", f"target body {SECRET} keyword shared", memory_id=TARGET, tags=["shared"]
    )
    repository.add("Other note", "other body keyword shared", memory_id=OTHER, tags=["shared"])
    MemoryIndex(repository.index_path).rebuild(repository)
    return repository


def _set_switch(repository: Repository, value: object) -> None:
    text = repository.config_path.read_text(encoding="utf-8")
    repository.config_path.write_text(
        text + f"delete:\n  cascade_derived: {json.dumps(value)}\n", encoding="utf-8"
    )


def _related(repository: Repository, path: Path | None = None) -> Path:
    path = path or repository.root / cascade.RELATED_DEFAULT
    RelatedIndex(path).rebuild_memory(repository)
    return path


def _catalog(repository: Repository, path: Path | None = None) -> Path:
    from memfw_catalog.cli import main as catalog_main

    path = path or repository.root / cascade.CATALOG_DEFAULT
    assert catalog_main(["build", "--vault", str(repository.root), "--database", str(path)]) == 0
    return path


def _bm25s(repository: Repository) -> Path:
    from memfw_adapter_bm25s.provider import factory

    provider = factory({"vault": str(repository.root), "clearance": "public,shared"})
    status = provider.status()
    assert status["documents"] >= 2
    builds = cascade.bm25s_builds(repository.root)
    assert len(builds) == 1
    return builds[0]


def _count(path: Path, sql: str, params: tuple[object, ...]) -> int:
    with closing(sqlite3.connect(path)) as connection, connection:
        return int(connection.execute(sql, params).fetchone()[0])


def _candidate(repository: Repository, name: str, related: list[str], body: str) -> Path:
    directory = repository.root / "_candidates" / "remember"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.md"
    header = {
        "title": f"candidate {name}",
        "source": "remember",
        "proposal_id": f"prop-{name}",
        "related": related,
        "content_hash": body_content_hash(body),
        "recorded_at": "2099-01-01T00:00:00+00:00",
    }
    import yaml

    path.write_text(
        f"---\n{yaml.safe_dump(header, sort_keys=False)}---\n{body}\n", encoding="utf-8"
    )
    return path


def _checks(report: dict[str, object], store: str) -> list[dict[str, object]]:
    return [c for c in report["checks"] if c["store"] == store]  # type: ignore[index,union-attr]


# --- switch -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "enabled"),
    [
        (None, True),
        ({}, True),
        ({"delete": None}, True),
        ({"delete": "off"}, True),
        ({"delete": {}}, True),
        ({"delete": {"cascade_derived": "false"}}, True),
        ({"delete": {"cascade_derived": 0}}, True),
        ({"delete": {"cascade_derived": None}}, True),
        ({"delete": {"cascade_derived": True}}, True),
        ({"delete": {"cascade_derived": False}}, False),
    ],
)
def test_only_boolean_false_turns_the_cascade_off(config: object, enabled: bool) -> None:
    assert cascade.cascade_enabled(config) is enabled  # type: ignore[arg-type]


def test_unreadable_config_leaves_the_cascade_on(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    (root / "vault.yaml").write_text("delete: [unclosed\n", encoding="utf-8")
    assert cascade.cascade_enabled_for_root(root) is True


# --- the cascade through Repository.delete ------------------------------------


def test_delete_cleans_default_stores_and_residue_is_clean(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    related = _related(repository)
    catalog = _catalog(repository)
    build = _bm25s(repository)
    other_candidate = _candidate(repository, "c-other", [OTHER], "unrelated follow up")
    target_candidate = _candidate(repository, "c-target", [TARGET], "follow up on target")
    target_bytes = target_candidate.read_bytes()

    before = projection_residue(repository.root, TARGET, home=home)
    assert before["clean"] is None  # still live

    with cascade.collect_failures() as failed:
        repository.delete(TARGET)

    assert _count(related, "SELECT COUNT(*) FROM related_items WHERE id = ?", (TARGET,)) == 0
    assert _count(related, "SELECT COUNT(*) FROM related_items WHERE id = ?", (OTHER,)) == 1
    assert (
        _count(
            related,
            "SELECT COUNT(*) FROM related_edges WHERE src_id = ? OR dst_id = ?",
            (TARGET, TARGET),
        )
        == 0
    )
    assert SECRET.encode() not in related.read_bytes()  # VACUUM left no free page behind
    ref = f"mem:{TARGET}"
    assert _count(catalog, "SELECT COUNT(*) FROM objects WHERE ref = ?", (ref,)) == 0
    assert _count(catalog, "SELECT COUNT(*) FROM objects WHERE ref = ?", (f"mem:{OTHER}",)) == 1
    assert _count(catalog, "SELECT COUNT(*) FROM links WHERE src = ? OR dst = ?", (ref, ref)) == 0
    assert not build.exists()

    marked = read_candidate(target_candidate)
    assert marked.status == cascade.TARGET_DELETED
    assert marked.frontmatter[cascade.TARGET_DELETED_KEY] == [TARGET]
    # Body bytes and content_hash are untouched.
    assert target_candidate.read_bytes().split(b"---\n", 2)[2] == target_bytes.split(b"---\n", 2)[2]
    assert marked.content_hash == body_content_hash("follow up on target")
    assert read_candidate(other_candidate).status == "pending"
    assert failed == set()

    report = projection_residue(repository.root, TARGET, home=home)
    assert report["state"] == "deleted"
    assert report["clean"] is True, report
    for store in ("related", "catalog", "bm25s", "candidates"):
        assert _checks(report, store), store
        assert all(c["residue"] is False for c in _checks(report, store)), report
    assert _checks(report, "candidates")[0]["rows"] == {"pending": 0, "marked": 1, "unreadable": 0}
    raw = json.dumps(report)
    assert SECRET not in raw and str(tmp_path) not in raw

    other = projection_residue(repository.root, OTHER, home=home)
    assert other["state"] == "live"
    assert _checks(other, "related")[0]["rows"]["related_items"] == 1


def test_registered_stores_outside_the_vault_are_cleaned(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    related_path = outside / "related.sqlite"
    catalog_path = outside / "catalog.sqlite"
    result = runner.invoke(
        app,
        ["memory-related-build", "-r", str(repository.root), "--related-db", str(related_path)],
    )
    assert result.exit_code == 0, result.output
    result = runner.invoke(
        app, ["catalog", "build", "--root", str(repository.root), "--db", str(catalog_path)]
    )
    assert result.exit_code == 0, result.output
    registry = cascade.registry_path(repository.root)
    assert registry.is_file()
    assert stat.S_IMODE(registry.stat().st_mode) == 0o600
    assert stat.S_IMODE(registry.parent.stat().st_mode) == 0o700
    assert cascade.registered_stores(repository.root, "related") == [related_path.absolute()]
    assert cascade.registered_stores(repository.root, "catalog") == [catalog_path.absolute()]
    assert str(tmp_path) not in result.output or "catalog" in result.output

    result = runner.invoke(app, ["delete", TARGET, "--apply", "-r", str(repository.root)])
    assert result.exit_code == 0, result.output
    assert _count(related_path, "SELECT COUNT(*) FROM related_items WHERE id = ?", (TARGET,)) == 0
    assert (
        _count(catalog_path, "SELECT COUNT(*) FROM objects WHERE ref = ?", (f"mem:{TARGET}",)) == 0
    )
    # Without any path flag the registered stores are found and reported clean.
    report = projection_residue(repository.root, TARGET, home=home)
    origins = {(c["store"], c.get("origin")) for c in report["checks"]}
    assert ("related", "registered") in origins and ("catalog", "registered") in origins
    assert report["clean"] is True, report


def test_default_paths_are_not_registered(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    result = runner.invoke(
        app,
        [
            "memory-related-build",
            "-r",
            str(repository.root),
            "--related-db",
            str(repository.root / cascade.RELATED_DEFAULT),
        ],
    )
    assert result.exit_code == 0, result.output
    result = runner.invoke(app, ["catalog", "build", "--root", str(repository.root)])
    assert result.exit_code == 0, result.output
    assert not cascade.registry_path(repository.root).exists()


def test_semantic_vectors_are_deleted_with_their_item(tmp_path: Path, home: Path) -> None:
    sqlite_vec = pytest.importorskip("sqlite_vec")
    repository = _vault(tmp_path)
    related = _related(repository)
    with closing(sqlite3.connect(related)) as connection, connection:
        connection.enable_load_extension(True)
        sqlite_vec.load(connection)
        connection.enable_load_extension(False)
        connection.execute("CREATE VIRTUAL TABLE related_vectors USING vec0(embedding float[2])")
        rows = connection.execute("SELECT rowid, id FROM related_items").fetchall()
        for rowid, _memory_id in rows:
            connection.execute(
                "INSERT INTO related_vectors(rowid, embedding) VALUES (?, ?)",
                (rowid, json.dumps([float(rowid), 1.0])),
            )
        assert cascade.record_vector_owners(connection) == len(rows)
    target_rowid = next(rowid for rowid, memory_id in rows if memory_id == TARGET)

    repository.delete(TARGET)

    with closing(sqlite3.connect(related)) as connection, connection:
        connection.enable_load_extension(True)
        sqlite_vec.load(connection)
        connection.enable_load_extension(False)
        remaining = {int(r[0]) for r in connection.execute("SELECT rowid FROM related_vectors")}
    assert target_rowid not in remaining
    assert len(remaining) == len(rows) - 1


def test_vectors_that_cannot_be_edited_drop_the_whole_file(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _vault(tmp_path)
    related = _related(repository)
    with closing(sqlite3.connect(related)) as connection, connection:
        # A plain table with the vector table's name stands in for vec0.
        connection.execute("CREATE TABLE related_vectors (embedding BLOB)")
    monkeypatch.setattr(cascade, "_load_vec", lambda connection: False)
    repository.delete(TARGET)
    assert not related.exists()
    report = projection_residue(repository.root, TARGET, home=home)
    assert report["clean"] is True, report


def test_bm25s_keeps_builds_without_the_id_and_drops_unreadable_ones(
    tmp_path: Path, home: Path
) -> None:
    repository = _vault(tmp_path)
    directory = cascade.bm25s_index_dir(repository.root)
    directory.mkdir(parents=True)
    keep = directory / "idx-keep"
    drop = directory / "idx-drop"
    broken = directory / "idx-broken"
    for path, ids in ((keep, [OTHER]), (drop, [TARGET, OTHER])):
        path.mkdir()
        (path / "docs.json").write_text(json.dumps({"ids": ids, "tenants": ["", ""]}))
    broken.mkdir()
    (broken / "docs.json").write_text("{not json")
    repository.delete(TARGET)
    assert keep.is_dir()
    assert not drop.exists()
    assert not broken.exists()


def test_corroboration_and_usage_rows_are_deleted(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    paths = {}
    for kind, table in (("corroboration", "mentions"), ("usage", "used")):
        path = local_data.projection_file(repository.root, kind)
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(f"CREATE TABLE {table} (memory_id TEXT)")
            connection.executemany(
                f"INSERT INTO {table} VALUES (?)", [(TARGET,), (TARGET,), (OTHER,)]
            )
        paths[kind] = (path, table)
    repository.delete(TARGET)
    for path, table in paths.values():
        assert _count(path, f"SELECT COUNT(*) FROM {table} WHERE memory_id = ?", (TARGET,)) == 0
        assert _count(path, f"SELECT COUNT(*) FROM {table} WHERE memory_id = ?", (OTHER,)) == 1


def test_candidate_marking_rules(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    by_body = _candidate(repository, "c-body", [], f"see mem:{TARGET} for context")
    lookalike = _candidate(repository, "c-like", [], f"see mem:{TARGET}-2 and x{TARGET}")
    applied = _candidate(repository, "c-applied", [TARGET], "already applied")
    text = applied.read_text(encoding="utf-8").replace("---\n", "---\napplied: true\n", 1)
    applied.write_text(text, encoding="utf-8")
    applied_bytes = applied.read_bytes()
    tampered = _candidate(repository, "c-bad", [TARGET], "body")
    tampered.write_text(tampered.read_text().replace("body\n", "changed body\n"))
    tampered_bytes = tampered.read_bytes()
    forget = repository.root / "_candidates" / "forget"
    forget.mkdir(parents=True)
    request = forget / "forget-x.md"
    request.write_text(f"---\ntype: forget-request\nmemory_id: {TARGET}\n---\n\n")
    request_bytes = request.read_bytes()

    repository.delete(TARGET)

    assert read_candidate(by_body).status == cascade.TARGET_DELETED
    assert read_candidate(lookalike).status == "pending"
    assert applied.read_bytes() == applied_bytes
    assert tampered.read_bytes() == tampered_bytes  # hash mismatch: left alone
    assert request.read_bytes() == request_bytes

    report = projection_residue(repository.root, TARGET, home=home)
    candidates = _checks(report, "candidates")[0]
    # The tampered candidate still references the id and is pending: residue.
    assert candidates["rows"] == {"pending": 1, "marked": 1, "unreadable": 0}
    assert candidates["residue"] is True
    assert candidates["remedy"] == "review or reject the candidates that reference the memory"
    assert report["clean"] is False


def test_listing_shows_marked_candidates(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    _candidate(repository, "c-target", [TARGET], "follow up on target")
    _candidate(repository, "c-other", [OTHER], "unrelated")
    repository.delete(TARGET)
    result = runner.invoke(app, ["candidates", "-r", str(repository.root)])
    assert result.exit_code == 0, result.output
    statuses = {
        Path(row["path"]).stem: row["status"] for row in json.loads(result.output)["candidates"]
    }
    assert statuses == {"c-target": cascade.TARGET_DELETED, "c-other": "pending"}
    assert len(staged_candidate_paths(repository.root)) == 2
    # candidate-apply already refuses a candidate whose related memory is gone.
    target = repository.root / "_candidates" / "remember" / "c-target.md"
    result = runner.invoke(
        app, ["candidate-apply", str(target), "-r", str(repository.root), "--apply"]
    )
    assert result.exit_code != 0
    assert "related_not_found" in result.output


def test_budget_hard_forget_also_cascades(tmp_path: Path, home: Path) -> None:
    from memfw.curation.engine import enforce_budget

    repository = _vault(tmp_path)
    related = _related(repository)
    catalog = _catalog(repository)
    config = repository.read_config()
    config.update(max_count=1, forget_policy="fifo", forget_action="hard", budget_scope="all")
    repository.configure(config)

    result = enforce_budget(repository, now=repository._now())

    assert result.applied_ids == (TARGET,)
    assert _count(related, "SELECT COUNT(*) FROM related_items WHERE id = ?", (TARGET,)) == 0
    assert _count(catalog, "SELECT COUNT(*) FROM objects WHERE ref = ?", (f"mem:{TARGET}",)) == 0
    assert projection_residue(repository.root, TARGET, home=home)["clean"] is True


def test_a_failing_step_does_not_block_the_delete(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    related = _related(repository)
    _catalog(repository)

    def fail_catalog(name: str) -> None:
        if name == "catalog":
            raise RuntimeError("synthetic failure")

    cascade._STEP_HOOK = fail_catalog
    result = runner.invoke(app, ["delete", TARGET, "--apply", "-r", str(repository.root)])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == f"Deleted {TARGET}; rollback is unavailable"
    assert "memfw forget residue" in result.stderr
    assert "catalog" in result.stderr
    assert str(tmp_path) not in result.stderr
    assert not (repository.root / "memories" / f"{TARGET}.md").exists()
    assert _count(related, "SELECT COUNT(*) FROM related_items WHERE id = ?", (TARGET,)) == 0
    cascade._STEP_HOOK = None
    report = projection_residue(repository.root, TARGET, home=home)
    assert "catalog" in report["residue"]
    assert _checks(report, "catalog")[0]["remedy"] == "memfw catalog build"


# --- switch off: the earlier behaviour ----------------------------------------


def _digest(path: Path) -> str:
    if path.is_dir():
        return hashlib.sha256(
            b"".join(p.read_bytes() for p in sorted(path.rglob("*")) if p.is_file())
        ).hexdigest()
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_switch_off_leaves_every_store_untouched(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path, switch=False)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    result = runner.invoke(
        app,
        [
            "memory-related-build",
            "-r",
            str(repository.root),
            "--related-db",
            str(outside / "related.sqlite"),
        ],
    )
    assert result.exit_code == 0, result.output
    related = outside / "related.sqlite"
    catalog = _catalog(repository)
    build = _bm25s(repository)
    candidate = _candidate(repository, "c-target", [TARGET], "follow up on target")
    digests = {p: _digest(p) for p in (related, catalog, build, candidate)}

    result = runner.invoke(app, ["delete", TARGET, "--apply", "-r", str(repository.root)])
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    assert {p: _digest(p) for p in digests} == digests
    assert not (home / ".local" / "share" / "memfw" / "derived").exists()

    report = projection_residue(repository.root, TARGET, related_db=related, home=home)
    assert {c["store"] for c in report["checks"]} == {
        "index",
        "related",
        "corroboration",
        "usage",
        "vault",
    }
    assert all("origin" not in c for c in report["checks"])
    assert report["residue"] == ["related"]
    result = runner.invoke(
        app,
        ["forget", "residue", TARGET, "-r", str(repository.root), "--handoff-dir", str(outside)],
    )
    assert result.exit_code == 2


# --- residue: new explicit locations --------------------------------------------


def test_residue_checks_handoff_okf_and_summaries(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    repository.delete(TARGET)
    handoffs = tmp_path / "handoffs"
    handoffs.mkdir()
    (handoffs / "claude-s1-1.json").write_text(json.dumps({"memories": [{"id": TARGET}]}))
    (handoffs / "claude-s2-1.md").write_text(f"mentions {TARGET}-suffix only")
    export = tmp_path / "okf-export"
    (export / "concepts").mkdir(parents=True)
    (export / "concepts" / "a.md").write_text(f"---\nid: {TARGET}\n---\nbody\n")
    fresh = tmp_path / "okf-fresh"
    fresh.mkdir()
    (fresh / "b.md").write_text("---\nid: other\n---\n")
    state = tmp_path / "work.sqlite"
    with closing(sqlite3.connect(state)) as connection, connection:
        connection.execute("CREATE TABLE summaries (summary TEXT, intent TEXT, outcome TEXT)")
        connection.execute("INSERT INTO summaries VALUES (?, ?, ?)", (f"used mem:{TARGET}", "", ""))
        connection.execute("INSERT INTO summaries VALUES (?, ?, ?)", ("nothing", "", ""))
    listing = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*") if p.is_file()}

    report = projection_residue(
        repository.root,
        TARGET,
        home=home,
        worker_state=state,
        handoff_dir=handoffs,
        okf_exports=(export, fresh),
    )
    handoff = _checks(report, "handoff")[0]
    assert handoff["rows"] == {"files": 1} and handoff["residue"] is True
    okf = _checks(report, "okf_export")
    assert [c["residue"] for c in okf] == [True, False]
    summaries = _checks(report, "summaries")[0]
    assert summaries["rows"] == {"summaries": 1}
    assert summaries["retained"] is True and summaries["residue"] is False
    assert report["residue"] == ["handoff", "okf_export"]
    assert report["clean"] is False
    assert {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*") if p.is_file()} == listing

    result = runner.invoke(
        app,
        [
            "forget",
            "residue",
            TARGET,
            "-r",
            str(repository.root),
            "--worker-state",
            str(state),
            "--okf-export",
            str(fresh),
        ],
    )
    assert result.exit_code == 0, result.output


def test_residue_reports_json_candidates_and_unknown_formats(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    repository.delete(TARGET)
    base = repository.root / "_candidates"
    (base / "consolidate").mkdir(parents=True)
    (base / "consolidate" / "c.json").write_text(json.dumps({"ids": [TARGET]}))
    (base / "consolidate" / "done.json").write_text(
        json.dumps({"ids": [TARGET], "status": "applied"})
    )
    (base / "skills" / "s1").mkdir(parents=True)
    (base / "skills" / "s1" / "SKILL.md").write_text(f"no frontmatter, cites {TARGET}\n")
    (base / "dream-rejections").mkdir()
    (base / "dream-rejections" / "r.json").write_text(json.dumps({"id": TARGET}))
    report = projection_residue(repository.root, TARGET, home=home)
    assert _checks(report, "candidates")[0]["rows"] == {"pending": 2, "marked": 0, "unreadable": 0}
    assert "candidates" in report["residue"]


def test_unreadable_bm25s_build_is_residue(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    repository.delete(TARGET)
    build = cascade.bm25s_index_dir(repository.root) / "idx-late"
    build.mkdir(parents=True)  # a build written after the delete, without docs.json
    report = projection_residue(repository.root, TARGET, home=home)
    bm25s = _checks(report, "bm25s")[0]
    assert bm25s["error"] == "unreadable" and bm25s["residue"] is True


# --- registry -----------------------------------------------------------------


def test_registry_ignores_tampered_files_and_deduplicates(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    registry = cascade.registry_path(repository.root)
    store = tmp_path / "x.sqlite"
    assert cascade.register_derived_store(repository.root, "related", store)
    assert cascade.register_derived_store(repository.root, "related", store)
    assert cascade.registered_stores(repository.root, "related") == [store.absolute()]
    registry.write_text(json.dumps({"format": "other", "stores": {"related": ["/a"]}}))
    assert cascade.registered_stores(repository.root, "related") == []
    registry.unlink()
    target = tmp_path / "real.json"
    target.write_text(
        json.dumps({"format": cascade.REGISTRY_FORMAT, "stores": {"related": [str(store)]}})
    )
    os.symlink(target, registry)
    assert cascade.registered_stores(repository.root, "related") == []
    with pytest.raises(ValueError):
        cascade.register_derived_store(repository.root, "bm25s", store)


def test_registered_file_without_expected_tables_is_left_alone(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    foreign = tmp_path / "foreign.sqlite"
    with closing(sqlite3.connect(foreign)) as connection, connection:
        connection.execute("CREATE TABLE notes (id TEXT, body TEXT)")
        connection.execute("INSERT INTO notes VALUES (?, ?)", (TARGET, "keep me"))
    digest = _digest(foreign)
    cascade.register_derived_store(repository.root, "related", foreign)
    cascade.register_derived_store(repository.root, "catalog", foreign)
    link = tmp_path / "link.sqlite"
    os.symlink(foreign, link)
    cascade.register_derived_store(repository.root, "catalog", link)
    with cascade.collect_failures() as failed:
        repository.delete(TARGET)
    assert _digest(foreign) == digest
    assert failed == set()


# --- review fixes: settled candidates, unreadable dirs, registry paths ---------


def test_settled_candidates_are_neither_marked_nor_counted(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    settled = []
    for directory, status in (
        ("approved", "approved"),
        ("rejected", "rejected"),
        ("quarantine", "quarantined"),
    ):
        path = _candidate(repository, f"c-{directory}", [TARGET], f"body {directory}")
        target = repository.root / "_candidates" / directory / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        text = path.read_text().replace("---\n", f"---\nstatus: {status}\n", 1)
        target.write_text(text)
        path.unlink()
        settled.append(target)
    reviewed = _candidate(repository, "c-reviewed", [TARGET], "reviewed in place")
    reviewed.write_text(reviewed.read_text().replace("---\n", "---\nstatus: rejected\n", 1))
    settled.append(reviewed)
    before = {path: path.read_bytes() for path in settled}

    repository.delete(TARGET)

    assert {path: path.read_bytes() for path in settled} == before
    report = projection_residue(repository.root, TARGET, home=home)
    assert _checks(report, "candidates")[0]["rows"] == {"pending": 0, "marked": 0, "unreadable": 0}
    assert report["clean"] is True, report


def test_unreadable_candidate_directory_is_residue(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    _candidate(repository, "c-target", [TARGET], "follow up")
    remember = repository.root / "_candidates" / "remember"
    repository.delete(TARGET)
    remember.chmod(0)
    try:
        report = projection_residue(repository.root, TARGET, home=home)
        handoff = tmp_path / "handoff"
        (handoff / "locked").mkdir(parents=True)
        (handoff / "locked").chmod(0)
        try:
            with_handoff = projection_residue(
                repository.root, TARGET, home=home, handoff_dir=handoff
            )
        finally:
            (handoff / "locked").chmod(0o755)
    finally:
        remember.chmod(0o755)
    candidates = _checks(report, "candidates")[0]
    assert candidates["error"] == "unreadable" and candidates["residue"] is True
    assert _checks(with_handoff, "handoff")[0]["error"] == "unreadable"


def test_registered_path_through_a_symlinked_parent_is_ignored(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    real = tmp_path / "real"
    real.mkdir()
    related = _related(repository, real / "related.sqlite")
    alias = tmp_path / "alias"
    os.symlink(real, alias)
    registry = cascade.registry_path(repository.root)
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(
        json.dumps(
            {
                "format": cascade.REGISTRY_FORMAT,
                "stores": {"related": [str(alias / "related.sqlite")], "catalog": []},
            }
        )
    )
    digest = _digest(related)
    assert cascade.registered_stores(repository.root, "related") == []
    repository.delete(TARGET)
    assert _digest(related) == digest


def test_catalog_lookalike_without_meta_is_left_alone(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    lookalike = tmp_path / "lookalike.sqlite"
    with closing(sqlite3.connect(lookalike)) as connection, connection:
        connection.execute(
            "CREATE TABLE objects (ref TEXT, kind TEXT, tenant TEXT, privacy TEXT, "
            "content_hash TEXT)"
        )
        connection.execute("INSERT INTO objects (ref) VALUES (?)", (f"mem:{TARGET}",))
    digest = _digest(lookalike)
    cascade.register_derived_store(repository.root, "catalog", lookalike)
    repository.delete(TARGET)
    assert _digest(lookalike) == digest


def test_delete_without_derived_stores_writes_nothing_under_home(
    tmp_path: Path, home: Path
) -> None:
    repository = _vault(tmp_path)
    before = sorted(p.relative_to(home) for p in home.rglob("*"))
    repository.delete(TARGET)
    assert sorted(p.relative_to(home) for p in home.rglob("*")) == before


def test_unknown_explicit_status_still_counts_as_pending(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    draft = _candidate(repository, "c-draft", [TARGET], "draft body")
    draft.write_text(draft.read_text().replace("---\n", "---\nstatus: draft\n", 1))
    repository.delete(TARGET)
    assert read_candidate(draft).status == cascade.TARGET_DELETED


# --- round 2 (audit I-1 to I-5, Minor M-1, M-3, M-5 to M-8) ---------------------


def _memfw_cli(home: Path, *args: str, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    """Run the installed ``memfw`` CLI in a child process (bounded; HOME isolated)."""

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("MEMFW_") and key.lower() not in _PROXY_VARIABLES
    }
    env["HOME"] = str(home)
    binary = Path(sys.executable).with_name("memfw")
    return subprocess.run(
        [str(binary), *args], env=env, capture_output=True, text=True, timeout=timeout, check=False
    )


_PROXY_VARIABLES = ("http_proxy", "https_proxy", "all_proxy")


def _stage_json(repository: Repository, title: str, body: str, metadata: dict[str, object]) -> Path:
    from memfw.ports import IngestItem
    from memfw.ports.staging import stage_candidates

    result = stage_candidates(
        repository.root,
        "probeing",
        [IngestItem(title=title, body=body, external_ref=f"probe:{title}", metadata=metadata)],
        proposal_id="p-probe-0001",
        source="probe",
    )
    (identifier,) = result.staged
    return repository.root / "_candidates" / "probeing" / f"{identifier}.json"


def _json_record(path: Path, **changes: object) -> Path:
    record = json.loads(path.read_text(encoding="utf-8"))
    record.update(changes)
    path.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    return path


# I-1: an unlistable default bm25s directory fails closed.


def test_unlistable_bm25s_directory_fails_the_step_and_residue(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    directory = cascade.bm25s_index_dir(repository.root)
    build = directory / "idx-one"
    build.mkdir(parents=True)
    (build / "docs.json").write_text(json.dumps({"ids": [TARGET, OTHER]}))
    directory.chmod(0o300)  # can traverse, cannot list (e.g. a build left by another user)
    try:
        result = runner.invoke(app, ["delete", TARGET, "--apply", "-r", str(repository.root)])
        assert result.exit_code == 0, result.output
        assert "bm25s" in result.stderr and "memfw forget residue" in result.stderr
        assert str(tmp_path) not in result.stderr
        report = projection_residue(repository.root, TARGET, home=home)
        residue = runner.invoke(app, ["forget", "residue", TARGET, "-r", str(repository.root)])
    finally:
        directory.chmod(0o755)
    bm25s = _checks(report, "bm25s")
    assert bm25s == [
        {
            "store": "bm25s",
            "present": True,
            "rows": {},
            "residue": True,
            "retained": False,
            "origin": "default",
            "error": "unreadable",
            "reason": "permission_denied",
            "remedy": "rebuild the bm25s projection",
        }
    ]
    assert report["clean"] is False and "bm25s" in report["residue"]
    assert residue.exit_code == 1, residue.output


def test_an_empty_bm25s_directory_is_clean(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    cascade.bm25s_index_dir(repository.root).mkdir(parents=True)
    with cascade.collect_failures() as failed:
        repository.delete(TARGET)
    assert failed == set()
    report = projection_residue(repository.root, TARGET, home=home)
    assert _checks(report, "bm25s") == [
        {
            "store": "bm25s",
            "present": False,
            "rows": {},
            "residue": False,
            "retained": False,
            "origin": "default",
        }
    ]
    assert report["clean"] is True, report


def test_bm25s_docs_with_the_wrong_shape_is_unreadable(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    repository.delete(TARGET)
    build = cascade.bm25s_index_dir(repository.root) / "idx-odd"
    build.mkdir(parents=True)
    (build / "docs.json").write_text(json.dumps({"id": [[TARGET]]}))  # valid JSON, wrong shape
    report = projection_residue(repository.root, TARGET, home=home)
    assert _checks(report, "bm25s")[0]["error"] == "unreadable"
    assert report["clean"] is False


# I-2: JSON candidates follow the Markdown rules and are marked too.


def test_staged_json_digest_matches_the_staging_writer() -> None:
    from memfw.ports import IngestItem
    from memfw.ports.staging import content_sha256

    item = IngestItem(title="t ü", body="b", external_ref="x:1", metadata={"b": 1, "a": "z"})
    payload = {"title": item.title, "body": item.body, "metadata": dict(item.metadata)}
    assert cascade.staged_record_digest(payload) == content_sha256(item)


def test_staged_json_candidates_are_marked_like_markdown(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    by_metadata = _stage_json(repository, "meta ref", "plain body", {"source_ref": f"mem:{TARGET}"})
    # A wiki page candidate: the reference sits inside the canonical page JSON body.
    page = json.dumps({"sources": [{"ref": f"mem:{TARGET}"}], "claims": ["synthetic"]})
    by_body = _stage_json(repository, "wiki page k1", page, {"kind": "page"})
    unknown = _json_record(
        _stage_json(repository, "draft", f"see mem:{TARGET}", {}), status="proposed"
    )
    settled = _json_record(
        _stage_json(repository, "approved", f"see mem:{TARGET}", {}), status="approved"
    )
    unrelated = _stage_json(repository, "other", f"see mem:{OTHER} and mem:{TARGET}-2", {})
    untouched = {path: path.read_bytes() for path in (settled, unrelated)}
    digests = {
        path: json.loads(path.read_text())["content_sha256"]
        for path in (by_metadata, by_body, unknown)
    }

    with cascade.collect_failures() as failed:
        repository.delete(TARGET)

    assert failed == set()
    for path, digest in digests.items():
        record = json.loads(path.read_text(encoding="utf-8"))
        assert record["status"] == cascade.TARGET_DELETED, path.name
        assert record[cascade.TARGET_DELETED_KEY] == [TARGET]
        assert record["content_sha256"] == digest == cascade.staged_record_digest(record)
    assert {path: path.read_bytes() for path in untouched} == untouched
    report = projection_residue(repository.root, TARGET, home=home)
    assert _checks(report, "candidates")[0]["rows"] == {"pending": 0, "marked": 3, "unreadable": 0}
    assert report["clean"] is True, report


def test_residue_counts_staged_json_as_pending(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    repository.delete(TARGET)
    _stage_json(repository, "late", "plain body", {"source_ref": f"mem:{TARGET}"})
    page = json.dumps({"sources": [{"ref": f"mem:{TARGET}"}]})
    _stage_json(repository, "late page", page, {})
    # r3 (I-2): the writer's top-level ``staged`` decides; a conflicting
    # ``metadata.status`` no longer settles the record (pending, fail closed).
    nested = _stage_json(repository, "nested conflict", "x", {"source_ref": f"mem:{TARGET}"})
    _json_record(nested, metadata={"source_ref": f"mem:{TARGET}", "status": "rejected"})
    # Without a top-level ``status`` the metadata one is still read.
    bare = repository.root / "_candidates" / "probeing" / "bare.json"
    bare.write_text(json.dumps({"metadata": {"status": "rejected"}, "body": f"mem:{TARGET}"}))
    report = projection_residue(repository.root, TARGET, home=home)
    assert _checks(report, "candidates")[0]["rows"] == {"pending": 3, "marked": 0, "unreadable": 0}
    assert report["clean"] is False


def test_json_that_cannot_be_marked_fails_the_step(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    tampered = _json_record(
        _stage_json(repository, "tampered", "body", {"source_ref": f"mem:{TARGET}"}),
        body="changed body",
    )
    pack = repository.root / "_candidates" / "consolidate" / "consolidate-1.json"
    pack.parent.mkdir(parents=True)
    pack.write_text(json.dumps({"candidates": [{"id": TARGET}], "authority": False}))
    before = {path: path.read_bytes() for path in (tampered, pack)}

    result = runner.invoke(app, ["delete", TARGET, "--apply", "-r", str(repository.root)])

    assert result.exit_code == 0, result.output
    assert "candidates" in result.stderr and str(tmp_path) not in result.stderr
    assert {path: path.read_bytes() for path in before} == before
    report = projection_residue(repository.root, TARGET, home=home)
    assert _checks(report, "candidates")[0]["rows"] == {"pending": 2, "marked": 0, "unreadable": 0}


# M-3: a Markdown candidate that cannot be marked is reported on stderr.


def test_markdown_candidate_that_cannot_be_marked_warns(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    tampered = _candidate(repository, "c-bad", [TARGET], "body")
    tampered.write_text(tampered.read_text().replace("body\n", "changed body\n"))
    _candidate(repository, "c-good", [TARGET], "good body")
    result = runner.invoke(app, ["delete", TARGET, "--apply", "-r", str(repository.root)])
    assert result.exit_code == 0, result.output
    assert result.stderr.count("\n") == 1 and "(candidates)" in result.stderr
    good = repository.root / "_candidates" / "remember" / "c-good.md"
    assert read_candidate(good).status == cascade.TARGET_DELETED


# I-3: vectors after a lexical-only rebuild.


def _semantic(repository: Repository, path: Path, *, owners: bool = True) -> None:
    from memfw.notes.index import HashEmbeddingProvider

    index = RelatedIndex(path)
    index.rebuild_memory(repository)
    index.build_semantic(HashEmbeddingProvider(8), record_owners=owners)


def _embeddings(path: Path) -> dict[int, bytes]:
    import sqlite_vec

    with closing(sqlite3.connect(path)) as connection:
        connection.enable_load_extension(True)
        sqlite_vec.load(connection)
        rows = connection.execute("SELECT rowid, embedding FROM related_vectors").fetchall()
    return {int(rowid): bytes(blob) for rowid, blob in rows}


def _vector_rowids(path: Path) -> set[int]:
    with closing(sqlite3.connect(path)) as connection:
        return {int(r[0]) for r in connection.execute("SELECT rowid FROM related_vectors_rowids")}


def test_vectors_misaligned_by_a_lexical_rebuild_drop_the_file(tmp_path: Path, home: Path) -> None:
    pytest.importorskip("sqlite_vec")
    repository = _vault(tmp_path)
    related = repository.root / cascade.RELATED_DEFAULT
    _semantic(repository, related, owners=False)  # no owner rows (switch off, older file)
    assert _vector_rowids(related) == {1, 2}
    # A memory that sorts first, then a rebuild without embeddings: rowids move.
    repository.add("Aaa note", "aaa body keyword", memory_id="mem-aaa")
    RelatedIndex(related).rebuild_memory(repository)
    assert _count(related, "SELECT COUNT(*) FROM related_items", ()) == 3
    assert _vector_rowids(related) == {1, 2}

    with cascade.collect_failures() as failed:
        repository.delete(TARGET)

    assert failed == set()
    assert not related.exists()  # cannot tell which vector was the target's
    assert projection_residue(repository.root, TARGET, home=home)["clean"] is True


def test_owned_vectors_survive_a_renumbering_rebuild(tmp_path: Path, home: Path) -> None:
    """Audit pre-review I-A: equal rowid sets, every item shifted by one."""

    pytest.importorskip("sqlite_vec")
    repository = Repository(tmp_path / "vault")
    repository.init()
    for memory_id in ("mem-a1", "mem-b2", "mem-c3", "mem-d4"):
        repository.add(f"Note {memory_id}", f"body {memory_id} widgets", memory_id=memory_id)
    related = repository.root / cascade.RELATED_DEFAULT
    _semantic(repository, related)
    before = _embeddings(related)
    owner_of = {
        memory_id: rowid
        for rowid, memory_id in sqlite3.connect(related).execute(
            "SELECT rowid, id FROM related_items"
        )
    }
    # Supersede mem-a1 by a memory that sorts last; a lexical rebuild renumbers 1..4.
    repository.supersede("mem-a1", "Note z9", "body z9 widgets", memory_id_new="mem-z9")
    RelatedIndex(related).rebuild_memory(repository)
    assert _vector_rowids(related) == {1, 2, 3, 4}
    assert _count(related, "SELECT rowid FROM related_items WHERE id = 'mem-c3'", ()) == 2

    with cascade.collect_failures() as failed:
        repository.delete("mem-c3")

    assert failed == set()
    after = _embeddings(related)
    assert before[owner_of["mem-c3"]] not in after.values()  # its own vector is gone
    assert after == {k: v for k, v in before.items() if k != owner_of["mem-c3"]}
    report = projection_residue(repository.root, "mem-c3", home=home)
    assert _checks(report, "related")[0]["rows"]["related_vectors"] == 0
    assert report["clean"] is True, report


def test_stale_owner_rows_drop_the_file(tmp_path: Path, home: Path) -> None:
    pytest.importorskip("sqlite_vec")
    repository = _vault(tmp_path)
    related = repository.root / cascade.RELATED_DEFAULT
    _semantic(repository, related)
    import sqlite_vec

    # Vectors rewritten by a writer that did not record owners: the owner rows
    # no longer describe the stored vectors.
    with closing(sqlite3.connect(related)) as connection, connection:
        connection.enable_load_extension(True)
        sqlite_vec.load(connection)
        connection.execute(
            "UPDATE related_vectors SET embedding = ? WHERE rowid = 1", (json.dumps([0.5] * 8),)
        )
    repository.delete(TARGET)
    assert not related.exists()


def test_aligned_vectors_are_deleted_row_by_row(tmp_path: Path, home: Path) -> None:
    pytest.importorskip("sqlite_vec")
    repository = _vault(tmp_path)
    related = repository.root / cascade.RELATED_DEFAULT
    _semantic(repository, related)
    target_rowid = _count(related, "SELECT rowid FROM related_items WHERE id = ?", (TARGET,))
    repository.delete(TARGET)
    assert related.exists()
    remaining = _vector_rowids(related)
    assert target_rowid not in remaining and len(remaining) == 1
    report = projection_residue(repository.root, TARGET, home=home)
    assert _checks(report, "related")[0]["rows"]["related_vectors"] == 0
    assert report["clean"] is True, report


def test_residue_reports_vectors_without_an_item(tmp_path: Path, home: Path) -> None:
    pytest.importorskip("sqlite_vec")
    repository = _vault(tmp_path, switch=False)
    related = repository.root / cascade.RELATED_DEFAULT
    _semantic(repository, related, owners=False)
    repository.delete(TARGET)  # switch off: nothing cascades
    RelatedIndex(related).rebuild_memory(repository)  # lexical rebuild: one item, two vectors
    _set_switch(repository, True)
    report = projection_residue(repository.root, TARGET, home=home)
    related_check = _checks(report, "related")[0]
    # Vectors with no owner rows cannot be told apart from the target's.
    assert related_check["rows"] == {"related_items": 0, "related_edges": 0, "related_vectors": 2}
    assert related_check["residue"] is True and report["clean"] is False


# I-4: the catalog's meta input row.


def test_catalog_meta_input_row_is_deleted(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    catalog = _catalog(repository)
    sql = "SELECT COUNT(*) FROM meta WHERE key = ?"
    assert _count(catalog, sql, (f"input:mem:{TARGET}",)) == 1
    repository.delete(TARGET)
    assert _count(catalog, sql, (f"input:mem:{TARGET}",)) == 0
    assert _count(catalog, sql, (f"input:mem:{OTHER}",)) == 1
    report = projection_residue(repository.root, TARGET, home=home)
    rows = _checks(report, "catalog")[0]["rows"]
    assert rows == {"objects": 0, "links": 0, "tombstones": 0, "meta": 0, "legacy_ids": 0}
    assert report["clean"] is True, report
    # The next build still works on the edited catalog.
    _catalog(repository)


def test_residue_reports_a_leftover_catalog_meta_row(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path, switch=False)
    catalog = _catalog(repository)
    repository.delete(TARGET)
    with closing(sqlite3.connect(catalog)) as connection, connection:
        ref = f"mem:{TARGET}"
        connection.execute("DELETE FROM links WHERE src = ? OR dst = ?", (ref, ref))
        connection.execute("DELETE FROM objects WHERE ref = ?", (ref,))
    _set_switch(repository, True)
    report = projection_residue(repository.root, TARGET, home=home)
    check = _checks(report, "catalog")[0]
    assert check["rows"]["meta"] == 1 and check["rows"]["objects"] == 0
    assert check["residue"] is True


# I-5: malformed candidates never hang a committed delete or crash residue.

_MALFORMED = {
    "cycle.md": b"---\ntitle: t\nrelated: &a [*a]\n---\nbody\n",
    "bomb.md": (
        b"---\ntitle: t\n"
        + b"a: &a [x, x, x, x, x, x, x, x, x]\n"
        + b"".join(
            f"{chr(98 + i)}: &{chr(98 + i)} [{', '.join(['*' + chr(97 + i)] * 9)}]\n".encode()
            for i in range(8)
        )
        + b"related: [*i]\n---\nbody\n"
    ),
    "deep.json": b"[" * 200_000 + b"]" * 200_000,
    "merge.md": (
        b"---\ntitle: t\na0: &a0 {k0: x}\n"
        + b"".join(
            f"a{i}: &a{i} {{<<: [*a{i - 1}, *a{i - 1}], k{i}: x}}\n".encode() for i in range(1, 40)
        )
        + b"related: [*a39]\n---\nbody\n"
    ),
    "huge.md": b"---\ntitle: t\nrelated: [mem-target]\n---\n" + b"x" * (5 * 1024 * 1024),
}


@pytest.mark.parametrize("name", sorted(_MALFORMED))
def test_malformed_candidates_are_unreadable_not_fatal(
    tmp_path: Path, home: Path, name: str
) -> None:
    repository = _vault(tmp_path)
    directory = repository.root / "_candidates" / "remember"
    directory.mkdir(parents=True)
    (directory / name).write_bytes(_MALFORMED[name])
    good = _candidate(repository, "c-good", [TARGET], "good body")
    root = str(repository.root)

    deleted = _memfw_cli(home, "delete", TARGET, "-r", root, "--apply", timeout=90)

    assert deleted.returncode == 0, deleted.stderr[-2000:]
    assert "(candidates)" in deleted.stderr and root not in deleted.stderr
    assert not (repository.root / ".pending.json").exists()
    assert read_candidate(good).status == cascade.TARGET_DELETED
    residue = _memfw_cli(home, "forget", "residue", TARGET, "-r", root, timeout=90)
    assert residue.returncode == 1, residue.stderr[-2000:]
    report = json.loads(residue.stdout)
    candidates = _checks(report, "candidates")[0]
    assert candidates["error"] == "unreadable" and candidates["residue"] is True
    assert candidates["rows"]["unreadable"] == 1
    assert candidates["reason"] == "parse_error"
    _residue_warning(residue.stderr, "candidates: parse_error", forbidden=(root,))


def test_bounded_walk_refuses_cycles_and_bombs() -> None:
    cyclic: list[object] = []
    cyclic.append(cyclic)
    with pytest.raises(cascade.CandidateUnreadable):
        cascade.check_bounded(cyclic)
    layer: list[object] = ["x"] * 10
    for _ in range(8):
        layer = [layer] * 10  # shared, like YAML aliases: 10**8 nodes expanded
    with pytest.raises(cascade.CandidateUnreadable):
        cascade.check_bounded(layer)
    assert cascade.check_bounded({"a": [1, 2, {"b": "c"}]}) == 6  # 3 containers, 3 scalars
    assert cascade.references(cyclic, TARGET) is False  # terminates
    assert cascade.references({"metadata": {f"mem:{TARGET}": 1}}, TARGET) is True  # keys too


# M-1: recovery of an interrupted delete replays the cascade.


@pytest.mark.parametrize("operation", ["delete", "decide_proposal"])
def test_recovery_replays_the_cascade(tmp_path: Path, home: Path, operation: str) -> None:
    repository = _vault(tmp_path)
    related = _related(repository)
    script = (
        "import os, sys\n"
        "from memfw.core.repository import Repository\n"
        "from memfw.storage import cascade\n"
        "cascade._STEP_HOOK = lambda name: os._exit(9) if name == 'related' else None\n"
        "Repository(sys.argv[1]).delete(sys.argv[2])\n"
    )
    env = {k: v for k, v in os.environ.items() if k.lower() not in _PROXY_VARIABLES}
    env["HOME"] = str(home)
    crashed = subprocess.run(
        [sys.executable, "-c", script, str(repository.root), TARGET],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert crashed.returncode == 9, crashed.stderr
    pending = repository.root / ".pending.json"
    assert pending.exists()
    assert _count(related, "SELECT COUNT(*) FROM related_items WHERE id = ?", (TARGET,)) == 1
    if operation != "delete":
        # The same committed DELETE inside another operation (an approved
        # proposal records ``decide_proposal``): recovery keys on the event.
        manifest = json.loads(pending.read_text(encoding="utf-8"))
        manifest["operation"] = operation
        pending.write_text(json.dumps(manifest), encoding="utf-8")

    result = runner.invoke(app, ["recover", "-r", str(repository.root), "--apply"])

    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    assert not (repository.root / ".pending.json").exists()
    assert _count(related, "SELECT COUNT(*) FROM related_items WHERE id = ?", (TARGET,)) == 0
    assert _count(related, "SELECT COUNT(*) FROM related_items WHERE id = ?", (OTHER,)) == 1
    assert projection_residue(repository.root, TARGET, home=home)["clean"] is True


# M-5: a WAL checkpoint blocked by a reader fails the step.


def test_blocked_wal_checkpoint_fails_the_step(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    related = _related(repository)
    with closing(sqlite3.connect(related)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
    reader = sqlite3.connect(related)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM related_items").fetchone()
        with cascade.collect_failures() as failed:
            repository.delete(TARGET)
    finally:
        reader.close()
    assert failed == {"related"}


# M-6: a default path that is a symlink does not hide the registered real file.


def test_default_symlink_does_not_hide_the_registered_file(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    real = tmp_path / "elsewhere" / "related.sqlite"
    real.parent.mkdir()
    _related(repository, real)
    assert cascade.register_derived_store(repository.root, "related", real)
    os.symlink(real, repository.root / cascade.RELATED_DEFAULT)
    repository.delete(TARGET)
    assert _count(real, "SELECT COUNT(*) FROM related_items WHERE id = ?", (TARGET,)) == 0
    assert projection_residue(repository.root, TARGET, home=home)["clean"] is True


# M-7: --worker-state pointing at a directory.


def test_worker_state_directory_is_unreadable(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    repository.delete(TARGET)
    state = tmp_path / "state-dir"
    state.mkdir()
    report = projection_residue(repository.root, TARGET, home=home, worker_state=state)
    summaries = _checks(report, "summaries")[0]
    assert summaries["error"] == "unreadable" and summaries["residue"] is True
    assert report["clean"] is False


# M-8: failures are scoped to the caller, never kept process-wide.


def test_failures_are_scoped_to_the_collecting_block(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    _catalog(repository)

    def fail_catalog(name: str) -> None:
        if name == "catalog":
            raise RuntimeError("synthetic failure")

    cascade._STEP_HOOK = fail_catalog
    report = cascade.cascade_delete(repository.root, TARGET)  # no collector: report only
    assert report.failed == ["catalog"]
    with cascade.collect_failures() as later:
        pass
    assert later == set()
    seen: dict[str, set[str]] = {}

    def worker(name: str) -> None:
        with cascade.collect_failures() as mine:
            if name == "a":
                cascade.note_failure("related")
        seen[name] = mine

    threads = [threading.Thread(target=worker, args=(name,)) for name in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert seen == {"a": {"related"}, "b": set()}


# --- r3 (2026-12-08 audit I-1, I-2, M-1, M-2, M-3; rulings supplement 1-5) ----


def _one_line_warning(stderr: str, *stores: str, forbidden: tuple[str, ...]) -> None:
    lines = stderr.strip().splitlines()
    assert len(lines) == 1, stderr
    assert "Traceback" not in stderr and "memfw forget residue" in lines[0]
    for store in stores:
        assert store in lines[0], stderr
    for text in forbidden:
        assert text not in stderr


def _residue_warning(stderr: str, *pairs: str, forbidden: tuple[str, ...] = ()) -> None:
    """r4: residue prints exactly one stderr line naming ``store: reason`` pairs, no path."""

    lines = stderr.strip().splitlines()
    assert len(lines) == 1, stderr
    assert "Traceback" not in stderr and lines[0].startswith("warning: ")
    for pair in pairs:
        assert pair in lines[0], stderr
    for text in forbidden:
        assert text not in stderr
    assert "/" not in lines[0], stderr


def _registered_outside(tmp_path: Path, repository: Repository) -> tuple[Path, Path]:
    related_dir = tmp_path / "outside-related"
    catalog_dir = tmp_path / "outside-catalog"
    related_dir.mkdir()
    catalog_dir.mkdir()
    related = related_dir / "rel.sqlite"
    catalog = catalog_dir / "cat.sqlite3"
    root = str(repository.root)
    result = runner.invoke(app, ["memory-related-build", "-r", root, "--related-db", str(related)])
    assert result.exit_code == 0, result.output
    result = runner.invoke(app, ["catalog", "build", "--root", root, "--db", str(catalog)])
    assert result.exit_code == 0, result.output
    assert cascade.registered_stores(repository.root, "related") == [related]
    assert cascade.registered_stores(repository.root, "catalog") == [catalog]
    return related, catalog


def test_registered_store_in_an_unsearchable_directory_is_unverified(
    tmp_path: Path, home: Path
) -> None:
    """I-1: chmod 0 on the registered stores' directories fails closed, alike on 3.14 and 3.11."""

    repository = _vault(tmp_path)
    related, catalog = _registered_outside(tmp_path, repository)
    root = str(repository.root)
    for directory in (related.parent, catalog.parent):
        directory.chmod(0)
    try:
        deleted = _memfw_cli(home, "delete", TARGET, "-r", root, "--apply")
        residue = _memfw_cli(home, "forget", "residue", TARGET, "-r", root)
    finally:
        for directory in (related.parent, catalog.parent):
            directory.chmod(0o700)

    assert deleted.returncode == 0, deleted.stderr[-2000:]
    _one_line_warning(
        deleted.stderr, "related", "catalog", forbidden=(str(tmp_path), str(home), root)
    )
    assert residue.returncode == 1, residue.stderr[-2000:]
    _residue_warning(
        residue.stderr,
        "related: permission_denied",
        "catalog: permission_denied",
        forbidden=(str(tmp_path), str(home), root),
    )
    report = json.loads(residue.stdout)
    assert report["clean"] is False
    assert {"related", "catalog"} <= set(report["residue"])
    for store in ("related", "catalog"):
        unverified = [c for c in _checks(report, store) if c.get("error") == "unverified"]
        assert unverified == [
            {
                "store": store,
                "present": True,
                "rows": {},
                "residue": True,
                "retained": False,
                "origin": "registered",
                "error": "unverified",
                "reason": "permission_denied",
                "remedy": residue_remedy(store),
            }
        ]
    assert str(tmp_path) not in residue.stdout
    # Access restored: the rows are still there (the delete could not reach them).
    assert _count(related, "SELECT COUNT(*) FROM related_items WHERE id = ?", (TARGET,)) == 1
    again = projection_residue(repository.root, TARGET, home=home)
    assert {"related", "catalog"} <= set(again["residue"])
    assert all(c.get("error") is None for c in again["checks"] if c["store"] == "related")


def residue_remedy(store: str) -> str:
    from memfw.curation.residue import REMEDIES

    return REMEDIES[store]


def test_registered_store_that_is_simply_gone_is_clean(tmp_path: Path, home: Path) -> None:
    """I-1 control: ENOENT stays "no file" (placeholder, no error)."""

    repository = _vault(tmp_path)
    related, catalog = _registered_outside(tmp_path, repository)
    related.unlink()
    catalog.unlink()
    with cascade.collect_failures() as failed:
        repository.delete(TARGET)
    assert failed == set()
    report = projection_residue(repository.root, TARGET, home=home)
    for store in ("related", "catalog"):
        (check,) = _checks(report, store)
        assert check["present"] is False and "error" not in check and check["residue"] is False
    assert report["clean"] is True, report


def test_probe_maps_errors_to_fixed_reason_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I-1: EACCES/EPERM -> permission_denied, any other OSError (EIO) -> os_error."""

    import errno

    present = tmp_path / "store.sqlite"
    present.write_bytes(b"")
    assert cascade.probe(present) == cascade.PROBE_FILE
    assert cascade.probe(tmp_path / "nope" / "x") == cascade.PROBE_MISSING
    assert cascade.probe(tmp_path) == cascade.PROBE_OTHER
    real_lstat = os.lstat

    def failing(code: int) -> object:
        def lstat(path: object, *args: object, **kwargs: object) -> os.stat_result:
            if str(path) == str(present):
                raise OSError(code, os.strerror(code))
            return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

        return lstat

    for code, reason in (
        (errno.EACCES, "permission_denied"),
        (errno.EPERM, "permission_denied"),
        (errno.EIO, "os_error"),
        (errno.ESTALE, "os_error"),
    ):
        monkeypatch.setattr(cascade.os, "lstat", failing(code))
        assert cascade.probe(present) == reason
        assert cascade.inaccessible(reason)
    assert set(cascade.REASONS) == {"permission_denied", "os_error", "parse_error"}


@pytest.mark.parametrize(
    ("variant", "reason"),
    [("mode0", "permission_denied"), ("notjson", "parse_error"), ("array", "parse_error"),
     ("directory", "os_error")],
)
def test_unusable_registry_fails_closed(
    tmp_path: Path, home: Path, variant: str, reason: str
) -> None:
    """Supplement 4: a registry that cannot be read or parsed is not "no registry"."""

    repository = _vault(tmp_path)
    related, catalog = _registered_outside(tmp_path, repository)
    registry = cascade.registry_path(repository.root)
    if variant == "mode0":
        registry.chmod(0)
    elif variant == "notjson":
        registry.write_text("{not json")
    elif variant == "array":
        registry.write_text("[]")
    else:
        registry.unlink()
        registry.mkdir()
    root = str(repository.root)
    try:
        deleted = _memfw_cli(home, "delete", TARGET, "-r", root, "--apply")
        residue = _memfw_cli(home, "forget", "residue", TARGET, "-r", root)
    finally:
        if variant == "mode0":
            registry.chmod(0o600)

    assert deleted.returncode == 0, deleted.stderr[-2000:]
    _one_line_warning(deleted.stderr, "related", "catalog", forbidden=(str(tmp_path), root))
    assert residue.returncode == 1, residue.stderr[-2000:]
    _residue_warning(
        residue.stderr, f"related: {reason}", f"catalog: {reason}", forbidden=(str(tmp_path), root)
    )
    report = json.loads(residue.stdout)
    assert report["clean"] is False and {"related", "catalog"} <= set(report["residue"])
    for store in ("related", "catalog"):
        unverified = [c for c in _checks(report, store) if c.get("error") == "unverified"]
        assert [(c["origin"], c["reason"], c["residue"]) for c in unverified] == [
            ("registered", reason, True)
        ]


def _staged_with(
    repository: Repository, title: str, top: object, nested: object
) -> Path:
    """A staging-writer JSON record (valid content_sha256) with a top-level and a
    ``metadata.status`` (``nested``), referencing the target in its metadata."""

    path = _stage_json(
        repository, title, "plain body", {"source_ref": f"mem:{TARGET}", "status": nested}
    )
    return _json_record(path, status=top)


def test_json_top_level_status_wins_and_conflicts_are_pending(tmp_path: Path, home: Path) -> None:
    """I-2: metadata.status never settles a record whose top-level status says otherwise."""

    repository = _vault(tmp_path)
    for top, nested in (
        ("staged", "approved"), ("staged", "deployed"), ("staged", "rejected"),
        ("approved", "pending"),
    ):
        _staged_with(repository, f"{top}-{nested}", top, nested)
    # Residue before the cascade (the switch was off when the memory was deleted).
    _set_switch(repository, False)
    repository.delete(TARGET)
    _set_switch(repository, True)
    report = projection_residue(repository.root, TARGET, home=home)
    assert _checks(report, "candidates")[0]["rows"] == {"pending": 4, "marked": 0, "unreadable": 0}
    assert report["clean"] is False


def test_json_status_conflicts_are_marked_by_the_cascade(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    paths = [
        _staged_with(repository, "staged-approved", "staged", "approved"),
        _staged_with(repository, "staged-deployed", "staged", "deployed"),
        _staged_with(repository, "staged-rejected", "staged", "rejected"),
        _staged_with(repository, "approved-pending", "approved", "pending"),
    ]
    settled = _staged_with(repository, "approved-approved", "approved", "approved")
    settled_bytes = settled.read_bytes()
    with cascade.collect_failures() as failed:
        repository.delete(TARGET)
    assert failed == set()
    for path in paths:
        record = json.loads(path.read_text(encoding="utf-8"))
        assert record["status"] == cascade.TARGET_DELETED, path.name
        assert record[cascade.TARGET_DELETED_KEY] == [TARGET]
        assert record["content_sha256"] == cascade.staged_record_digest(record)
    assert settled.read_bytes() == settled_bytes
    report = projection_residue(repository.root, TARGET, home=home)
    assert _checks(report, "candidates")[0]["rows"] == {"pending": 0, "marked": 4, "unreadable": 0}
    assert report["clean"] is True, report


def _md_candidate(
    repository: Repository, name: str, body: str, **header: object
) -> Path:
    import yaml

    directory = repository.root / "_candidates" / "remember"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.md"
    fields: dict[str, object] = {
        "title": f"candidate {name}",
        "source": "remember",
        "proposal_id": f"prop-{name}",
        "content_hash": body_content_hash(body),
        "recorded_at": "2099-01-01T00:00:00+00:00",
    }
    fields.update(header)
    path.write_text(f"---\n{yaml.safe_dump(fields, sort_keys=False)}---\n{body}\n", "utf-8")
    return path


def test_markdown_top_level_status_wins_and_conflicts_are_pending(
    tmp_path: Path, home: Path
) -> None:
    """Supplement 3: the JSON rule applies to Markdown frontmatter too."""

    repository = _vault(tmp_path)
    conflicts = [
        _md_candidate(
            repository, f"md-{nested}", "body", related=[TARGET], status="staged",
            metadata={"status": nested},
        )
        for nested in ("approved", "deployed", "rejected")
    ]
    reverse = _md_candidate(
        repository, "md-reverse", "body", related=[TARGET], status="approved",
        metadata={"status": "pending"},
    )
    agreeing = _md_candidate(
        repository, "md-settled", "body", related=[TARGET], status="approved",
        metadata={"status": "approved"},
    )
    agreeing_bytes = agreeing.read_bytes()
    _set_switch(repository, False)
    repository.delete(TARGET)
    _set_switch(repository, True)
    report = projection_residue(repository.root, TARGET, home=home)
    assert _checks(report, "candidates")[0]["rows"] == {"pending": 4, "marked": 0, "unreadable": 0}

    with cascade.collect_failures() as failed:
        cascade.cascade_delete(repository.root, TARGET, home=home)
    assert failed == set()
    for path in [*conflicts, reverse]:
        assert read_candidate(path).status == cascade.TARGET_DELETED, path.name
    assert agreeing.read_bytes() == agreeing_bytes
    report = projection_residue(repository.root, TARGET, home=home)
    assert _checks(report, "candidates")[0]["rows"] == {"pending": 0, "marked": 4, "unreadable": 0}
    assert report["clean"] is True, report


def test_a_mark_for_another_memory_does_not_settle_the_candidate(
    tmp_path: Path, home: Path
) -> None:
    """Supplement 5: only a ``target_deleted`` list naming the id counts as marked."""

    repository = _vault(tmp_path)
    record = _stage_json(repository, "marked-other", f"see mem:{TARGET}", {})
    _json_record(record, status=cascade.TARGET_DELETED, target_deleted=[OTHER])
    empty = _stage_json(repository, "marked-empty", f"see mem:{TARGET}", {})
    _json_record(empty, status=cascade.TARGET_DELETED, target_deleted=[])
    markdown = _md_candidate(
        repository, "md-marked-other", "body", related=[TARGET],
        status=cascade.TARGET_DELETED, target_deleted=[OTHER],
    )
    _set_switch(repository, False)
    repository.delete(TARGET)
    _set_switch(repository, True)
    report = projection_residue(repository.root, TARGET, home=home)
    assert _checks(report, "candidates")[0]["rows"] == {"pending": 3, "marked": 0, "unreadable": 0}
    assert report["clean"] is False

    with cascade.collect_failures() as failed:
        cascade.cascade_delete(repository.root, TARGET, home=home)
    assert failed == set()
    assert json.loads(record.read_text())[cascade.TARGET_DELETED_KEY] == [OTHER, TARGET]
    assert json.loads(empty.read_text())[cascade.TARGET_DELETED_KEY] == [TARGET]
    assert read_candidate(markdown).frontmatter[cascade.TARGET_DELETED_KEY] == [OTHER, TARGET]
    report = projection_residue(repository.root, TARGET, home=home)
    assert _checks(report, "candidates")[0]["rows"] == {"pending": 0, "marked": 3, "unreadable": 0}


def test_frontmatter_strings_that_name_the_memory_are_references(
    tmp_path: Path, home: Path
) -> None:
    """M-1: ``mem:<id>`` inside a frontmatter string is a reference (as in JSON)."""

    repository = _vault(tmp_path)
    paths = [
        _md_candidate(repository, "fm-title", "body", title=f"Follow-up on mem:{TARGET}"),
        _md_candidate(repository, "fm-list", "body", related=f"mem:{TARGET}, mem:{OTHER}"),
        _md_candidate(repository, "fm-nested", "body", evidence=[{"ref": f"mem:{TARGET}#L3"}]),
    ]
    unrelated = _md_candidate(repository, "fm-other", "body", title=f"on mem:{TARGET}-2")
    unrelated_bytes = unrelated.read_bytes()
    with cascade.collect_failures() as failed:
        repository.delete(TARGET)
    assert failed == set()
    for path in paths:
        assert read_candidate(path).status == cascade.TARGET_DELETED, path.name
    assert unrelated.read_bytes() == unrelated_bytes
    report = projection_residue(repository.root, TARGET, home=home)
    assert _checks(report, "candidates")[0]["rows"] == {"pending": 0, "marked": 3, "unreadable": 0}


@pytest.mark.parametrize("variant", ["lists-target", "no-docs", "lists-other"])
def test_leftover_temporary_bm25s_build_is_reported_not_removed(
    tmp_path: Path, home: Path, variant: str
) -> None:
    """M-2: a ``.tmp-*`` directory a killed build left is reported, never removed."""

    repository = _vault(tmp_path)
    temporary = cascade.bm25s_index_dir(repository.root) / ".tmp-k1ll3d"
    temporary.mkdir(parents=True)
    (temporary / "vocab.index.json").write_text("{}")
    if variant != "no-docs":
        listed = [TARGET, OTHER] if variant == "lists-target" else [OTHER]
        (temporary / "docs.json").write_text(json.dumps({"ids": listed, "tenants": ["", ""]}))
    before = {path.name: path.read_bytes() for path in temporary.iterdir()}

    result = runner.invoke(app, ["delete", TARGET, "--apply", "-r", str(repository.root)])
    assert result.exit_code == 0, result.output
    report = projection_residue(repository.root, TARGET, home=home)

    assert {path.name: path.read_bytes() for path in temporary.iterdir()} == before
    (check,) = _checks(report, "bm25s")
    if variant == "lists-other":
        assert check["residue"] is False and check["rows"] == {"memory_id": 0}
        assert report["clean"] is True, report
        assert result.stderr == ""
        return
    assert "bm25s" in result.stderr and str(tmp_path) not in result.stderr
    assert check["residue"] is True and check["origin"] == "default"
    # Audit g3-r5 M-1: steps that can be carried out (no build running, then delete).
    remedy = check["remedy"]
    assert remedy.index("no bm25s build is running") < remedy.index("delete that directory")
    if variant == "no-docs":
        assert check["error"] == "unreadable"
    else:
        assert check["rows"] == {"memory_id": 1} and "error" not in check
    assert report["clean"] is False and "bm25s" in report["residue"]


def _case_insensitive(directory: Path) -> bool:
    probe = directory / "CaseProbe"
    probe.mkdir()
    try:
        return (directory / "caseprobe").exists()
    finally:
        probe.rmdir()


def test_vault_spelled_in_another_case_shares_one_key(tmp_path: Path, home: Path) -> None:
    """M-3 / supplement 1: the bm25s adapter, the registry and the cascade key the
    vault by its stored spelling, so another letter case is the same vault."""

    if not _case_insensitive(tmp_path):
        skip_or_fail_case_insensitive(
            "the file system is case-sensitive: one spelling per directory"
        )
    from memfw_adapter_bm25s import store as bm25s_store
    from memfw_adapter_bm25s.provider import factory

    repository = Repository(tmp_path / "CaseVault")
    repository.init()
    repository.config_path.write_text(
        repository.config_path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )
    repository.add("Target note", "target body keyword", memory_id=TARGET)
    repository.add("Other note", "other body keyword", memory_id=OTHER)
    lower = tmp_path / "casevault"
    upper = tmp_path / "CASEVAULT"
    assert local_data.vault_key(lower) == local_data.vault_key(repository.root)
    assert bm25s_store.vault_key(lower) == local_data.vault_key(repository.root)

    factory({"vault": str(lower), "clearance": "public,shared"}).status()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    related = outside / "related.sqlite"
    result = runner.invoke(app, ["memory-related-build", "-r", str(upper), "--related-db",
                                 str(related)])
    assert result.exit_code == 0, result.output

    with cascade.collect_failures() as failed:
        Repository(repository.root).delete(TARGET)
    assert failed == set()
    data = home / cascade.BM25S_DATA_DIR
    assert len(list(data.iterdir())) == 1
    for build in cascade.bm25s_builds(repository.root):
        assert cascade.bm25s_build_lists(build, TARGET) is False
    assert _count(related, "SELECT COUNT(*) FROM related_items WHERE id = ?", (TARGET,)) == 0
    report = projection_residue(upper, TARGET, home=home)
    assert all(c["residue"] is False for c in _checks(report, "bm25s")), report
    assert report["clean"] is True, report


def test_canonical_spelling_keeps_the_earlier_key(tmp_path: Path) -> None:
    """Supplement 1 guard: a vault named in its stored spelling keeps its key."""

    from memfw_adapter_bm25s import store as bm25s_store

    vault = tmp_path / "vault"
    vault.mkdir()
    resolved = str(vault.resolve())
    earlier = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:24]
    assert local_data.vault_key(vault) == earlier == bm25s_store.vault_key(vault)
    assert cascade.bm25s_index_dir(vault).name == earlier

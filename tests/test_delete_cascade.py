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
    cascade.take_failures()
    yield
    cascade._STEP_HOOK = None
    cascade.take_failures()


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
    assert cascade.take_failures() == set()

    report = projection_residue(repository.root, TARGET, home=home)
    assert report["state"] == "deleted"
    assert report["clean"] is True, report
    for store in ("related", "catalog", "bm25s", "candidates"):
        assert _checks(report, store), store
        assert all(c["residue"] is False for c in _checks(report, store)), report
    assert _checks(report, "candidates")[0]["rows"] == {"pending": 0, "marked": 1}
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
    assert candidates["rows"] == {"pending": 1, "marked": 1}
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
    assert _checks(report, "candidates")[0]["rows"] == {"pending": 2, "marked": 0}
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
    repository.delete(TARGET)
    assert _digest(foreign) == digest
    assert cascade.take_failures() == set()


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
    assert _checks(report, "candidates")[0]["rows"] == {"pending": 0, "marked": 0}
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

"""fix-delete-derived-cascade r4: one read helper for every residue/cascade read.

Audit g3-r3 found the same fail-open class a third time (a read that does
not succeed taken as "nothing there"). r4 routes every file-system read of
the cascade and of ``forget residue`` (switch on) through
``memfw.storage.derived_read``. These tests drive each read point with each
error class through public entry points only (``projection_residue``, the
CLI), so they run unchanged against r3 (where they fail) and r4, on py3.14
and py3.11.

Error classes: ``permission_denied`` (a PermissionError, on the file or on a
directory on the way), ``os_error`` (a symlink or a non-regular file where a
store belongs, other OS errors), ``parse_error`` (bytes that are not what the
writer writes). Default/registered store locations report ``unverified``;
explicit paths and content failures keep the baseline label ``unreadable``;
both carry the ``reason``. None of them may be reported clean.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.corroboration import projection_path as corroboration_path
from memfw.curation.residue import projection_residue
from memfw.index import MemoryIndex
from memfw.related import RelatedIndex
from memfw.storage import cascade
from memfw.usage import projection_path as usage_path
from tests._case_fs import skip_or_fail_case_insensitive

runner = CliRunner()

TARGET = "mem-target"
OTHER = "mem-other"
SECRET = "zebrafinquokkasecret"
GARBAGE = b"this is not what any memfw writer writes\x00\xff" * 64
_PROXY_VARIABLES = ("http_proxy", "https_proxy", "all_proxy")

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions enforced for a non-root user",
)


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


def _vault(tmp_path: Path) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.config_path.write_text(
        repository.config_path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )
    repository.add(
        "Target note", f"target body {SECRET} keyword shared", memory_id=TARGET, tags=["shared"]
    )
    repository.add("Other note", "other body keyword shared", memory_id=OTHER, tags=["shared"])
    MemoryIndex(repository.index_path).rebuild(repository)
    return repository


def _memfw_cli(home: Path, *args: str, timeout: float = 120) -> subprocess.CompletedProcess[str]:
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


def _checks(report: dict[str, object], store: str) -> list[dict[str, object]]:
    return [c for c in report["checks"] if c["store"] == store]  # type: ignore[index,union-attr]


def _sqlite(path: Path, table: str, column: str = "memory_id") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(f'CREATE TABLE "{table}" ({column} TEXT)')
        connection.execute(f'INSERT INTO "{table}" VALUES (?)', (TARGET,))
    return path


def _register(repository: Repository, kind: str, path: Path) -> None:
    assert cascade.register_derived_store(repository.root, kind, path)


def _delete(repository: Repository) -> None:
    result = runner.invoke(app, ["delete", TARGET, "--apply", "-r", str(repository.root)])
    assert result.exit_code == 0, result.output


def _related_store(repository: Repository, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    RelatedIndex(path).rebuild_memory(repository)
    return path


# --- the matrix: every read point x every error class -------------------------
#
# Each setup runs after the target was deleted (state "deleted"), breaks one
# read point, and returns (store, expected label, residue kwargs, cleanup).

Setup = Callable[[Path, Path, Repository], tuple[str, str, dict[str, object], Callable[[], None]]]


def _noop() -> None:
    return None


def _locked(path: Path, mode: int = 0) -> Callable[[], None]:
    path.chmod(mode)
    return lambda: path.chmod(0o700)


def _symlink_to(path: Path, target: Path) -> None:
    if path.exists() or path.is_symlink():
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)


def _registry_file(tmp_path: Path, home: Path, repository: Repository, reason: str):  # type: ignore[no-untyped-def]
    related = _related_store(repository, tmp_path / "outside" / "rel.sqlite")
    _register(repository, "related", related)
    registry = cascade.registry_path(repository.root)
    if reason == "permission_denied":
        registry.chmod(0)
        return "related", "unverified", {}, lambda: registry.chmod(0o600)
    if reason == "os_error":
        copy = tmp_path / "registry-copy.json"
        shutil.copyfile(registry, copy)
        _symlink_to(registry, copy)
        return "related", "unverified", {}, _noop
    registry.write_text("{not json")
    return "related", "unverified", {}, _noop


def _registry_entry(tmp_path: Path, home: Path, repository: Repository, reason: str):  # type: ignore[no-untyped-def]
    outside = tmp_path / "outside"
    related = _related_store(repository, outside / "rel.sqlite")
    registry = cascade.registry_path(repository.root)
    registry.parent.mkdir(parents=True, exist_ok=True)
    cleanup: Callable[[], None] = _noop
    if reason == "permission_denied":
        entry = str(related)
        cleanup = _locked(outside)
    elif reason == "os_error":
        # The entry's directory became a symlink (M-1: was dropped silently).
        moved = tmp_path / "moved"
        outside.rename(moved)
        outside.symlink_to(moved)
        entry = str(related)
    else:
        entry = str(related) + "\x00tail"  # M-2: a NUL byte aborted the cascade
    registry.write_text(
        json.dumps(
            {"format": cascade.REGISTRY_FORMAT, "stores": {"related": [entry], "catalog": []}}
        )
    )
    return "related", "unverified", {}, cleanup


def _default_store(name: str, store: str):  # type: ignore[no-untyped-def]
    def setup(tmp_path: Path, home: Path, repository: Repository, reason: str):  # type: ignore[no-untyped-def]
        path = repository.root / name
        if reason == "permission_denied":
            path.write_bytes(GARBAGE)
            return store, "unverified", {}, _locked(path)  # M-4: the file itself is 0000
        if reason == "os_error":
            # I-2: a symlink to an unregistered store outside the vault.
            outside = _related_store(repository, tmp_path / "elsewhere" / "rel.sqlite")
            _symlink_to(path, outside)
            return store, "unverified", {}, _noop
        path.write_bytes(GARBAGE)
        return store, "unreadable", {}, _noop

    return setup


def _registered_store(tmp_path: Path, home: Path, repository: Repository, reason: str):  # type: ignore[no-untyped-def]
    outside = tmp_path / "outside"
    related = _related_store(repository, outside / "rel.sqlite")
    _register(repository, "related", related)
    if reason == "permission_denied":
        return "related", "unverified", {}, _locked(outside)
    if reason == "os_error":
        related.unlink()
        related.mkdir()  # M-3: a directory where the store was
        return "related", "unverified", {}, _noop
    related.write_bytes(GARBAGE)
    return "related", "unreadable", {}, _noop


def _bm25s_dir(tmp_path: Path, home: Path, repository: Repository, reason: str):  # type: ignore[no-untyped-def]
    directory = cascade.bm25s_index_dir(repository.root, home=home)
    if reason == "permission_denied":
        (directory / "idx-one").mkdir(parents=True)
        return "bm25s", "unreadable", {}, _locked(directory, 0o300)
    if reason == "os_error":
        elsewhere = tmp_path / "elsewhere-bm25s"
        (elsewhere / "idx-one").mkdir(parents=True)
        (elsewhere / "idx-one" / "docs.json").write_text(json.dumps({"ids": [TARGET]}))
        _symlink_to(directory, elsewhere)
        return "bm25s", "unreadable", {}, _noop
    (directory / "idx-one").mkdir(parents=True)
    (directory / "idx-one" / "docs.json").write_bytes(GARBAGE)
    return "bm25s", "unreadable", {}, _noop


def _bm25s_docs(tmp_path: Path, home: Path, repository: Repository, reason: str):  # type: ignore[no-untyped-def]
    build = cascade.bm25s_index_dir(repository.root, home=home) / "idx-one"
    build.mkdir(parents=True)
    docs = build / "docs.json"
    if reason == "permission_denied":
        docs.write_text(json.dumps({"ids": [TARGET]}))
        return "bm25s", "unreadable", {}, _locked(docs)
    if reason == "os_error":
        docs.mkdir()
        return "bm25s", "unreadable", {}, _noop
    docs.write_text(json.dumps({"ids": "not a list"}))
    return "bm25s", "unreadable", {}, _noop


def _projection(kind: str):  # type: ignore[no-untyped-def]
    locate = corroboration_path if kind == "corroboration" else usage_path
    table = "mentions" if kind == "corroboration" else "used"

    def setup(tmp_path: Path, home: Path, repository: Repository, reason: str):  # type: ignore[no-untyped-def]
        path = locate(repository.root, home=home)
        if reason == "permission_denied":
            _sqlite(path, table)
            return kind, "unverified", {}, _locked(path)
        if reason == "os_error":
            outside = _sqlite(tmp_path / "elsewhere" / f"{kind}.sqlite3", table)
            _symlink_to(path, outside)
            return kind, "unverified", {}, _noop
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(GARBAGE)
        return kind, "unreadable", {}, _noop

    return setup


def _projection_dir(tmp_path: Path, home: Path, repository: Repository, reason: str):  # type: ignore[no-untyped-def]
    # M-5: the projection directory itself cannot be used (was a Click usage error).
    directory = usage_path(repository.root, home=home).parent
    directory.mkdir(parents=True, exist_ok=True)
    if reason == "permission_denied":
        return "usage", "unverified", {}, _locked(directory)
    shutil.rmtree(directory)
    elsewhere = tmp_path / "elsewhere-usage"
    elsewhere.mkdir()
    directory.symlink_to(elsewhere)
    return "usage", "unverified", {}, _noop


def _explicit_dir(store: str, option: str):  # type: ignore[no-untyped-def]
    def setup(tmp_path: Path, home: Path, repository: Repository, reason: str):  # type: ignore[no-untyped-def]
        parent = tmp_path / f"{store}-parent"
        directory = parent / "packs"
        directory.mkdir(parents=True)
        (directory / "pack.md").write_text(f"carries {TARGET}\n")
        value: object = (directory,) if option == "okf_exports" else directory
        if reason == "permission_denied":
            return store, "unreadable", {option: value}, _locked(parent)  # I-3
        target = tmp_path / f"{store}-real"
        directory.rename(target)
        directory.symlink_to(target)
        return store, "unreadable", {option: value}, _noop

    return setup


def _explicit_file(store: str, option: str, maker: Callable[[Path], Path]):  # type: ignore[no-untyped-def]
    def setup(tmp_path: Path, home: Path, repository: Repository, reason: str):  # type: ignore[no-untyped-def]
        parent = tmp_path / f"{store}-parent"
        path = maker(parent / "store")
        if reason == "permission_denied":
            return store, "unreadable", {option: path}, _locked(parent)  # I-3
        if reason == "os_error":
            path.unlink()
            path.mkdir()
            return store, "unreadable", {option: path}, _noop
        path.write_bytes(GARBAGE)
        return store, "unreadable", {option: path}, _noop

    return setup


def _candidates(tmp_path: Path, home: Path, repository: Repository, reason: str):  # type: ignore[no-untyped-def]
    base = repository.root / "_candidates"
    sub = base / "remember"
    sub.mkdir(parents=True, exist_ok=True)
    if reason == "permission_denied":
        (sub / "c.md").write_text(f"mem:{TARGET}\n")
        return "candidates", "unreadable", {}, _locked(sub)
    if reason == "os_error":
        elsewhere = tmp_path / "elsewhere-candidates"
        shutil.move(str(base), elsewhere)
        base.symlink_to(elsewhere)
        return "candidates", "unreadable", {}, _noop
    (sub / "huge.md").write_bytes(b"x" * (cascade.CANDIDATE_MAX_BYTES + 16))
    return "candidates", "unreadable", {}, _noop


def _index(tmp_path: Path, home: Path, repository: Repository, reason: str):  # type: ignore[no-untyped-def]
    path = repository.index_path
    path.write_bytes(GARBAGE)  # the delete dropped the index file
    if reason == "permission_denied":
        return "index", "unverified", {}, _locked(path)
    if reason == "os_error":
        path.unlink()
        path.mkdir()
        return "index", "unverified", {}, lambda: path.rmdir()
    path.write_bytes(GARBAGE)
    return "index", "unreadable", {}, _noop


def _manifest(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"ids": [TARGET]}))
    return path


def _summaries(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE summaries (summary TEXT, intent TEXT, outcome TEXT)")
    return path


def _related_flag_store(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE related_items (source TEXT, id TEXT)")
        connection.execute("INSERT INTO related_items VALUES ('memory', ?)", (TARGET,))
    return path


READ_POINTS: dict[str, Callable[..., tuple[str, str, dict[str, object], Callable[[], None]]]] = {
    "registry-file": _registry_file,
    "registry-entry": _registry_entry,
    "default-related": _default_store(cascade.RELATED_DEFAULT, "related"),
    "default-catalog": _default_store(cascade.CATALOG_DEFAULT, "catalog"),
    "registered-related": _registered_store,
    "bm25s-index-dir": _bm25s_dir,
    "bm25s-docs-json": _bm25s_docs,
    "corroboration": _projection("corroboration"),
    "usage": _projection("usage"),
    "projection-dir": _projection_dir,
    "handoff-dir": _explicit_dir("handoff", "handoff_dir"),
    "okf-export": _explicit_dir("okf_export", "okf_exports"),
    "worker-state": _explicit_file("summaries", "worker_state", _summaries),
    "bm25s-manifest": _explicit_file("bm25s", "bm25s_manifest", _manifest),
    "related-db": _explicit_file("related", "related_db", _related_flag_store),
    "catalog-db": _explicit_file("catalog", "catalog_db", _manifest),
    "entities-db": _explicit_file(
        "entities", "entities_db", lambda path: _sqlite(path, "entities")
    ),
    "candidates": _candidates,
    "index": _index,
}

#: Read points where a class does not apply (a directory has no parse step;
#: the projection directory is either searchable or not).
NOT_APPLICABLE = {
    ("handoff-dir", "parse_error"),
    ("okf-export", "parse_error"),
    ("projection-dir", "parse_error"),
}

CASES = [
    pytest.param(point, reason, id=f"{point}-{reason}")
    for point in READ_POINTS
    for reason in ("permission_denied", "os_error", "parse_error")
    if (point, reason) not in NOT_APPLICABLE
]


@pytest.mark.parametrize(("point", "reason"), CASES)
def test_every_read_point_maps_every_error_class(
    tmp_path: Path, home: Path, point: str, reason: str
) -> None:
    repository = _vault(tmp_path)
    _delete(repository)
    store, label, kwargs, cleanup = READ_POINTS[point](tmp_path, home, repository, reason)
    try:
        report = projection_residue(repository.root, TARGET, home=home, **kwargs)  # type: ignore[arg-type]
    finally:
        cleanup()
    assert report["clean"] is False, report
    assert store in report["residue"], report
    failed = [c for c in _checks(report, store) if c.get("error")]
    assert failed, report
    assert (failed[0]["error"], failed[0].get("reason"), failed[0]["residue"]) == (
        label,
        reason,
        True,
    ), report


# --- CLI: stdout stays JSON, one stderr line, no traceback, no path -----------


_OPTIONS = {
    "handoff_dir": "--handoff-dir",
    "okf_exports": "--okf-export",
    "worker_state": "--worker-state",
    "bm25s_manifest": "--bm25s-manifest",
}


@pytest.mark.parametrize(
    "point",
    ["default-related", "handoff-dir", "worker-state", "bm25s-manifest", "projection-dir"],
)
def test_cli_reports_a_failed_read_in_one_line(tmp_path: Path, home: Path, point: str) -> None:
    repository = _vault(tmp_path)
    _delete(repository)
    setup = READ_POINTS[point]
    store, label, kwargs, cleanup = setup(tmp_path, home, repository, "permission_denied")
    args = ["forget", "residue", TARGET, "-r", str(repository.root)]
    for option, value in kwargs.items():
        values = value if isinstance(value, tuple) else (value,)
        for item in values:
            args += [_OPTIONS[option], str(item)]
    try:
        result = _memfw_cli(home, *args)
    finally:
        cleanup()
    assert result.returncode == 1, result.stderr[-2000:]
    report = json.loads(result.stdout)
    assert report["clean"] is False and store in report["residue"]
    lines = result.stderr.strip().splitlines()
    assert len(lines) == 1, result.stderr
    assert f"{store}: permission_denied" in lines[0]
    assert "Traceback" not in result.stderr
    for text in (str(tmp_path), str(home), str(repository.root)):
        assert text not in result.stderr and text not in result.stdout
    assert label in {c.get("error") for c in _checks(report, store)}


# --- I-2: a symlinked default location is not followed and not cleaned -------


def test_symlinked_default_is_unverified_and_not_followed(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    elsewhere = _related_store(repository, tmp_path / "elsewhere" / "rel.sqlite")
    link = repository.root / cascade.RELATED_DEFAULT
    link.symlink_to(elsewhere)
    root = str(repository.root)

    deleted = _memfw_cli(home, "delete", TARGET, "-r", root, "--apply")
    residue = _memfw_cli(home, "forget", "residue", TARGET, "-r", root)

    assert deleted.returncode == 0, deleted.stderr[-2000:]
    lines = deleted.stderr.strip().splitlines()
    assert len(lines) == 1 and "related" in lines[0] and "Traceback" not in deleted.stderr
    with closing(sqlite3.connect(elsewhere)) as connection:
        rows = connection.execute(
            "SELECT COUNT(*) FROM related_items WHERE id = ?", (TARGET,)
        ).fetchone()[0]
    assert rows == 1  # not followed, not cleaned
    assert residue.returncode == 1, residue.stderr[-2000:]
    report = json.loads(residue.stdout)
    (check,) = [c for c in _checks(report, "related") if c.get("error")]
    assert (check["origin"], check["error"], check["reason"]) == (
        "default",
        "unverified",
        "os_error",
    )
    assert "Traceback" not in residue.stderr and str(tmp_path) not in residue.stderr


def test_symlinked_default_into_a_locked_directory(tmp_path: Path, home: Path) -> None:
    """Audit p3b, residue side: py3.14 reported clean, py3.11 printed a traceback.

    The delete runs before the directory is locked: with it locked, the
    delete's own pre-commit fingerprint (``storage/transactions.py``, outside
    this change) already fails on py3.11 (known issue, ruling 12-08).
    """

    repository = _vault(tmp_path)
    locked = tmp_path / "locked"
    elsewhere = _related_store(repository, locked / "rel.sqlite")
    (repository.root / cascade.RELATED_DEFAULT).symlink_to(elsewhere)
    root = str(repository.root)
    deleted = _memfw_cli(home, "delete", TARGET, "-r", root, "--apply")
    locked.chmod(0)
    try:
        residue = _memfw_cli(home, "forget", "residue", TARGET, "-r", root)
    finally:
        locked.chmod(0o700)
    assert deleted.returncode == 0 and "Traceback" not in deleted.stderr, deleted.stderr[-2000:]
    assert len(deleted.stderr.strip().splitlines()) == 1
    assert residue.returncode == 1, residue.stderr[-2000:]
    report = json.loads(residue.stdout)
    assert report["clean"] is False and "related" in report["residue"]
    (check,) = [c for c in _checks(report, "related") if c.get("error")]
    assert (check["error"], check["reason"]) == ("unverified", "os_error")
    assert "Traceback" not in residue.stderr and str(tmp_path) not in residue.stderr


def test_default_linked_to_a_registered_file_is_handled_once(tmp_path: Path, home: Path) -> None:
    """The one symlink that is not a failure: it points at a registered file, cleaned as such."""

    repository = _vault(tmp_path)
    registered = _related_store(repository, tmp_path / "outside" / "rel.sqlite")
    _register(repository, "related", registered)
    (repository.root / cascade.RELATED_DEFAULT).symlink_to(registered)

    with cascade.collect_failures() as failed:
        _delete(repository)
    assert "related" not in failed
    report = projection_residue(repository.root, TARGET, home=home)
    related = _checks(report, "related")
    assert [(c["origin"], c.get("error"), c["residue"]) for c in related] == [
        ("registered", None, False)
    ]


# --- M-8: candidates rows always carry the three counters ---------------------


def test_unlistable_candidates_keep_all_counters(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    _delete(repository)
    sub = repository.root / "_candidates" / "remember"
    sub.mkdir(parents=True)
    sub.chmod(0)
    try:
        report = projection_residue(repository.root, TARGET, home=home)
    finally:
        sub.chmod(0o700)
    (check,) = _checks(report, "candidates")
    assert set(check["rows"]) == {"pending", "marked", "unreadable"}  # type: ignore[arg-type]
    assert check["error"] == "unreadable" and check["residue"] is True


# --- closed state: none of this applies --------------------------------------


def test_switch_off_keeps_the_baseline_reads(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    text = repository.config_path.read_text(encoding="utf-8")
    repository.config_path.write_text(text + "delete:\n  cascade_derived: false\n")
    _delete(repository)
    (repository.root / cascade.RELATED_DEFAULT).write_bytes(GARBAGE)
    result = _memfw_cli(home, "forget", "residue", TARGET, "-r", str(repository.root))
    report = json.loads(result.stdout)
    (related,) = _checks(report, "related")
    assert related.get("error") == "unreadable" and "reason" not in related
    assert result.stderr == ""


# --- I-1: a registry that cannot be read is never overwritten -----------------


def _registry_bytes(variant: str, registry: Path) -> None:
    if variant == "notjson":
        registry.write_text("{not json")
    elif variant == "mode0":
        registry.chmod(0)
    else:
        payload = json.loads(registry.read_text())
        payload["stores"]["related"] = {
            "kind-string": "/somewhere/rel.sqlite",
            "kind-null": None,
            "elem-nonstring": [12],
            "elem-relative": ["rel.sqlite"],
        }[variant]
        registry.write_text(json.dumps(payload))


@pytest.mark.parametrize(
    ("variant", "reason"),
    [
        ("notjson", "parse_error"),
        ("mode0", "permission_denied"),
        ("kind-string", "parse_error"),
        ("kind-null", "parse_error"),
        ("elem-nonstring", "parse_error"),
        ("elem-relative", "parse_error"),
    ],
)
def test_unreadable_registry_survives_the_next_build(
    tmp_path: Path, home: Path, variant: str, reason: str
) -> None:
    """Audit I-1 (a)+(b): the next build clobbered a bad registry; residue then said clean."""

    repository = _vault(tmp_path)
    root = str(repository.root)
    first = tmp_path / "outside-1" / "rel.sqlite"
    first.parent.mkdir()
    built = _memfw_cli(home, "memory-related-build", "-r", root, "--related-db", str(first))
    assert built.returncode == 0, built.stderr[-2000:]
    registry = cascade.registry_path(repository.root)
    _registry_bytes(variant, registry)
    original = None if variant == "mode0" else registry.read_bytes()

    second = tmp_path / "outside-2" / "cat.sqlite3"
    second.parent.mkdir()
    rebuilt = _memfw_cli(home, "catalog", "build", "--root", root, "--db", str(second))
    try:
        deleted = _memfw_cli(home, "delete", TARGET, "-r", root, "--apply")
        residue = _memfw_cli(home, "forget", "residue", TARGET, "-r", root)
    finally:
        for kept in registry.parent.glob(registry.name + ".corrupt-*"):
            kept.chmod(0o600)

    assert rebuilt.returncode == 0, rebuilt.stderr[-2000:]
    notice = rebuilt.stderr.strip().splitlines()
    assert len(notice) == 1 and "registry" in notice[0] and reason in notice[0], rebuilt.stderr
    assert str(tmp_path) not in rebuilt.stderr and "Traceback" not in rebuilt.stderr
    kept = sorted(registry.parent.glob(registry.name + ".corrupt-*"))
    assert len(kept) == 1, sorted(p.name for p in registry.parent.iterdir())
    if original is not None:
        assert kept[0].read_bytes() == original  # kept byte for byte
    assert str(second) in registry.read_text()  # the new registry holds the new store

    assert deleted.returncode == 0, deleted.stderr[-2000:]
    lines = deleted.stderr.strip().splitlines()
    assert len(lines) == 1 and "related" in lines[0], deleted.stderr
    assert residue.returncode == 1, residue.stderr[-2000:]
    report = json.loads(residue.stdout)
    assert report["clean"] is False and "related" in report["residue"]
    unverified = [c for c in _checks(report, "related") if c.get("error") == "unverified"]
    assert [(c["origin"], c["reason"]) for c in unverified] == [("registered", reason)]
    with closing(sqlite3.connect(first)) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM related_items WHERE id = ?", (TARGET,)
        ).fetchone()[0] == 1  # never cleaned: it must not read clean


def test_a_repaired_backup_is_read_again(tmp_path: Path, home: Path) -> None:
    """The kept registry is read like the live one: repaired, its stores are cleaned."""

    repository = _vault(tmp_path)
    first = _related_store(repository, tmp_path / "outside-1" / "rel.sqlite")
    _register(repository, "related", first)
    registry = cascade.registry_path(repository.root)
    good = registry.read_bytes()
    registry.write_text("{not json")
    second = _related_store(repository, tmp_path / "outside-2" / "rel.sqlite")
    written, notice = cascade.register_derived_store_notice(repository.root, "related", second)
    assert written and notice is not None and str(tmp_path) not in notice
    (kept,) = registry.parent.glob(registry.name + ".corrupt-*")
    kept.write_bytes(good)  # the user repaired it

    _delete(repository)
    report = projection_residue(repository.root, TARGET, home=home)
    related = _checks(report, "related")
    assert all(c.get("error") is None and c["residue"] is False for c in related), related
    assert report["clean"] is True


def test_registry_kind_missing_is_nothing_registered(tmp_path: Path, home: Path) -> None:
    repository = _vault(tmp_path)
    registry = cascade.registry_path(repository.root)
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps({"format": cascade.REGISTRY_FORMAT, "stores": {}}))
    _delete(repository)
    report = projection_residue(repository.root, TARGET, home=home)
    assert report["clean"] is True, report


# --- I-4: case canonicalisation only with the switch on; old keys checked -----


def _case_insensitive(directory: Path) -> bool:
    probe = directory / "CaseProbe"
    probe.mkdir()
    try:
        return (directory / "caseprobe").exists()
    finally:
        probe.rmdir()


def _case_vault(tmp_path: Path, *, switch_off: bool) -> Repository:
    if not _case_insensitive(tmp_path):
        skip_or_fail_case_insensitive(
            "the file system is case-sensitive: one spelling per directory"
        )
    repository = Repository(tmp_path / "MemVault")
    repository.init()
    extra = "legacy_privacy_default: public\n"
    if switch_off:
        extra += "delete:\n  cascade_derived: false\n"
    repository.config_path.write_text(
        repository.config_path.read_text(encoding="utf-8") + extra, encoding="utf-8"
    )
    repository.add("Target note", f"target body {SECRET}", memory_id=TARGET)
    repository.add("Other note", "other body", memory_id=OTHER)
    return repository


def _literal_key(path: Path) -> str:
    import hashlib

    return hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:24]


def test_switch_off_keys_follow_the_spelling_as_before(tmp_path: Path, home: Path) -> None:
    """D4: with the switch off every key is the baseline one (the spelling as given)."""

    from memfw_adapter_bm25s import store as bm25s_store

    from memfw.core import local_data

    repository = _case_vault(tmp_path, switch_off=True)
    upper = tmp_path / "MEMVAULT"
    literal = _literal_key(upper)
    assert local_data.vault_key(upper) == literal
    assert bm25s_store.vault_key(upper) == literal
    assert usage_path(upper, home=home).name == f"{literal}.sqlite3"
    assert corroboration_path(upper, home=home).name == f"{literal}.sqlite3"
    host = Repository(upper)
    assert local_data.vault_identity(host).path == str(upper.resolve())
    # The switch on: one key for every spelling (r3 behaviour kept).
    text = repository.config_path.read_text(encoding="utf-8")
    text = text.replace("cascade_derived: false", "cascade_derived: true")
    repository.config_path.write_text(text)
    assert local_data.vault_key(upper) == local_data.vault_key(repository.root)
    assert bm25s_store.vault_key(upper) == local_data.vault_key(repository.root)


def test_switch_off_residue_finds_usage_under_the_spelled_key(tmp_path: Path, home: Path) -> None:
    """D5: r3 reported clean (it looked under the canonical key only)."""

    repository = _case_vault(tmp_path, switch_off=True)
    upper = tmp_path / "MEMVAULT"
    used = home / ".local" / "share" / "memfw" / "usage" / f"{_literal_key(upper)}.sqlite3"
    _sqlite(used, "used")
    Repository(repository.root).delete(TARGET)

    result = _memfw_cli(home, "forget", "residue", TARGET, "-r", str(upper))
    assert result.returncode == 1, result.stdout[-2000:]
    report = json.loads(result.stdout)
    (usage,) = _checks(report, "usage")
    assert usage["present"] is True and usage["rows"] == {"used": 1}, usage
    assert report["clean"] is False and result.stderr == ""


def _old_release_stores(tmp_path: Path, home: Path, spelling: Path) -> dict[str, Path]:
    """What 0.8.1/r2 left for a vault opened as ``spelling``: stores under its literal key."""

    key = _literal_key(spelling)
    data = home / ".local" / "share" / "memfw"
    usage = _sqlite(data / "usage" / f"{key}.sqlite3", "used")
    corroboration = data / "corroboration" / f"{key}.sqlite3"
    corroboration.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(corroboration)) as connection, connection:
        connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.execute("INSERT INTO meta VALUES ('vault_path', ?)", (str(spelling.resolve()),))
        connection.execute("CREATE TABLE mentions (memory_id TEXT NOT NULL, app TEXT NOT NULL)")
        connection.execute("INSERT INTO mentions VALUES (?, 'app')", (TARGET,))
    build = data / "adapters" / "bm25s" / key / "idx-old"
    build.mkdir(parents=True)
    (build / "docs.json").write_text(json.dumps({"ids": [TARGET, OTHER], "tenants": ["", ""]}))
    related = tmp_path / "outside-old" / "rel.sqlite"
    related.parent.mkdir()
    with closing(sqlite3.connect(related)) as connection, connection:
        connection.execute(
            "CREATE TABLE related_items (source TEXT, id TEXT, title TEXT, path TEXT)"
        )
        connection.execute(
            "INSERT INTO related_items VALUES ('memory', ?, 'Target note', 'x')", (TARGET,)
        )
    registry = data / "derived" / f"{key}.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(
        json.dumps(
            {
                "format": cascade.REGISTRY_FORMAT,
                "stores": {"related": [str(related.resolve())], "catalog": []},
            }
        )
    )
    return {"usage": usage, "corroboration": corroboration, "bm25s": build, "related": related}


@pytest.mark.parametrize("residue_spelling", ["MemVault", "memvault"])
def test_upgrade_path_old_spelling_then_canonical_delete(
    tmp_path: Path, home: Path, residue_spelling: str
) -> None:
    """F-A1: built under the old key of ``MEMVAULT``, deleted as ``MemVault``: r3 said clean."""

    repository = _case_vault(tmp_path, switch_off=False)
    stores = _old_release_stores(tmp_path, home, tmp_path / "MEMVAULT")
    root = str(repository.root)  # the canonical spelling

    deleted = _memfw_cli(home, "delete", TARGET, "-r", root, "--apply")
    residue = _memfw_cli(
        home, "forget", "residue", TARGET, "-r", str(tmp_path / residue_spelling)
    )

    assert deleted.returncode == 0, deleted.stderr[-2000:]
    lines = deleted.stderr.strip().splitlines()
    assert len(lines) == 1, deleted.stderr
    for store in ("usage", "bm25s", "related"):
        assert store in lines[0], lines[0]
    assert str(tmp_path) not in deleted.stderr and "Traceback" not in deleted.stderr
    # The corroboration projection records this vault's path: claimed and cleaned.
    with closing(sqlite3.connect(stores["corroboration"])) as connection:
        assert connection.execute("SELECT COUNT(*) FROM mentions").fetchone()[0] == 0
    # The others cannot be told apart from another vault's: reported, never changed.
    assert (stores["bm25s"] / "docs.json").exists()
    with closing(sqlite3.connect(stores["usage"])) as connection:
        assert connection.execute("SELECT COUNT(*) FROM used").fetchone()[0] == 1

    assert residue.returncode == 1, residue.stdout[-2000:]
    report = json.loads(residue.stdout)
    assert report["clean"] is False
    other = {
        c["store"]
        for c in report["checks"]
        if c.get("origin") == "other_key" and c["residue"] is True
    }
    assert other == {"usage", "bm25s", "related"}, report
    assert all(
        str(tmp_path) not in json.dumps(c) for c in report["checks"]
    ), "no host path in the report"


def test_other_vault_key_without_the_id_is_not_reported(tmp_path: Path, home: Path) -> None:
    """Another vault's stores that do not list the id stay out of the report (guard)."""

    repository = _vault(tmp_path)
    data = home / ".local" / "share" / "memfw"
    _sqlite(data / "usage" / ("0" * 24 + ".sqlite3"), "used")
    with closing(sqlite3.connect(data / "usage" / ("0" * 24 + ".sqlite3"))) as connection:
        with connection:
            connection.execute("UPDATE used SET memory_id = 'mem-elsewhere'")
    _delete(repository)
    report = projection_residue(repository.root, TARGET, home=home)
    assert report["clean"] is True, report


# --- Minor: one bm25s build that cannot be removed; .tmp-* detail -------------


def test_one_stuck_bm25s_build_does_not_stop_the_others(tmp_path: Path, home: Path) -> None:
    """M-15: an ``rmtree`` failure ended the loop; later builds kept the memory."""

    repository = _vault(tmp_path)
    directory = cascade.bm25s_index_dir(repository.root, home=home)
    stuck_inner = directory / "idx-a" / "inner"
    stuck_inner.mkdir(parents=True)
    (stuck_inner / "file").write_text("x")
    (directory / "idx-b").mkdir()
    for build in ("idx-a", "idx-b"):
        (directory / build / "docs.json").write_text(json.dumps({"ids": [TARGET]}))
    stuck_inner.chmod(0o500)  # its file cannot be unlinked
    try:
        result = runner.invoke(app, ["delete", TARGET, "--apply", "-r", str(repository.root)])
    finally:
        stuck_inner.chmod(0o700)
    assert result.exit_code == 0, result.output
    assert "bm25s" in result.stderr
    assert not (directory / "idx-b").exists()


def test_temporary_build_detail_names_the_directory_not_the_path(
    tmp_path: Path, home: Path
) -> None:
    """M-11: the report said nothing about which ``.tmp-*`` directory it was."""

    repository = _vault(tmp_path)
    directory = cascade.bm25s_index_dir(repository.root, home=home)
    temporary = directory / ".tmp-killed"
    temporary.mkdir(parents=True)
    (temporary / "docs.json").write_text(json.dumps({"ids": [TARGET]}))
    _delete(repository)
    report = projection_residue(repository.root, TARGET, home=home)
    (check,) = [c for c in _checks(report, "bm25s") if c["residue"]]
    detail = str(check.get("detail"))
    assert ".tmp-killed" in detail and directory.name in detail and " s old" in detail
    assert str(tmp_path) not in json.dumps(report)

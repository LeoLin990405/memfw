"""fix-delete-derived-cascade r5: the other-key scan never drops what it cannot read.

Audit g3-r4 I-1: the scan of stores under other vault keys (r4) skipped
anything that raised. A corroboration store under an old key that lists the
id but whose ``meta`` could not be read was dropped after the id was found;
a usage file or bm25s key directory under an old key with mode 0000, or an
old key's registry that is not JSON, were skipped. ``delete`` then printed
nothing and ``forget residue`` said clean while the old store still held the
id. The ruling (planner, "G3 r4 复审"): every such read is ``unverified``
with its reason code, through ``memfw.storage.derived_read``.

The four triggers run through the CLI only (``delete --apply`` then
``forget residue``), so the same file runs against r4 (red) and r5 (green),
on py3.14 and py3.11. Minor items of the same audit (M-1, M-4, M-6, M-8)
follow.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.storage import cascade

TARGET = "mem-target"
OTHER = "mem-other"
OLD_KEY = "a" * 24  # another vault key (an old spelling of this vault, or another vault)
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


def _vault(tmp_path: Path) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.config_path.write_text(
        repository.config_path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )
    repository.add("Target note", "target body keyword", memory_id=TARGET)
    repository.add("Other note", "other body keyword", memory_id=OTHER)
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


def _data(home: Path) -> Path:
    return home / ".local" / "share" / "memfw"


def _rows(path: Path, table: str) -> int:
    with closing(sqlite3.connect(path)) as connection:
        return int(
            connection.execute(
                f'SELECT COUNT(*) FROM "{table}" WHERE memory_id = ?', (TARGET,)
            ).fetchone()[0]
        )


# Each trigger builds one store under OLD_KEY and returns
# (stores expected unverified, expected reason, check-after, cleanup).
Trigger = Callable[[Path, Path], tuple[set[str], str, Callable[[], None], Callable[[], None]]]


def _corroboration_meta_unreadable(tmp_path: Path, home: Path):  # type: ignore[no-untyped-def]
    """(a) The store lists the id (confirmed) but its ``meta`` cannot be read."""

    path = _data(home) / "corroboration" / f"{OLD_KEY}.sqlite3"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY)")  # no value column
        connection.execute("CREATE TABLE mentions (memory_id TEXT NOT NULL, app TEXT NOT NULL)")
        connection.execute("INSERT INTO mentions VALUES (?, 'app')", (TARGET,))

    def after() -> None:
        assert _rows(path, "mentions") == 1  # never claimed, never changed

    return {"corroboration"}, "os_error", after, lambda: None


def _usage_mode_0000(tmp_path: Path, home: Path):  # type: ignore[no-untyped-def]
    """(b) The old key's usage file is mode 0000."""

    path = _data(home) / "usage" / f"{OLD_KEY}.sqlite3"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE used (memory_id TEXT)")
        connection.execute("INSERT INTO used VALUES (?)", (TARGET,))
    path.chmod(0)

    def after() -> None:
        path.chmod(0o600)
        assert _rows(path, "used") == 1

    return {"usage"}, "permission_denied", after, lambda: path.chmod(0o600)


def _bm25s_key_dir_0000(tmp_path: Path, home: Path):  # type: ignore[no-untyped-def]
    """(c) The old key's bm25s directory is mode 0000."""

    directory = home / cascade.BM25S_DATA_DIR / OLD_KEY
    build = directory / "idx-old"
    build.mkdir(parents=True)
    (build / "docs.json").write_text(json.dumps({"ids": [TARGET, OTHER]}))
    directory.chmod(0)

    def after() -> None:
        directory.chmod(0o700)
        assert TARGET in (build / "docs.json").read_text()

    return {"bm25s"}, "permission_denied", after, lambda: directory.chmod(0o700)


def _registry_not_json(tmp_path: Path, home: Path):  # type: ignore[no-untyped-def]
    """(d) The old key's registry is not JSON (what it listed is unknown)."""

    registry = _data(home) / cascade.REGISTRY_KIND / f"{OLD_KEY}.json"
    registry.parent.mkdir(parents=True)
    registry.write_text("{not json")

    def after() -> None:
        assert registry.read_text() == "{not json"  # left as it is

    return {"related", "catalog"}, "parse_error", after, lambda: None


TRIGGERS: dict[str, Trigger] = {
    "corroboration-meta": _corroboration_meta_unreadable,
    "usage-0000": _usage_mode_0000,
    "bm25s-0000": _bm25s_key_dir_0000,
    "registry-notjson": _registry_not_json,
}


@pytest.mark.parametrize("trigger", sorted(TRIGGERS))
def test_other_key_read_failure_is_unverified(tmp_path: Path, home: Path, trigger: str) -> None:
    """Audit g3-r4 I-1: r4 printed nothing on delete and residue said clean."""

    repository = _vault(tmp_path)
    root = str(repository.root)
    stores, reason, after, cleanup = TRIGGERS[trigger](tmp_path, home)
    try:
        deleted = _memfw_cli(home, "delete", TARGET, "-r", root, "--apply")
        residue = _memfw_cli(home, "forget", "residue", TARGET, "-r", root)
    finally:
        cleanup()

    assert deleted.returncode == 0, deleted.stderr[-2000:]
    lines = deleted.stderr.strip().splitlines()
    assert len(lines) == 1, deleted.stderr
    for store in stores:
        assert store in lines[0], lines[0]
    assert "Traceback" not in deleted.stderr and str(tmp_path) not in deleted.stderr

    assert residue.returncode == 1, (residue.stdout[-2000:], residue.stderr[-2000:])
    report = json.loads(residue.stdout)
    assert report["clean"] is False
    other = [c for c in report["checks"] if c.get("origin") == cascade.OTHER_KEY_ORIGIN]
    assert {c["store"] for c in other} == stores, other
    for check in other:
        assert check["error"] == "unverified" and check["reason"] == reason, check
        assert check["residue"] is True and check["detail"] == f"vault key {OLD_KEY}", check
        assert "could not be read" in check["remedy"], check
    assert set(stores) <= set(report["residue"])
    warning = residue.stderr.strip().splitlines()
    assert len(warning) == 1 and "Traceback" not in residue.stderr, residue.stderr
    for store in stores:
        assert f"{store}: {reason}" in warning[0], warning[0]
    assert str(tmp_path) not in residue.stdout + residue.stderr
    after()


def test_other_key_symlink_in_place_of_a_store_is_os_error(tmp_path: Path, home: Path) -> None:
    """A key-named entry that is not what the writer makes (a symlink) is not skipped."""

    repository = _vault(tmp_path)
    elsewhere = tmp_path / "elsewhere.sqlite3"
    with closing(sqlite3.connect(elsewhere)) as connection, connection:
        connection.execute("CREATE TABLE used (memory_id TEXT)")
        connection.execute("INSERT INTO used VALUES (?)", (TARGET,))
    link = _data(home) / "usage" / f"{OLD_KEY}.sqlite3"
    link.parent.mkdir(parents=True)
    link.symlink_to(elsewhere)

    residue = _memfw_cli(home, "forget", "residue", TARGET, "-r", str(repository.root))
    live = json.loads(residue.stdout)  # the memory is live: other keys are not scanned
    assert live["state"] == "live" and not [
        c for c in live["checks"] if c.get("origin") == cascade.OTHER_KEY_ORIGIN
    ]
    deleted = _memfw_cli(home, "delete", TARGET, "-r", str(repository.root), "--apply")
    assert deleted.returncode == 0 and "usage" in deleted.stderr, deleted.stderr
    residue = _memfw_cli(home, "forget", "residue", TARGET, "-r", str(repository.root))
    report = json.loads(residue.stdout)
    (usage,) = [c for c in report["checks"] if c.get("origin") == cascade.OTHER_KEY_ORIGIN]
    assert (usage["store"], usage["error"], usage["reason"]) == ("usage", "unverified", "os_error")
    assert _rows(elsewhere, "used") == 1  # never followed, never changed


def test_other_key_without_failures_still_clean(tmp_path: Path, home: Path) -> None:
    """Guard: readable stores under another key that do not list the id stay out."""

    repository = _vault(tmp_path)
    path = _data(home) / "usage" / f"{OLD_KEY}.sqlite3"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE used (memory_id TEXT)")
        connection.execute("INSERT INTO used VALUES ('mem-elsewhere')")
    deleted = _memfw_cli(home, "delete", TARGET, "-r", str(repository.root), "--apply")
    assert deleted.returncode == 0 and deleted.stderr == "", deleted.stderr
    residue = _memfw_cli(home, "forget", "residue", TARGET, "-r", str(repository.root))
    assert residue.returncode == 0 and residue.stderr == "", residue.stderr
    assert json.loads(residue.stdout)["clean"] is True


# --- minimax r3 REJECT (§2.2): a registered store file itself is mode 0000 -----


@pytest.mark.parametrize("mode", [0o000, 0o200])
def test_registered_store_file_without_read_permission_is_unverified(
    tmp_path: Path, home: Path, mode: int
) -> None:
    """Registered related and catalog files (not their directories) unreadable.

    minimax (r3): ``unreadable`` without ``reason``. Ruling I-1: a registered
    location that cannot be opened is ``unverified`` + ``permission_denied``.
    """

    repository = _vault(tmp_path)
    root = str(repository.root)
    related = tmp_path / "outside-r" / "rel.sqlite"
    catalog = tmp_path / "outside-c" / "cat.sqlite3"
    related.parent.mkdir()
    catalog.parent.mkdir()
    built = _memfw_cli(home, "memory-related-build", "-r", root, "--related-db", str(related))
    assert built.returncode == 0, built.stderr[-2000:]
    built = _memfw_cli(home, "catalog", "build", "--root", root, "--db", str(catalog))
    assert built.returncode == 0, built.stderr[-2000:]
    related.chmod(mode)
    catalog.chmod(mode)
    try:
        deleted = _memfw_cli(home, "delete", TARGET, "-r", root, "--apply")
        residue = _memfw_cli(home, "forget", "residue", TARGET, "-r", root)
    finally:
        related.chmod(0o600)
        catalog.chmod(0o600)

    assert deleted.returncode == 0, deleted.stderr[-2000:]
    lines = deleted.stderr.strip().splitlines()
    assert len(lines) == 1 and "related" in lines[0] and "catalog" in lines[0], deleted.stderr
    assert residue.returncode == 1, residue.stdout[-2000:]
    report = json.loads(residue.stdout)
    assert report["clean"] is False
    for store in ("related", "catalog"):
        registered = [
            c for c in report["checks"] if c["store"] == store and c.get("origin") == "registered"
        ]
        assert [(c["error"], c["reason"]) for c in registered] == [
            ("unverified", "permission_denied")
        ], report["checks"]
    assert str(tmp_path) not in residue.stdout + residue.stderr + deleted.stderr


# --- Minor items of audit g3-r4 ------------------------------------------------


@pytest.mark.parametrize("option", ["--related-db", "--catalog-db"])
def test_unknown_user_in_flag_is_one_line_not_a_traceback(
    tmp_path: Path, home: Path, option: str
) -> None:
    """M-1: ``~nosuchuser/x`` printed a Rich traceback (RuntimeError)."""

    repository = _vault(tmp_path)
    root = str(repository.root)
    assert _memfw_cli(home, "delete", TARGET, "-r", root, "--apply").returncode == 0
    result = _memfw_cli(
        home, "forget", "residue", TARGET, "-r", root, option, "~nosuchuser_zq9r5/x.sqlite"
    )
    assert result.returncode == 1, result.stderr[-2000:]
    assert "Traceback" not in result.stderr
    lines = result.stderr.strip().splitlines()
    assert len(lines) == 1 and "os_error" in lines[0], result.stderr
    report = json.loads(result.stdout)
    store = option.removeprefix("--").removesuffix("-db")
    (flagged,) = [c for c in report["checks"] if c["store"] == store and c.get("origin") == "flag"]
    assert (flagged["error"], flagged["reason"]) == ("unreadable", "os_error"), flagged


def test_unreadable_backup_names_itself_and_its_remedy(tmp_path: Path, home: Path) -> None:
    """M-4: an unreadable ``.corrupt-*`` backup said ``memfw memory-related-build``
    (which never touches it) and gave no detail."""

    repository = _vault(tmp_path)
    registry = cascade.registry_path(repository.root)
    registry.parent.mkdir(parents=True)
    backup = registry.with_name(registry.name + cascade.REGISTRY_CORRUPT_INFIX + "20261208T000000Z")
    backup.write_text("{not json")
    assert _memfw_cli(home, "delete", TARGET, "-r", str(repository.root), "--apply").returncode == 0
    result = _memfw_cli(home, "forget", "residue", TARGET, "-r", str(repository.root))
    assert result.returncode == 1
    report = json.loads(result.stdout)
    for store in ("related", "catalog"):
        (check,) = [
            c for c in report["checks"] if c["store"] == store and c.get("origin") == "registered"
        ]
        assert (check["error"], check["reason"]) == ("unverified", "parse_error")
        assert check["detail"] == f"registry backup {backup.name}", check
        assert (
            "memory-related-build" not in check["remedy"] and "remove the backup" in check["remedy"]
        )
    assert str(tmp_path) not in result.stdout


def test_registry_kept_aside_twice_in_the_same_instant(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M-6: a second bad registry with the same timestamp replaced the first backup."""

    repository = _vault(tmp_path)
    monkeypatch.setattr(cascade, "_utc_stamp", lambda: "20261208T000000000000Z")
    registry = cascade.registry_path(repository.root)
    stores = [tmp_path / f"outside-{n}" / "rel.sqlite" for n in range(3)]
    for store in stores:
        store.parent.mkdir()
        store.write_bytes(b"")
    registry.parent.mkdir(parents=True)
    registry.write_text("{first")
    assert cascade.register_derived_store(repository.root, "related", stores[0])
    registry.write_text("{second")
    assert cascade.register_derived_store(repository.root, "related", stores[1])
    kept = sorted(registry.parent.glob(registry.name + cascade.REGISTRY_CORRUPT_INFIX + "*"))
    assert sorted(p.read_text() for p in kept) == ["{first", "{second"], [p.name for p in kept]
    assert {p.name for p in kept} == {
        registry.name + ".corrupt-20261208T000000000000Z",
        registry.name + ".corrupt-20261208T000000000000Z-1",
    }


def test_index_state_read_failure_carries_a_reason(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M-8: the closed-memory index read failed closed but said nothing of why."""

    from memfw.curation import residue as residue_module

    repository = _vault(tmp_path)
    path = repository.memories_dir / f"{TARGET}.md"
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace("---\n", "---\nvalid_to: '2026-11-07T00:00:00+00:00'\n", 1), encoding="utf-8"
    )
    real = residue_module._read_stable
    calls = {"n": 0}

    def flaky(path, read):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] > 1 and Path(path) == repository.index_path:
            raise PermissionError(13, "denied")
        return real(path, read)

    monkeypatch.setattr(residue_module, "_read_stable", flaky)
    report = residue_module.projection_residue(repository.root, TARGET, home=home)
    assert report["state"] == "closed"
    (index,) = [c for c in report["checks"] if c["store"] == "index"]
    assert index["residue"] is True and index["reason"] == "permission_denied", index
    assert index["detail"] == "index state of the memory is unknown"

"""Canon TDD tests for single-writer serialization on catalog SQLite (QUESTION-3).

Exercises the race between `CatalogBuilder.build()` (atomic `os.replace` under
`<db>.lock`) and `record_projection()` (in-place write to `projections`),
plus lock timeout, stale/leftover lock file, symlink fail-closed, and lock
release invariants. Uses synthetic vaults in `tmp_path` only.
"""

from __future__ import annotations

import fcntl
import math
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import memfw_catalog.builder as builder_mod
import memfw_catalog.registration as registration_mod
import pytest
from memfw_catalog.builder import CatalogBuilder, CatalogError
from memfw_catalog.locking import configured_catalog_lock_timeout_seconds
from memfw_catalog.registration import projection_health, record_projection
from memfw_catalog.store import create_schema as real_create_schema
from memfw_catalog_contract import authority_content_head_from_hashes

_PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)


def _clean_subproc_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _PROXY_VARS}
    env["HOME"] = str(home)
    catalog_pkg = str(Path(registration_mod.__file__).resolve().parents[1])
    import memfw_catalog_contract as contract_mod

    contract_pkg = str(Path(contract_mod.__file__).resolve().parents[1])
    existing = env.get("PYTHONPATH", "")
    parts = [catalog_pkg, contract_pkg]
    if existing:
        parts.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def _make_synthetic_vault(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    mem_dir = root / "memories"
    mem_dir.mkdir(parents=True, exist_ok=True)
    (mem_dir / "mem-one.md").write_text(
        "---\n"
        "id: mem-one\n"
        "title: Synthetic item\n"
        "type: memory\n"
        'tenant: ""\n'
        "privacy: public\n"
        "status: confirmed\n"
        "lifecycle: active\n"
        "tier: hot\n"
        "is_stub: false\n"
        "layer: current\n"
        "tags: []\n"
        "---\n\n"
        "synthetic body text\n",
        encoding="utf-8",
    )
    return root


def _seed_catalog(tmp_path: Path) -> tuple[Path, Path, str]:
    vault = _make_synthetic_vault(tmp_path / "vault")
    db = tmp_path / "catalog.sqlite3"
    CatalogBuilder(vault).build(db)
    with sqlite3.connect(f"{db.absolute().as_uri()}?mode=ro", uri=True) as conn:
        files = [
            (str(ref)[4:], str(content_hash))
            for ref, content_hash in conn.execute(
                "SELECT ref, content_hash FROM objects WHERE ref LIKE 'mem:%'"
            )
        ]
    head = authority_content_head_from_hashes(files, "unavailable")
    return vault, db, head


def _projection_by_name(db: Path) -> dict[str, dict[str, object]]:
    return {str(row["name"]): row for row in projection_health(db)}


@pytest.mark.parametrize("raw", [None, ""])
def test_configured_catalog_lock_timeout_defaults_when_missing_or_empty(
    monkeypatch: pytest.MonkeyPatch,
    raw: str | None,
) -> None:
    if raw is None:
        monkeypatch.delenv("MEMFW_CATALOG_LOCK_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("MEMFW_CATALOG_LOCK_TIMEOUT", raw)

    assert configured_catalog_lock_timeout_seconds() == 30.0


@pytest.mark.parametrize("raw", ["0", "-1", "1.0", "timeout", "9" * 4000])
def test_configured_catalog_lock_timeout_rejects_invalid_environment(
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_LOCK_TIMEOUT", raw)

    with pytest.raises(CatalogError, match="invalid_lock_timeout"):
        configured_catalog_lock_timeout_seconds()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("+1", 1.0), (" 1", 1.0), ("1_0", 10.0), ("٧", 7.0)],
)
def test_configured_catalog_lock_timeout_preserves_integer_spellings(
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
    expected: float,
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_LOCK_TIMEOUT", raw)

    assert configured_catalog_lock_timeout_seconds() == expected


def test_configured_catalog_lock_timeout_reaches_both_writers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested: list[float] = []
    real_lock = builder_mod.exclusive_catalog_lock

    @contextmanager
    def observed_lock(destination: Path, *, timeout_seconds: float):
        requested.append(timeout_seconds)
        with real_lock(destination, timeout_seconds=timeout_seconds):
            yield

    monkeypatch.setattr(builder_mod, "exclusive_catalog_lock", observed_lock)
    monkeypatch.setattr(registration_mod, "exclusive_catalog_lock", observed_lock)
    monkeypatch.setenv("MEMFW_CATALOG_LOCK_TIMEOUT", "7")

    _, db, head = _seed_catalog(tmp_path)
    assert requested == [7.0]
    record_projection(
        db,
        name="fts",
        kind_set=("memory",),
        authority_head=head,
        embedder_fingerprint="e" * 64,
        counts={"admitted": 1, "skipped": {}},
    )

    assert requested == [7.0, 7.0]


def test_record_projection_environment_timeout_fails_closed_when_locked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, db, head = _seed_catalog(tmp_path)
    before = db.read_bytes()
    lock_path = db.with_name(db.name + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    monkeypatch.setenv("MEMFW_CATALOG_LOCK_TIMEOUT", "1")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(CatalogError, match="catalog_lock_timeout"):
            record_projection(
                db,
                name="blocked_env",
                kind_set=("memory",),
                authority_head=head,
                embedder_fingerprint="e" * 64,
                counts={"admitted": 1, "skipped": {}},
            )
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    assert db.read_bytes() == before
    assert "blocked_env" not in _projection_by_name(db)


def test_record_projection_explicit_timeout_precedes_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, db, head = _seed_catalog(tmp_path)
    monkeypatch.setenv("MEMFW_CATALOG_LOCK_TIMEOUT", "invalid")

    generation = record_projection(
        db,
        name="explicit_zero",
        kind_set=("memory",),
        authority_head=head,
        embedder_fingerprint="e" * 64,
        counts={"admitted": 1, "skipped": {}},
        lock_timeout_seconds=0.0,
    )

    assert generation == 2
    with pytest.raises(ValueError, match="invalid_lock_timeout"):
        record_projection(
            db,
            name="explicit_none",
            kind_set=("memory",),
            authority_head=head,
            embedder_fingerprint="e" * 64,
            counts={"admitted": 1, "skipped": {}},
            lock_timeout_seconds=None,  # type: ignore[arg-type]
        )
    assert "explicit_none" not in _projection_by_name(db)


def test_concurrent_build_replace_does_not_lose_record_projection_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pause build right before os.replace; concurrent thread record_projection must not be lost."""
    vault, db, head = _seed_catalog(tmp_path)

    reached_replace = threading.Event()
    allow_replace = threading.Event()
    replace_done_at: list[float] = []
    record_done_at: list[float] = []
    record_result: list[int] = []
    errors: list[BaseException] = []

    real_replace = os.replace

    def paused_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst).resolve() == db.resolve():
            reached_replace.set()
            assert allow_replace.wait(timeout=5.0), "test timed out waiting to resume os.replace"
            real_replace(src, dst)
            replace_done_at.append(time.monotonic())
            return
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", paused_replace)

    build_result: list[Any] = []

    def run_build() -> None:
        try:
            build_result.append(CatalogBuilder(vault).build(db))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def run_record() -> None:
        try:
            gen = record_projection(
                db,
                name="fts",
                kind_set=("memory",),
                authority_head=head,
                embedder_fingerprint="e" * 64,
                counts={"admitted": 1, "skipped": {}},
            )
            record_done_at.append(time.monotonic())
            record_result.append(gen)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t_build = threading.Thread(target=run_build)
    t_build.start()
    assert reached_replace.wait(timeout=5.0), "build never reached os.replace"

    t_record = threading.Thread(target=run_record)
    t_record.start()

    # Give record_projection a brief window to contend on <db>.lock while build is paused.
    time.sleep(0.15)
    finished_early = not t_record.is_alive()

    allow_replace.set()
    t_build.join(timeout=10.0)
    t_record.join(timeout=10.0)

    assert not t_build.is_alive(), "build thread hung"
    assert not t_record.is_alive(), "record_projection thread hung"
    assert errors == [], f"unexpected worker errors: {errors!r}"
    assert not finished_early, "record_projection bypassed <db>.lock before os.replace"
    assert replace_done_at and record_done_at
    assert record_done_at[0] >= replace_done_at[0], (
        f"record_projection finished before os.replace: {record_done_at[0]} < {replace_done_at[0]}"
    )

    by_name = _projection_by_name(db)
    assert "shadow" in by_name, by_name
    assert "fts" in by_name, (
        f"record_projection update was lost after build os.replace: {by_name!r}"
    )
    assert by_name["fts"]["fresh"] is True
    assert by_name["fts"]["counts"] == {"admitted": 1, "skipped": {}}
    fts_generation = by_name["fts"]["generation"]
    assert isinstance(fts_generation, int)
    assert fts_generation == record_result[0]
    assert fts_generation > build_result[0].generation


def test_concurrent_build_replace_does_not_lose_record_projection_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cross-process flock: pause build before os.replace while a child process registers."""
    vault, db, head = _seed_catalog(tmp_path)
    home = tmp_path / "home"
    home.mkdir()

    reached_replace = threading.Event()
    allow_replace = threading.Event()
    errors: list[BaseException] = []
    real_replace = os.replace

    def paused_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst).resolve() == db.resolve():
            reached_replace.set()
            assert allow_replace.wait(timeout=5.0), "test timed out waiting to resume os.replace"
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", paused_replace)

    def run_build() -> None:
        try:
            CatalogBuilder(vault).build(db)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t_build = threading.Thread(target=run_build)
    t_build.start()
    assert reached_replace.wait(timeout=5.0), "build never reached os.replace"

    child_code = (
        "import sys; "
        "from memfw_catalog.registration import record_projection; "
        "gen = record_projection("
        "sys.argv[1], "
        "name='bm25s', "
        "kind_set=('memory',), "
        "authority_head=sys.argv[2], "
        "embedder_fingerprint='f'*64, "
        "counts={'admitted': 1, 'skipped': {}}"
        "); "
        "print(gen)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code, str(db), head],
        env=_clean_subproc_env(home),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        time.sleep(0.25)
        exited_early = proc.poll() is not None
        allow_replace.set()
        stdout, stderr = proc.communicate(timeout=10.0)
    finally:
        allow_replace.set()
        t_build.join(timeout=10.0)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    assert errors == [], f"build error: {errors!r}"
    assert proc.returncode == 0, f"child failed rc={proc.returncode} stderr={stderr!r}"
    assert not exited_early, f"child bypassed <db>.lock before os.replace (stdout={stdout!r})"
    by_name = _projection_by_name(db)
    assert "bm25s" in by_name, f"subprocess registration lost after build os.replace: {by_name!r}"
    assert by_name["bm25s"]["fresh"] is True


def test_reverse_order_record_projection_then_build_preserves_registration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When record_projection holds <db>.lock, build waits and preserves the new row."""
    vault, db, head = _seed_catalog(tmp_path)

    entered_schema = threading.Event()
    allow_commit = threading.Event()
    errors: list[BaseException] = []

    def paused_create_schema(connection: sqlite3.Connection) -> None:
        real_create_schema(connection)
        entered_schema.set()
        assert allow_commit.wait(timeout=5.0), "test timed out releasing record_projection"

    monkeypatch.setattr(registration_mod, "create_schema", paused_create_schema)

    def run_record() -> None:
        try:
            record_projection(
                db,
                name="fts",
                kind_set=("memory",),
                authority_head=head,
                embedder_fingerprint="d" * 64,
                counts={"admitted": 1, "skipped": {}},
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def run_build() -> None:
        try:
            CatalogBuilder(vault).build(db)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t_record = threading.Thread(target=run_record)
    t_record.start()
    assert entered_schema.wait(timeout=5.0), "record_projection never entered create_schema"

    t_build = threading.Thread(target=run_build)
    t_build.start()

    time.sleep(0.15)
    build_finished_early = not t_build.is_alive()

    allow_commit.set()
    t_record.join(timeout=10.0)
    t_build.join(timeout=10.0)

    assert errors == [], f"unexpected worker errors: {errors!r}"
    assert not build_finished_early, "build bypassed <db>.lock held by record_projection"
    by_name = _projection_by_name(db)
    assert "fts" in by_name, f"fts registration lost when build ran concurrently: {by_name!r}"
    assert by_name["fts"]["fresh"] is True


def test_build_generation_advances_past_registered_projection_generations(
    tmp_path: Path,
) -> None:
    """A rebuild must advance beyond every preserved projection generation."""
    vault, db, head = _seed_catalog(tmp_path)
    generations = [
        record_projection(
            db,
            name="fts",
            kind_set=("memory",),
            authority_head=head,
            embedder_fingerprint="b" * 64,
            counts={"admitted": 1, "skipped": {}},
        )
        for _ in range(2)
    ]

    result = CatalogBuilder(vault).build(db)

    assert generations == [2, 3]
    assert result.generation == 4
    by_name = _projection_by_name(db)
    assert by_name["shadow"]["generation"] == 4
    assert by_name["fts"]["generation"] == 3


def test_build_recovers_zero_byte_catalog_from_interrupted_initial_write(
    tmp_path: Path,
) -> None:
    """A zero-byte placeholder has no catalog state and can be rebuilt from L0."""
    vault = _make_synthetic_vault(tmp_path / "vault")
    db = tmp_path / "catalog.sqlite3"
    db.write_bytes(b"")

    result = CatalogBuilder(vault).build(db)

    assert result.generation == 1
    with sqlite3.connect(f"{db.absolute().as_uri()}?mode=ro", uri=True) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"


def test_build_rejects_nonempty_invalid_catalog_without_replacing_it(
    tmp_path: Path,
) -> None:
    vault = _make_synthetic_vault(tmp_path / "vault")
    db = tmp_path / "catalog.sqlite3"
    invalid_bytes = b"not a sqlite catalog"
    db.write_bytes(invalid_bytes)

    with pytest.raises(CatalogError, match="invalid_existing_catalog"):
        CatalogBuilder(vault).build(db)

    assert db.read_bytes() == invalid_bytes


def test_concurrent_record_projection_threads_serialize_cleanly(tmp_path: Path) -> None:
    """Two concurrent record_projection calls serialize and assign distinct generations."""
    _, db, head = _seed_catalog(tmp_path)
    barrier = threading.Barrier(2)
    gens: dict[str, int] = {}
    errors: list[BaseException] = []

    def worker(proj_name: str) -> None:
        try:
            barrier.wait(timeout=5.0)
            gens[proj_name] = record_projection(
                db,
                name=proj_name,
                kind_set=("memory",),
                authority_head=head,
                embedder_fingerprint="c" * 64,
                counts={"admitted": 1, "skipped": {}},
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("fts",))
    t2 = threading.Thread(target=worker, args=("qdrant",))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert errors == [], f"concurrent record_projection failed: {errors!r}"
    assert set(gens) == {"fts", "qdrant"}
    assert set(gens.values()) == {2, 3}, gens
    by_name = _projection_by_name(db)
    assert {"shadow", "fts", "qdrant"} <= set(by_name)


def test_record_projection_lock_timeout_when_lock_held(tmp_path: Path) -> None:
    """Negative case 1: external holder keeps <db>.lock; record_projection times out."""
    _, db, head = _seed_catalog(tmp_path)
    lock_path = db.with_name(db.name + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        started = time.monotonic()
        with pytest.raises(CatalogError, match="catalog_lock_timeout") as exc_info:
            record_projection(
                db,
                name="blocked",
                kind_set=("memory",),
                authority_head=head,
                embedder_fingerprint="a" * 64,
                counts={"admitted": 1, "skipped": {}},
                lock_timeout_seconds=0.12,
            )
        elapsed = time.monotonic() - started
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    assert isinstance(exc_info.value, TimeoutError), type(exc_info.value)
    assert str(db) not in str(exc_info.value) and str(lock_path) not in str(exc_info.value)
    assert 0.08 <= elapsed < 2.0, f"unexpected timeout duration: {elapsed:.3f}s"
    assert "blocked" not in _projection_by_name(db)


def test_record_projection_lock_timeout_when_held_by_subprocess(tmp_path: Path) -> None:
    """Cross-process negative case: child process holds <db>.lock; record_projection times out."""
    _, db, head = _seed_catalog(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    lock_path = db.with_name(db.name + ".lock")

    holder_code = (
        "import fcntl, os, sys; "
        "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600); "
        "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); "
        "print('LOCKED', flush=True); "
        "sys.stdin.readline()"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(lock_path)],
        env=_clean_subproc_env(home),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "LOCKED"
        with pytest.raises(TimeoutError, match="catalog_lock_timeout") as exc_info:
            record_projection(
                db,
                name="blocked_proc",
                kind_set=("memory",),
                authority_head=head,
                embedder_fingerprint="a" * 64,
                counts={"admitted": 1, "skipped": {}},
                lock_timeout_seconds=0.1,
            )
        assert isinstance(exc_info.value, CatalogError)
    finally:
        if holder.stdin is not None:
            holder.stdin.close()
        holder.wait(timeout=5.0)

    assert "blocked_proc" not in _projection_by_name(db)


def test_record_projection_zero_timeout_fails_immediately_when_locked(tmp_path: Path) -> None:
    """lock_timeout_seconds=0.0 performs one non-blocking attempt and fails closed if busy."""
    _, db, head = _seed_catalog(tmp_path)
    lock_path = db.with_name(db.name + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        started = time.monotonic()
        with pytest.raises(CatalogError, match="catalog_lock_timeout") as exc_info:
            record_projection(
                db,
                name="zero_wait",
                kind_set=("memory",),
                authority_head=head,
                embedder_fingerprint="a" * 64,
                counts={"admitted": 1, "skipped": {}},
                lock_timeout_seconds=0.0,
            )
        elapsed = time.monotonic() - started
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    assert isinstance(exc_info.value, TimeoutError)
    assert elapsed < 0.5, f"zero-timeout took too long: {elapsed:.3f}s"
    assert "zero_wait" not in _projection_by_name(db)


@pytest.mark.parametrize(
    "bad_timeout",
    [-0.1, -5, True, False, math.nan, math.inf, -math.inf, "1.0"],
    ids=["neg_float", "neg_int", "bool_true", "bool_false", "nan", "inf", "ninf", "str"],
)
def test_record_projection_invalid_lock_timeout_rejected_fail_closed(
    tmp_path: Path,
    bad_timeout: Any,
) -> None:
    """Invalid lock_timeout_seconds fails closed before opening or creating <db>.lock."""
    db = tmp_path / "fresh.sqlite3"
    lock_path = db.with_name(db.name + ".lock")
    with pytest.raises(ValueError, match="invalid_lock_timeout"):
        record_projection(
            db,
            name="bad",
            kind_set=("memory",),
            authority_head="a" * 64,
            embedder_fingerprint="b" * 64,
            counts={"admitted": 0, "skipped": {}},
            lock_timeout_seconds=bad_timeout,
        )
    assert not lock_path.exists()


def test_stale_lock_file_left_on_disk_does_not_block_record_projection(tmp_path: Path) -> None:
    """Negative case 2: leftover <db>.lock file with no active flock does not block writes."""
    _, db, head = _seed_catalog(tmp_path)
    lock_path = db.with_name(db.name + ".lock")
    lock_path.write_text("stale-pid=999999\n", encoding="utf-8")
    before_inode = lock_path.stat().st_ino

    generation = record_projection(
        db,
        name="fts_after_stale",
        kind_set=("memory",),
        authority_head=head,
        embedder_fingerprint="b" * 64,
        counts={"admitted": 1, "skipped": {}},
    )
    assert generation == 2
    assert "fts_after_stale" in _projection_by_name(db)
    # Lock file must stay on disk (never unlinked) so concurrent flock waiters share one inode.
    assert lock_path.is_file()
    assert lock_path.stat().st_ino == before_inode


def test_crashed_holder_leaves_lock_file_and_record_projection_recovers(tmp_path: Path) -> None:
    """A holder process that dies via os._exit leaves <db>.lock behind; OS releases flock."""
    _, db, head = _seed_catalog(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    lock_path = db.with_name(db.name + ".lock")

    crash_code = (
        "import fcntl, os, sys; "
        "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600); "
        "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); "
        "os.write(fd, b'crashed-holder\\n'); "
        "os._exit(1)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", crash_code, str(lock_path)],
        env=_clean_subproc_env(home),
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    assert proc.returncode == 1
    assert lock_path.is_file()

    generation = record_projection(
        db,
        name="recovered",
        kind_set=("memory",),
        authority_head=head,
        embedder_fingerprint="b" * 64,
        counts={"admitted": 1, "skipped": {}},
        lock_timeout_seconds=1.0,
    )
    assert generation == 2
    assert "recovered" in _projection_by_name(db)
    assert lock_path.is_file()


def test_symlink_lock_file_rejected_fail_closed(tmp_path: Path) -> None:
    """A symlink at <db>.lock must be rejected without following or modifying its target."""
    _, db, head = _seed_catalog(tmp_path)
    lock_path = db.with_name(db.name + ".lock")
    if lock_path.exists():
        lock_path.unlink()
    outside_target = tmp_path / "outside.txt"
    outside_target.write_text("untouched", encoding="utf-8")
    lock_path.symlink_to(outside_target)

    with pytest.raises(CatalogError, match="catalog_lock_invalid") as exc_info:
        record_projection(
            db,
            name="symlink_lock",
            kind_set=("memory",),
            authority_head=head,
            embedder_fingerprint="b" * 64,
            counts={"admitted": 1, "skipped": {}},
        )
    assert str(outside_target) not in str(exc_info.value)
    assert outside_target.read_text(encoding="utf-8") == "untouched"
    assert "symlink_lock" not in _projection_by_name(db)


def test_symlink_database_rejected_fail_closed(tmp_path: Path) -> None:
    """A symlink database path must be rejected fail-closed."""
    _, db, head = _seed_catalog(tmp_path)
    link_db = tmp_path / "catalog-link.sqlite3"
    link_db.symlink_to(db)

    with pytest.raises(CatalogError, match="catalog_database_symlink") as exc_info:
        record_projection(
            link_db,
            name="symlink_db",
            kind_set=("memory",),
            authority_head=head,
            embedder_fingerprint="b" * 64,
            counts={"admitted": 1, "skipped": {}},
        )
    assert str(db) not in str(exc_info.value)
    assert "symlink_db" not in _projection_by_name(db)


def test_validation_error_releases_lock_cleanly(tmp_path: Path) -> None:
    """Accounting or authority validation failure releases <db>.lock cleanly."""
    _, db, head = _seed_catalog(tmp_path)
    lock_path = db.with_name(db.name + ".lock")

    with pytest.raises(ValueError, match="projection_accounting_mismatch"):
        record_projection(
            db,
            name="bad_counts",
            kind_set=("memory",),
            authority_head=head,
            embedder_fingerprint="b" * 64,
            counts={"admitted": 99, "skipped": {}},
        )
    with pytest.raises(ValueError, match="projection_authority_mismatch"):
        record_projection(
            db,
            name="bad_head",
            kind_set=("memory",),
            authority_head="0" * 64,
            embedder_fingerprint="b" * 64,
            counts={"admitted": 1, "skipped": {}},
        )

    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_lock_file_created_with_0600_mode(tmp_path: Path) -> None:
    """When record_projection creates <db>.lock itself, permissions are 0o600."""
    _, db, head = _seed_catalog(tmp_path)
    lock_path = db.with_name(db.name + ".lock")
    if lock_path.exists():
        lock_path.unlink()

    record_projection(
        db,
        name="perm_check",
        kind_set=("memory",),
        authority_head=head,
        embedder_fingerprint="b" * 64,
        counts={"admitted": 1, "skipped": {}},
    )
    assert lock_path.is_file()
    assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600

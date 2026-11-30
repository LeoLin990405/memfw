"""Black-box acceptance tests: catalog SQLite has exactly one writer.

Scope (inbox kimi.md rev41, 2026-11-27):

* DDD.md QUESTION-3 — ``record_projection`` takes no lock while
  ``CatalogBuilder.build`` replaces the whole database, so a registration
  that completes while a build is in flight can be swallowed by the later
  whole-database replacement.
* catalog-store-v1 §7 — every build installs a complete temporary database
  atomically; a second writer must not race the lock and overwrite a
  generation based on another input snapshot.

Behavioural requirements under test (from the task spec, not from the
implementation):

1. A projection registration that *completes* before/concurrently with a
   whole-catalogue build must still be present after the build finishes.
   (``test_sequential_completed_registration_survives_rebuild``,
    ``test_race_registration_during_build_is_not_swallowed``)
2. A lock wait must end in an explicit error, never in a silent success
   while the single-writer lock is held.
   (``test_lock_wait_raises_error_not_silent_success``)
3. A stale lock file (left behind after a crash) must not block later
   operations forever.
   (``test_stale_lock_file_does_not_block_operations``)

Fixture notes
-------------

All fixtures use synthetic data under ``tmp_path``. The sequential, lock-wait,
and stale-lock cases use a minimal catalogue created through the public
``create_schema`` API. The race case uses a catalogue built from its synthetic
vault, then reads the published shadow projection snapshot before registering.
"""

from __future__ import annotations

import fcntl
import json
import multiprocessing
import sqlite3
import time
from pathlib import Path

from memfw_catalog.builder import CatalogBuilder
from memfw_catalog.registration import record_projection
from memfw_catalog.store import create_schema

HEAD = "a" * 64
OBJECT_HASH = "a" * 64
FINGERPRINT = "synthetic-embedder-fingerprint"
KIND_SET = ("memory",)
COUNTS = {"admitted": 1, "skipped": {}}

BIG_VAULT_MEMORIES = 12000
LOCK_ACQUIRE_DEADLINE_SECONDS = 30.0
LOCK_WAIT_DEADLINE_SECONDS = 60.0


def _make_vault(root: Path, memories: int) -> None:
    root.mkdir(parents=True)
    mem = root / "memories"
    mem.mkdir()
    for i in range(memories):
        (mem / f"mem-{i:05d}.md").write_text(
            f"---\nid: mem-{i:05d}\ntitle: Synthetic {i}\ntype: memory\n"
            "tenant: tenant-a\nprivacy: public\nstatus: confirmed\n"
            "lifecycle: active\ntier: hot\nis_stub: false\nlayer: current\n"
            f"tags: [fleet_path:synthetic/mem-{i:05d}]\n---\n\nbody {i}\n",
            encoding="utf-8",
        )


def _make_catalogue(database: Path) -> None:
    with sqlite3.connect(database) as connection:
        create_schema(connection)
        connection.execute(
            "INSERT INTO objects(ref,kind,tenant,privacy,content_hash,input_hash,metadata) "
            "VALUES('mem:a','memory','','public',?,?,'{}')",
            (OBJECT_HASH, OBJECT_HASH),
        )
        connection.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('authority_head', ?)", (HEAD,)
        )


def _projection_names(database: Path) -> set[str]:
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        return {row[0] for row in connection.execute("SELECT name FROM projections")}


def _quick_check(database: Path) -> str:
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        return connection.execute("PRAGMA quick_check").fetchone()[0]


def _shadow_snapshot(database: Path) -> tuple[str, tuple[str, ...], dict]:
    """Read the builder's published authority head, kinds, and counts."""
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        row = connection.execute(
            "SELECT kind_set, authority_head, counts FROM projections WHERE name='shadow'"
        ).fetchone()
    assert row is not None, "builder did not publish its shadow projection"
    kind_set, authority_head, counts = row
    return authority_head, tuple(json.loads(kind_set)), json.loads(counts)


def _run_build(root: str, database: str, queue: multiprocessing.Queue) -> None:
    started = time.time()
    try:
        CatalogBuilder(root).build(database)
        queue.put(("build", "ok", round(time.time() - started, 2)))
    except Exception as exc:  # noqa: BLE001 - report exact failure to the parent
        queue.put(("build", f"error:{type(exc).__name__}:{exc}", round(time.time() - started, 2)))


def _run_record(
    database: str,
    name: str,
    queue: multiprocessing.Queue,
    authority_head: str = HEAD,
    counts: dict = COUNTS,
    kind_set: tuple[str, ...] = KIND_SET,
) -> None:
    started = time.time()
    try:
        record_projection(
            database,
            name=name,
            kind_set=kind_set,
            authority_head=authority_head,
            embedder_fingerprint=FINGERPRINT,
            counts=dict(counts),
        )
        queue.put((name, "ok", round(time.time() - started, 2)))
    except Exception as exc:  # noqa: BLE001 - report exact failure to the parent
        queue.put((name, f"error:{type(exc).__name__}:{exc}", round(time.time() - started, 2)))


def _hold_lock(
    lock_path: str,
    held_tx,
    release_rx,
) -> None:
    handle = open(lock_path, "a+", encoding="utf-8")
    fcntl.flock(handle, fcntl.LOCK_EX)
    held_tx.send("held")
    release_rx.recv()
    fcntl.flock(handle, fcntl.LOCK_UN)
    handle.close()


def _wait_for_lock_holder(lock_path: Path, deadline: float) -> bool:
    """Return when a writer holds the lock, without blocking that writer."""
    while time.time() < deadline:
        with lock_path.open("a+", encoding="utf-8") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)
        time.sleep(0.01)
    return False


def _collect(queue: multiprocessing.Queue, expected: int, deadline: float) -> dict:
    results: dict = {}
    while len(results) < expected and time.time() < deadline:
        try:
            item = queue.get(timeout=5)
        except Exception:
            continue
        results[item[0]] = item[1:]
    return results


def _stop(process: multiprocessing.Process) -> None:
    if process.is_alive():
        process.terminate()
        process.join(timeout=5)


def test_sequential_completed_registration_survives_rebuild(tmp_path: Path) -> None:
    """A registration completed before a build must not be swallowed.

    Requirement: DDD.md QUESTION-3 / inbox rev41 — when a projection
    registration completes first and a whole-catalogue build completes
    later, the build must not lose the earlier registration.
    Scenario: sequential — record_projection completes on a synthetic
    catalogue, then CatalogBuilder.build replaces the database; the probe
    row must still be present and the catalogue must pass quick_check.
    """
    root = tmp_path / "vault"
    _make_vault(root, memories=1)
    database = tmp_path / "catalog.sqlite3"
    _make_catalogue(database)
    record_projection(
        database,
        name="probe-sequential",
        kind_set=KIND_SET,
        authority_head=HEAD,
        embedder_fingerprint=FINGERPRINT,
        counts=dict(COUNTS),
    )
    assert "probe-sequential" in _projection_names(database)
    CatalogBuilder(root).build(database)
    assert "probe-sequential" in _projection_names(database), (
        "a registration that completed before the build was lost by the build"
    )
    assert _quick_check(database) == "ok"


def test_race_registration_during_build_is_not_swallowed(tmp_path: Path) -> None:
    """A registration completing mid-build must not be swallowed either.

    Requirement: DDD.md QUESTION-3 / inbox rev41 — catalog SQLite has a
    single writer; record_projection and CatalogBuilder.build running
    concurrently must not lose a completed registration.
    Scenario: race — build a large synthetic catalogue, register against
    its published authority snapshot, then start a rebuild. The registration
    process launches after the rebuild holds the single-writer lock. Both
    operations must complete and the registration must be present afterward.
    """
    root = tmp_path / "vault"
    _make_vault(root, memories=BIG_VAULT_MEMORIES)
    database = tmp_path / "catalog.sqlite3"
    # Seed a real catalogue first, then register and rebuild against the same
    # unchanged synthetic authority. This keeps the registration's head and
    # accounting valid under the projection contract.
    CatalogBuilder(root).build(database)
    authority_head, kind_set, counts = _shadow_snapshot(database)
    assert counts["admitted"] + sum(counts["skipped"].values()) == BIG_VAULT_MEMORIES
    queue: multiprocessing.Queue = multiprocessing.Queue()
    build = multiprocessing.Process(
        target=_run_build, args=(str(root), str(database), queue)
    )
    record: multiprocessing.Process | None = None
    try:
        build.start()
        lock_path = tmp_path / f"{database.name}.lock"
        assert _wait_for_lock_holder(
            lock_path, time.time() + LOCK_ACQUIRE_DEADLINE_SECONDS
        ), "catalogue rebuild did not acquire its lock before the deadline"
        assert build.is_alive(), "catalogue rebuild exited while its lock was held"
        record = multiprocessing.Process(
            target=_run_record,
            args=(str(database), "probe-race", queue, authority_head, counts, kind_set),
        )
        record.start()
        results = _collect(queue, expected=2, deadline=time.time() + 120)
        build.join(timeout=30)
        record.join(timeout=30)
        assert "build" in results, f"build did not report within the deadline: {results}"
        assert results["build"][0] == "ok", f"build failed: {results['build']}"
        assert "probe-race" in results, (
            f"record did not report within the deadline: {results}"
        )
        assert results["probe-race"][0] == "ok", (
            f"registration did not complete: {results['probe-race']}"
        )
        names = _projection_names(database)
        assert "probe-race" in names, (
            f"registration completed ({results['probe-race']}) but is absent after the "
            f"build ({sorted(names)}): the build swallowed a completed registration"
        )
        assert _quick_check(database) == "ok"
    finally:
        _stop(build)
        if build.pid is not None:
            build.join(timeout=5)
        if record is not None:
            _stop(record)
            if record.pid is not None:
                record.join(timeout=5)


def test_lock_wait_raises_error_not_silent_success(tmp_path: Path) -> None:
    """Waiting on the single-writer lock must end in an error, not silence.

    Requirement: inbox rev41 — 锁等待超时要报错退出而不是静默 (a lock wait
    timeout must exit with an error, never silently).
    Scenario: lock wait — another process holds ``<database>.lock`` for the
    whole observation window; record_projection must not succeed while the
    lock is held.  It must terminate with an explicit error within
    LOCK_WAIT_DEADLINE_SECONDS, leaving the catalogue unchanged.  At the
    5ba8117a baseline record_projection takes no lock at all, so it
    silently succeeds and this test is red.
    """
    root = tmp_path / "vault"
    _make_vault(root, memories=1)
    database = tmp_path / "catalog.sqlite3"
    _make_catalogue(database)
    lock_path = tmp_path / f"{database.name}.lock"
    held_rx, held_tx = multiprocessing.Pipe(duplex=False)
    release_rx, release_tx = multiprocessing.Pipe(duplex=False)
    holder = multiprocessing.Process(
        target=_hold_lock, args=(str(lock_path), held_tx, release_rx)
    )
    holder.start()
    assert held_rx.recv() == "held"
    queue: multiprocessing.Queue = multiprocessing.Queue()
    record = multiprocessing.Process(
        target=_run_record, args=(str(database), "probe-locked", queue)
    )
    started = time.time()
    record.start()
    results = _collect(queue, expected=1, deadline=started + LOCK_WAIT_DEADLINE_SECONDS)
    outcome = results.get("probe-locked")
    release_tx.send("release")
    holder.join(timeout=10)
    record.join(timeout=10)
    _stop(holder)
    _stop(record)
    assert outcome is not None, (
        f"record_projection neither succeeded nor errored within "
        f"{LOCK_WAIT_DEADLINE_SECONDS}s while the lock was held"
    )
    assert outcome[0] != "ok", (
        f"record_projection silently succeeded ({outcome}) while another process "
        "held the single-writer lock"
    )
    assert "probe-locked" not in _projection_names(database), (
        "a failed registration left a partial projections row behind"
    )


def test_stale_lock_file_does_not_block_operations(tmp_path: Path) -> None:
    """A leftover lock file must not wedge later writers.

    Requirement: inbox rev41 — 残留锁文件不能让后续操作永久卡住 (a stale
    lock file must not block later operations forever).
    Scenario: stale lock — ``<database>.lock`` exists with junk content
    (simulating a crashed writer) and no process holds it; both
    record_projection and CatalogBuilder.build must complete promptly.
    """
    root = tmp_path / "vault"
    _make_vault(root, memories=1)
    database = tmp_path / "catalog.sqlite3"
    _make_catalogue(database)
    lock_path = tmp_path / f"{database.name}.lock"
    lock_path.write_text("pid 99999999 crashed 2001-01-01T00:00:00Z\n", encoding="utf-8")
    queue: multiprocessing.Queue = multiprocessing.Queue()
    record = multiprocessing.Process(
        target=_run_record, args=(str(database), "probe-stale", queue)
    )
    build = multiprocessing.Process(
        target=_run_build, args=(str(root), str(database), queue)
    )
    started = time.time()
    record.start()
    record.join(timeout=30)
    build.start()
    build.join(timeout=60)
    _stop(record)
    _stop(build)
    results = _collect(queue, expected=2, deadline=started + 90)
    assert results.get("probe-stale", ("missing",))[0] == "ok", (
        f"record_projection was blocked or failed by a stale lock file: {results}"
    )
    assert results.get("build", ("missing",))[0] == "ok", (
        f"CatalogBuilder.build was blocked or failed by a stale lock file: {results}"
    )
    assert "probe-stale" in _projection_names(database)
    assert _quick_check(database) == "ok"

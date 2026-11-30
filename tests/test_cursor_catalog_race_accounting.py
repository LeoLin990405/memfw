"""Canon TDD: mid-build registration must not hit post-replace accounting (rev 32).

Synthetic vaults under ``tmp_path`` only. Mirrors the acceptance race shape:
a small live catalogue receives ``record_projection`` while a large-vault build
is in flight; after the build, the probe row must still be present and the
registration itself must have completed without ``projection_accounting_mismatch``.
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

FINGERPRINT = "synthetic-embedder-fingerprint"
BIG_VAULT_MEMORIES = 12000
LOCK_ACQUIRE_DEADLINE_SECONDS = 30.0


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


def _projection_names(database: Path) -> set[str]:
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        return {row[0] for row in connection.execute("SELECT name FROM projections")}


def _shadow_snapshot(database: Path) -> tuple[str, tuple[str, ...], dict[str, object]]:
    """Read the catalogue builder's published head, kinds, and accounting."""
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        row = connection.execute(
            "SELECT kind_set, authority_head, counts FROM projections WHERE name='shadow'"
        ).fetchone()
    assert row is not None, "builder did not publish its shadow projection"
    kind_set, authority_head, counts = row
    parsed_counts = json.loads(counts)
    assert isinstance(parsed_counts, dict)
    return str(authority_head), tuple(json.loads(kind_set)), parsed_counts


def _wait_for_lock_holder(lock_path: Path, deadline: float) -> bool:
    """Return when a writer holds the catalogue lock, without blocking it."""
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


def _run_build(root: str, database: str, queue: multiprocessing.Queue[object]) -> None:
    started = time.time()
    try:
        CatalogBuilder(root).build(database)
        queue.put(("build", "ok", round(time.time() - started, 2)))
    except Exception as exc:  # noqa: BLE001
        queue.put(("build", f"error:{type(exc).__name__}:{exc}", round(time.time() - started, 2)))


def _run_record(
    database: str,
    name: str,
    queue: multiprocessing.Queue[object],
    authority_head: str,
    counts: dict[str, object],
    kind_set: tuple[str, ...],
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
    except Exception as exc:  # noqa: BLE001
        queue.put((name, f"error:{type(exc).__name__}:{exc}", round(time.time() - started, 2)))


def _collect(
    queue: multiprocessing.Queue[object], expected: int, deadline: float
) -> dict[str, tuple[object, ...]]:
    results: dict[str, tuple[object, ...]] = {}
    while len(results) < expected and time.time() < deadline:
        try:
            item = queue.get(timeout=5)
        except Exception:
            continue
        assert isinstance(item, tuple) and len(item) >= 2
        key = item[0]
        assert isinstance(key, str)
        results[key] = tuple(item[1:])
    return results


def _stop(process: multiprocessing.Process) -> None:
    if process.is_alive():
        process.terminate()
        process.join(timeout=5)


def test_race_registration_during_build_completes_without_accounting_mismatch(
    tmp_path: Path,
) -> None:
    """Registration mid-build must finish on the live DB and survive replace."""
    root = tmp_path / "vault"
    _make_vault(root, memories=BIG_VAULT_MEMORIES)
    database = tmp_path / "catalog.sqlite3"
    initial = CatalogBuilder(root).build(database)
    authority_head, kind_set, counts = _shadow_snapshot(database)
    assert initial.authority_head == authority_head
    assert counts["admitted"] + sum(counts["skipped"].values()) == BIG_VAULT_MEMORIES
    queue: multiprocessing.Queue[object] = multiprocessing.Queue()
    build = multiprocessing.Process(target=_run_build, args=(str(root), str(database), queue))
    record: multiprocessing.Process | None = None
    try:
        build.start()
        lock_path = database.with_name(database.name + ".lock")
        assert _wait_for_lock_holder(lock_path, time.time() + LOCK_ACQUIRE_DEADLINE_SECONDS), (
            "catalogue rebuild did not acquire its lock before the deadline"
        )
        assert build.is_alive(), "catalogue rebuild exited while its lock was held"
        record = multiprocessing.Process(
            target=_run_record,
            args=(str(database), "probe-race", queue, authority_head, counts, kind_set),
        )
        record.start()
        results = _collect(queue, expected=2, deadline=time.time() + 120)
        build.join(timeout=60)
        record.join(timeout=30)
        assert "build" in results, f"build did not report: {results}"
        assert results["build"][0] == "ok", f"build failed: {results['build']}"
        assert "probe-race" in results, f"record did not report: {results}"
        assert results["probe-race"][0] == "ok", (
            f"registration did not complete: {results['probe-race']}"
        )
        assert "probe-race" in _projection_names(database), (
            "build swallowed a registration that completed mid-flight"
        )
    finally:
        _stop(build)
        if build.pid is not None:
            build.join(timeout=5)
        if record is not None:
            _stop(record)
            if record.pid is not None:
                record.join(timeout=5)
        queue.close()
        queue.join_thread()

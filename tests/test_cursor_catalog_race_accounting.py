"""Canon TDD: mid-build registration must not hit post-replace accounting (rev 32).

Synthetic vaults under ``tmp_path`` only. Mirrors the acceptance race shape:
a small live catalogue receives ``record_projection`` while a large-vault build
is in flight; after the build, the probe row must still be present and the
registration itself must have completed without ``projection_accounting_mismatch``.
"""

from __future__ import annotations

import multiprocessing
import sqlite3
import time
from pathlib import Path

from memfw_catalog.builder import CatalogBuilder
from memfw_catalog.registration import record_projection
from memfw_catalog.store import create_schema

HEAD = "a" * 64
OBJECT_HASH = "b" * 64
FINGERPRINT = "synthetic-embedder-fingerprint"
KIND_SET = ("memory",)
COUNTS = {"admitted": 1, "skipped": {}}
BIG_VAULT_MEMORIES = 12000
RACE_RECORD_OFFSET_SECONDS = 2.0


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
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('authority_head', ?)",
            (HEAD,),
        )


def _projection_names(database: Path) -> set[str]:
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        return {row[0] for row in connection.execute("SELECT name FROM projections")}


def _run_build(root: str, database: str, queue: "multiprocessing.Queue[object]") -> None:
    started = time.time()
    try:
        CatalogBuilder(root).build(database)
        queue.put(("build", "ok", round(time.time() - started, 2)))
    except Exception as exc:  # noqa: BLE001
        queue.put(
            ("build", f"error:{type(exc).__name__}:{exc}", round(time.time() - started, 2))
        )


def _run_record(database: str, name: str, queue: "multiprocessing.Queue[object]") -> None:
    started = time.time()
    try:
        record_projection(
            database,
            name=name,
            kind_set=KIND_SET,
            authority_head=HEAD,
            embedder_fingerprint=FINGERPRINT,
            counts=dict(COUNTS),
        )
        queue.put((name, "ok", round(time.time() - started, 2)))
    except Exception as exc:  # noqa: BLE001
        queue.put(
            (name, f"error:{type(exc).__name__}:{exc}", round(time.time() - started, 2))
        )


def _collect(
    queue: "multiprocessing.Queue[object]", expected: int, deadline: float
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
    _make_catalogue(database)
    queue: multiprocessing.Queue[object] = multiprocessing.Queue()
    build = multiprocessing.Process(
        target=_run_build, args=(str(root), str(database), queue)
    )
    started = time.time()
    build.start()
    time.sleep(RACE_RECORD_OFFSET_SECONDS)
    record = multiprocessing.Process(
        target=_run_record, args=(str(database), "probe-race", queue)
    )
    record.start()
    results = _collect(queue, expected=2, deadline=started + 120)
    build.join(timeout=60)
    record.join(timeout=30)
    _stop(build)
    _stop(record)
    assert "build" in results, f"build did not report: {results}"
    assert results["build"][0] == "ok", f"build failed: {results['build']}"
    assert "probe-race" in results, f"record did not report: {results}"
    assert results["probe-race"][0] == "ok", (
        f"registration did not complete: {results['probe-race']}"
    )
    assert "probe-race" in _projection_names(database), (
        "build swallowed a registration that completed mid-flight"
    )

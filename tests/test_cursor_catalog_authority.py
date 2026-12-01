"""Canon TDD: catalog authority head + build lock timeout (rev 30 / Q1 + §7).

Synthetic vaults under ``tmp_path`` only. Covers:

1. ``record_projection`` must accept the catalogue's stored ``authority_head``
   after a real ``CatalogBuilder.build`` (Q1 / projection_authority_mismatch).
2. ``CatalogBuilder.build`` must fail with ``catalog_lock_timeout`` within the
   configured wait instead of blocking forever when ``<db>.lock`` is held (§7).
"""

from __future__ import annotations

import fcntl
import os
import sqlite3
import time
from pathlib import Path

import pytest
from memfw_catalog.builder import CatalogBuilder
from memfw_catalog.registration import projection_health, record_projection


def _write_memory(vault: Path, name: str = "mem-one") -> None:
    mem = vault / "memories"
    mem.mkdir(parents=True, exist_ok=True)
    (mem / f"{name}.md").write_text(
        "---\n"
        f"id: {name}\n"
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


def _built_catalog(tmp_path: Path) -> tuple[Path, Path, str, int]:
    vault = tmp_path / "vault"
    _write_memory(vault)
    database = tmp_path / "catalog.sqlite3"
    result = CatalogBuilder(vault).build(database)
    with sqlite3.connect(f"{database.absolute().as_uri()}?mode=ro", uri=True) as connection:
        meta = dict(connection.execute("SELECT key, value FROM meta").fetchall())
        memory_count = connection.execute(
            "SELECT COUNT(*) FROM objects WHERE kind = 'memory'"
        ).fetchone()[0]
    assert meta.get("memory_meta_items_sha256"), meta
    assert meta.get("authority_head") == result.authority_head
    return vault, database, result.authority_head, int(memory_count)


def test_record_projection_accepts_inventory_authority_head_on_built_catalog(
    tmp_path: Path,
) -> None:
    """Q1: inventory authority_head must be accepted on a builder-produced catalogue."""
    _, database, head, memory_count = _built_catalog(tmp_path)

    generation = record_projection(
        database,
        name="probe-inventory",
        kind_set=("memory",),
        authority_head=head,
        embedder_fingerprint="e" * 64,
        counts={"admitted": memory_count, "skipped": {}},
    )

    assert generation >= 1
    by_name = {row["name"]: row for row in projection_health(database)}
    assert "probe-inventory" in by_name
    assert by_name["probe-inventory"]["authority_head"] == head
    assert by_name["probe-inventory"]["fresh"] is True


def test_record_projection_rejects_foreign_authority_head_on_built_catalog(
    tmp_path: Path,
) -> None:
    """A head that is not the inventory snapshot must still fail closed."""
    _, database, head, memory_count = _built_catalog(tmp_path)
    foreign = "0" * 64
    assert foreign != head

    with pytest.raises(ValueError, match="projection_authority_mismatch"):
        record_projection(
            database,
            name="probe-foreign",
            kind_set=("memory",),
            authority_head=foreign,
            embedder_fingerprint="e" * 64,
            counts={"admitted": memory_count, "skipped": {}},
        )
    assert "probe-foreign" not in {row["name"] for row in projection_health(database)}


def _build_under_held_lock(
    vault: Path,
    database: Path,
    *,
    env_timeout: str,
    join_seconds: float,
) -> tuple[str, float]:
    """Hold ``<db>.lock`` in-process and run build in a child; return (status, elapsed)."""
    import subprocess
    import sys

    lock_path = database.with_name(database.name + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        env = os.environ.copy()
        for key in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "no_proxy",
        ):
            env.pop(key, None)
        env["MEMFW_CATALOG_LOCK_TIMEOUT"] = env_timeout
        script = (
            "from memfw_catalog.builder import CatalogBuilder, CatalogError\n"
            f"try:\n"
            f"    CatalogBuilder({str(vault)!r}).build({str(database)!r})\n"
            f"except CatalogError as exc:\n"
            f"    print(type(exc).__name__ + ':' + str(exc))\n"
            f"    raise SystemExit(2)\n"
            f"print('ok')\n"
        )
        started = time.monotonic()
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            stdout, _ = proc.communicate(timeout=join_seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=5)
            return "hung", time.monotonic() - started
        elapsed = time.monotonic() - started
        if proc.returncode == 2 and "catalog_lock_timeout" in (stdout or ""):
            return "catalog_lock_timeout", elapsed
        return f"exit:{proc.returncode}:{stdout!r}", elapsed
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_build_lock_timeout_when_lock_held(tmp_path: Path) -> None:
    """§7: build must raise catalog_lock_timeout instead of waiting forever."""
    vault, database, _, _ = _built_catalog(tmp_path)
    status, elapsed = _build_under_held_lock(
        vault, database, env_timeout="1", join_seconds=5.0
    )
    assert status == "catalog_lock_timeout", status
    assert elapsed < 5.0, f"build blocked too long: {elapsed:.2f}s"
    with sqlite3.connect(f"{database.absolute().as_uri()}?mode=ro", uri=True) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"


def test_build_respects_memfw_catalog_lock_timeout_env(tmp_path: Path) -> None:
    """MEMFW_CATALOG_LOCK_TIMEOUT (positive int seconds) must bound build's lock wait."""
    vault, database, _, _ = _built_catalog(tmp_path)
    status, elapsed = _build_under_held_lock(
        vault, database, env_timeout="2", join_seconds=6.0
    )
    assert status == "catalog_lock_timeout", status
    assert 1.5 <= elapsed < 5.0, f"env timeout not respected: {elapsed:.2f}s"

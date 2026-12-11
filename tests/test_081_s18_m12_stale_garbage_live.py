"""0.8.1 step 18 Minor 12: an empty or corrupt ``.live`` older than one hour is not in use.

A fresh garbage mark still protects the private index. A mark older than one
hour must not hide a finished private index from ``memfw recover``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from memfw.attachments.proxies import private_index_in_use, proxy_index_file
from memfw.cli import app
from memfw.core.repository import Repository
from memfw.index.proxies import proxy_index_residue

_RUNNER = CliRunner()
_HOUR_S = 3600.0


def _vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    vault = home / "vault"
    vault.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_CACHE_DIR", raising=False)
    Repository(vault).init()
    return vault


def _plant(vault: Path, body: bytes, age_s: float) -> tuple[Path, Path]:
    shared = proxy_index_file(vault)
    shared.parent.mkdir(parents=True, exist_ok=True)
    private = shared.with_name(f".{shared.name}.0badlea5.private")
    connection = sqlite3.connect(private)
    connection.execute(
        "CREATE TABLE segment_rows ("
        "ref TEXT, proxy_id TEXT, n INT, attachment_id TEXT, kind TEXT, "
        "locator TEXT, coverage TEXT, tenant TEXT, privacy TEXT, text TEXT)"
    )
    connection.execute("CREATE TABLE proxy_segments (ref TEXT, text TEXT)")
    connection.execute(
        "INSERT INTO segment_rows VALUES "
        "('p1:1', 'p1', 1, 'att-x', 'k', 'l', 'c', '', 'public', 'secret text')"
    )
    connection.execute("INSERT INTO proxy_segments VALUES ('p1:1', 'secret text')")
    connection.commit()
    connection.close()
    lease = private.with_name(private.name + ".live")
    lease.write_bytes(body)
    stamp = time.time() - age_s
    os.utime(lease, (stamp, stamp))
    return private, lease


@pytest.mark.parametrize("body", [b"", b"not-a-pid\n"])
def test_recover_drops_a_private_index_held_by_an_old_garbage_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: bytes,
) -> None:
    vault = _vault(tmp_path, monkeypatch)
    private, lease = _plant(vault, body, _HOUR_S + 1)
    assert private_index_in_use(private) is False

    applied = _RUNNER.invoke(app, ["recover", "--root", str(vault)])
    assert applied.exit_code == 0, (applied.exit_code, applied.exception)
    assert json.loads(applied.stdout) == {"reconciled_memory_ids": []}
    assert not private.exists()
    assert not lease.exists()
    assert proxy_index_residue(vault, "att-x") == 0


def test_a_fresh_empty_lease_still_counts_as_in_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = _vault(tmp_path, monkeypatch)
    private, lease = _plant(vault, b"", 30)
    assert private_index_in_use(private) is True

    applied = _RUNNER.invoke(app, ["recover", "--root", str(vault)])
    assert applied.exit_code == 0, (applied.exit_code, applied.exception)
    assert private.is_file()
    assert lease.read_bytes() == b""
    assert proxy_index_residue(vault, "att-x") == 0

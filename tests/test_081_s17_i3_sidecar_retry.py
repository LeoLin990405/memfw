"""0.8.1 step 17 I3: a sidecar unlink failure must stay owned for the next recover.

The public ``memfw recover`` command is invoked in-process (the same Typer app
the audit probed) so one ``Path.unlink`` error can be injected. A fresh
``.live`` lease, its sidecar, and the rebuilt shared index must keep their
bytes. An older build's sidecar with no primary must be visible to the residue
check and removed by the next recover.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from memfw.attachments.proxies import (
    proxy_index_file,
    register_live_private_index,
    release_live_private_index,
)
from memfw.cli import app
from memfw.core.repository import Repository
from memfw.index.proxies import proxy_index_residue

_RUNNER = CliRunner()


def _empty_shared(path: Path) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE proxy_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.execute(
            "CREATE TABLE segment_rows ("
            "ref TEXT PRIMARY KEY, proxy_id TEXT NOT NULL, n INTEGER NOT NULL, "
            "attachment_id TEXT NOT NULL, kind TEXT NOT NULL, locator TEXT NOT NULL, "
            "coverage TEXT NOT NULL, tenant TEXT NOT NULL, privacy TEXT NOT NULL, "
            "text TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE VIRTUAL TABLE proxy_segments USING fts5("
            "ref UNINDEXED, text, tokenize='unicode61')"
        )
        connection.commit()
    finally:
        connection.close()
    return path.read_bytes()


def _recover(root: Path) -> object:
    return _RUNNER.invoke(app, ["recover", "--root", str(root)])


@pytest.mark.parametrize(
    ("case", "primary_name", "side_suffix", "orphan_name"),
    [
        (
            "private-wal",
            ".{name}.deadbeef.private",
            "-wal",
            ".{name}.aabbccddeeff0011.private-wal",
        ),
        (
            "tmp-journal",
            ".{name}.deadbeefdeadbeef.tmp",
            "-journal",
            ".{name}.0011223344556677.tmp-journal",
        ),
    ],
)
def test_sidecar_unlink_failure_is_retried_and_orphans_are_visible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    primary_name: str,
    side_suffix: str,
    orphan_name: str,
) -> None:
    """One injected unlink leaves the set owned; the next public recover clears it."""

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_CACHE_DIR", raising=False)
    root = home / "vault"
    Repository(root).init()
    shared = proxy_index_file(root, home=home)
    shared_bytes = _empty_shared(shared)
    live = shared.with_name(f".{shared.name}.cafebabe.private")
    live.write_text("still serving", encoding="utf-8")
    live_side = Path(f"{live}-wal")
    live_side.write_text("live sidecar", encoding="utf-8")
    assert register_live_private_index(live) is True
    lease = live.with_name(live.name + ".live")
    lease_bytes = lease.read_bytes()
    orphan = shared.with_name(orphan_name.format(name=shared.name))
    orphan.write_text("orphan sidecar", encoding="utf-8")
    try:
        assert proxy_index_residue(root, "synthetic-attachment", home=home) > 0, case
        primary = shared.with_name(primary_name.format(name=shared.name))
        primary.write_text("synthetic index", encoding="utf-8")
        side = Path(f"{primary}{side_suffix}")
        side.write_text("synthetic sidecar", encoding="utf-8")
        real_unlink = Path.unlink
        fired = False

        def fail_once(self: Path, *args: object, **kwargs: object) -> None:
            nonlocal fired
            if self == side and not fired:
                fired = True
                raise OSError(5, "synthetic transient I/O failure")
            real_unlink(self, *args, **kwargs)

        with patch.object(Path, "unlink", fail_once):
            first = _recover(root)
        assert first.exit_code == 0, (case, first.stdout, first.exception)
        assert json.loads(first.stdout) == {"reconciled_memory_ids": []}
        assert fired, case
        assert primary.is_file(), case
        assert side.is_file(), case
        assert shared.read_bytes() == shared_bytes
        assert lease.read_bytes() == lease_bytes
        assert live.is_file() and live_side.is_file()

        second = _recover(root)
        assert second.exit_code == 0, (case, second.stdout, second.exception)
        assert json.loads(second.stdout) == {"reconciled_memory_ids": []}
        assert not primary.exists(), case
        assert not side.exists(), case
        assert not orphan.exists(), case
        assert proxy_index_residue(root, "synthetic-attachment", home=home) == 0
        assert shared.read_bytes() == shared_bytes
        assert lease.read_bytes() == lease_bytes
        assert live.is_file() and live_side.is_file()
        assert live.read_text(encoding="utf-8") == "still serving"
    finally:
        release_live_private_index(live)

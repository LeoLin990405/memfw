"""Replacing vault.yaml while a reader holds it must not raise config_error.

``os.replace`` unlinks the inode the reader already opened. On this host that
updates ``st_ctime_ns`` and leaves the bytes, size, and mtime alone. The read
has a complete document and must return it. An in-place rewrite still changes
size or mtime; ``tests/test_081_vault_yaml_consumers.py`` covers that failure.
"""

from __future__ import annotations

import os
from pathlib import Path

from memfw.core.repository import Repository


def test_replace_during_read_returns_complete_snapshot(tmp_path: Path, monkeypatch) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    original = repository.read_config()
    published = repository.config_path.with_name("next-vault.yaml")
    published.write_bytes(repository.config_path.read_bytes() + b"race_marker: published\n")
    replaced = False
    original_read = os.read

    def read_then_replace(fd: int, size: int) -> bytes:
        nonlocal replaced
        data = original_read(fd, size)
        if replaced or not data:
            return data
        try:
            held = os.fstat(fd)
            current = os.stat(repository.config_path)
        except OSError:
            return data
        if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
            return data
        replaced = True
        os.replace(published, repository.config_path)
        return data

    monkeypatch.setattr(os, "read", read_then_replace)

    seen = repository.read_config()

    assert replaced
    assert seen == original or seen == {**original, "race_marker": "published"}
    assert b"race_marker: published\n" in repository.config_path.read_bytes()

"""0.8.1 step 13 I7: a failed private-index delete stays owned until a later cleanup."""

from __future__ import annotations

from pathlib import Path

import pytest

from memfw.attachments.proxies import (
    drop_proxy_index_file,
    proxy_index_file,
    register_live_private_index,
    release_live_private_index,
    retry_abandoned_private_indexes,
)
from memfw.index.proxies import ProxyIndex, proxy_index_residue


def _private(shared: Path) -> Path:
    return shared.with_name(f".{shared.name}.deadbeef.private")


def test_failed_unlink_is_retried_and_a_live_file_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = tmp_path / "proxy-index.sqlite"
    shared.parent.mkdir(parents=True, exist_ok=True)
    private = _private(shared)
    private.write_text("attachment segment", encoding="utf-8")
    index = ProxyIndex(shared)
    register_live_private_index(private)
    index.ephemeral = private
    real_unlink = Path.unlink

    def fail_once(self: Path, *args: object, **kwargs: object) -> None:
        if self == private:
            raise OSError(5, "synthetic transient unlink failure")
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_once)
    index.discard_ephemeral()
    monkeypatch.undo()
    assert private.is_file()
    retry_abandoned_private_indexes(shared)
    assert not private.exists()

    kept = _private(shared)
    kept.write_text("still serving", encoding="utf-8")
    register_live_private_index(kept)
    retry_abandoned_private_indexes(shared)
    assert kept.is_file()
    release_live_private_index(kept)
    retry_abandoned_private_indexes(shared)
    assert not kept.exists()


def test_purge_and_residue_see_a_finished_private_index(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    home = tmp_path / "home"
    shared = proxy_index_file(root, home=home)
    shared.parent.mkdir(parents=True)
    private = _private(shared)
    private.write_text("not sqlite", encoding="utf-8")
    assert proxy_index_residue(root, "att-1", home=home) == 1
    assert drop_proxy_index_file(root, home=home) is True
    assert not private.exists()
    assert proxy_index_residue(root, "att-1", home=home) == 0

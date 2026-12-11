"""0.8.1 step 18 Important 1: recover when the default cache path is a symlink.

``~/.local``, ``~/.local/share``, or ``~/.local/share/memfw`` may be a symlink
that moves the cache. ``memfw recover --apply`` must follow that real path and
exit 0. An interrupted attachment transaction must keep ``.pending.json`` until
attachment reconciliation finishes.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from memfw.attachments.proxies import proxy_index_file
from memfw.cli import app
from memfw.core.repository import Repository

_RUNNER = CliRunner()
_APPLY = {"reconciled_memory_ids": []}


def _invoke(root: Path, *args: str):
    return _RUNNER.invoke(app, [*args, "--root", str(root)])


def _home_and_vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "home"
    vault = home / "vault"
    vault.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_CACHE_DIR", raising=False)
    return home, vault


def _link_cache(home: Path, tmp_path: Path, level: str) -> None:
    target = tmp_path / f"elsewhere-{level.replace('/', '-')}"
    target.mkdir()
    if level == ".local":
        (home / ".local").symlink_to(target)
        return
    if level == ".local/share":
        (home / ".local").mkdir()
        (home / ".local" / "share").symlink_to(target)
        return
    (home / ".local" / "share").mkdir(parents=True)
    (home / ".local" / "share" / "memfw").symlink_to(target)


@pytest.mark.parametrize("level", [".local", ".local/share", ".local/share/memfw"])
def test_recover_apply_follows_a_symlink_in_the_default_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: str,
) -> None:
    home, vault = _home_and_vault(tmp_path, monkeypatch)
    _link_cache(home, tmp_path, level)
    Repository(vault).init()

    applied = _invoke(vault, "recover")
    assert applied.exit_code == 0, (applied.exit_code, applied.exception)
    assert json.loads(applied.stdout) == _APPLY


def test_recover_apply_on_a_plain_home_stays_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home, vault = _home_and_vault(tmp_path, monkeypatch)
    Repository(vault).init()

    applied = _invoke(vault, "recover")
    assert applied.exit_code == 0, (applied.exit_code, applied.exception)
    assert json.loads(applied.stdout) == _APPLY


def test_recover_apply_keeps_pending_until_attachment_reconcile_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, vault = _home_and_vault(tmp_path, monkeypatch)
    _link_cache(home, tmp_path, ".local")
    repository = Repository(vault)
    repository.init()
    (vault / "attachments").mkdir()
    stray = vault / "attachments" / "att-uncommitted.md.tmp"
    stray.write_text("interrupted attachment record temp\n", encoding="utf-8")
    repository.pending_path.write_text(
        json.dumps({"operation": "add_attachment_record", "targets": []}),
        encoding="utf-8",
    )

    dry = _invoke(vault, "recover", "--dry-run")
    assert dry.exit_code == 0, dry.stdout
    assert json.loads(dry.stdout) == {"pending": True, "writes": False}
    assert repository.pending_path.is_file()
    assert stray.is_file()

    applied = _invoke(vault, "recover")
    assert applied.exit_code == 0, (
        applied.exit_code,
        applied.exception,
        repository.pending_path.exists(),
        stray.exists(),
    )
    assert not repository.pending_path.exists()
    assert not stray.exists()
    assert json.loads(applied.stdout) == {
        "reconciled_memory_ids": ["attachments/att-uncommitted.md.tmp"]
    }


def test_failed_attachment_reconcile_does_not_drop_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home, vault = _home_and_vault(tmp_path, monkeypatch)
    repository = Repository(vault)
    repository.init()
    (vault / "attachments").mkdir()
    stray = vault / "attachments" / "att-uncommitted.md.tmp"
    stray.write_text("interrupted attachment record temp\n", encoding="utf-8")
    repository.pending_path.write_text(
        json.dumps({"operation": "add_attachment_record", "targets": []}),
        encoding="utf-8",
    )

    def fail(_events: object) -> list[str]:
        raise RuntimeError("attachment reconcile failed")

    monkeypatch.setattr(repository, "_reconcile_attachment_records", fail)
    with pytest.raises(RuntimeError, match="attachment reconcile failed"):
        repository.recover_pending()
    assert repository.pending_path.is_file()
    assert stray.is_file()


def test_recover_apply_cleans_when_home_is_the_vault_and_cache_links_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside-cache"
    outside.mkdir()
    (home / ".local" / "share").mkdir(parents=True)
    (home / ".local" / "share" / "memfw").symlink_to(outside)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_CACHE_DIR", raising=False)
    Repository(home).init()
    shared = proxy_index_file(home)
    shared.parent.mkdir(parents=True, exist_ok=True)
    private = shared.with_name(f".{shared.name}.0badlea5.private")
    private.write_text("stale private index\n", encoding="utf-8")
    assert shared.is_relative_to(outside)

    applied = _invoke(home, "recover")
    assert applied.exit_code == 0, (applied.exit_code, applied.exception)
    assert json.loads(applied.stdout) == _APPLY
    assert not private.exists()

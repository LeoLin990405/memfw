from __future__ import annotations

import os
import time
from pathlib import Path
from threading import Event

import pytest

from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.runtime import runtime as runtime_module
from memfw.runtime.vault_yaml import VaultYamlSnapshot
from tests.test_wire_fleet_notes_gateway import _call_tool, _init_vault_with_memory


def _start_gateway(tmp_path: Path) -> tuple[Gateway, Path]:
    vault = _init_vault_with_memory(tmp_path / "vault", {
        "mcp": {
            "fleet_compat": True,
            "notes_gateway": {
                "factory": "tests.test_wire_fleet_notes_gateway:make_slow_or_error_gateway",
                "options": {"mode": "sleep", "delay_seconds": 0.20},
                "timeout_seconds": 0.75,
            },
        },
        "runtime": {"recall": {"total_timeout_seconds": 0.075}},
    })
    gateway = Gateway(vault, app="codex")
    gateway.runtime.ensure_index(Repository(vault))
    return gateway, vault / "vault.yaml"


def test_fleet_first_request_budget_covers_slow_config_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gateway, _ = _start_gateway(tmp_path)
    real_read = Repository.read_config
    release = Event()

    def slow_read(repo: Repository) -> dict:
        release.wait(0.4)
        return real_read(repo)

    monkeypatch.setattr(Repository, "read_config", slow_read)
    started = time.monotonic()
    try:
        payload, failed = _call_tool(gateway, "recall", {"query": "calibration"}, capsys=capsys)
        elapsed = time.monotonic() - started
    finally:
        release.set()
    assert elapsed < 0.18, (elapsed, payload)
    assert not failed
    assert payload["degraded"]["notes"] == "source_timeout:notes"


def test_fleet_config_invalidation_checks_file_identity_and_bounds_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gateway, config = _start_gateway(tmp_path)
    initial, failed = _call_tool(gateway, "recall", {"query": "calibration"}, capsys=capsys)
    assert not failed
    assert initial["degraded"]["notes"] == "source_timeout:notes"

    before = config.stat()
    replacement = config.with_suffix(".updated")
    new_config = config.read_text(encoding="utf-8").replace("0.075", "0.475")
    replacement.write_text(new_config, encoding="utf-8")
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    replacement.replace(config)
    after = config.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)

    real_read = runtime_module.read_vault_yaml
    refresh_started = Event()
    release = Event()

    def blocked_read(root: Path) -> VaultYamlSnapshot:
        refresh_started.set()
        release.wait(0.4)
        return real_read(root)

    monkeypatch.setattr(runtime_module, "read_vault_yaml", blocked_read)
    started = time.monotonic()
    try:
        payload, failed = _call_tool(gateway, "recall", {"query": "calibration"}, capsys=capsys)
        elapsed = time.monotonic() - started
    finally:
        release.set()
    assert elapsed < 0.18, (elapsed, payload)
    assert not failed
    assert refresh_started.is_set()
    assert payload["degraded"]["memory"] == "source_timeout:memory"
    assert payload["degraded"]["notes"] == "source_timeout:notes"
    assert not payload["results"]

    monkeypatch.setattr(runtime_module, "read_vault_yaml", real_read)
    refreshed, failed = _call_tool(gateway, "recall", {"query": "calibration"}, capsys=capsys)
    assert not failed
    assert any(row["source"] == "notes" for row in refreshed["results"]), refreshed


def test_fleet_config_invalidation_survives_in_place_write_preserving_mtime(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    gateway, config = _start_gateway(tmp_path)
    before = config.stat()
    edited = config.read_text(encoding="utf-8").replace("0.075", "0.475")
    config.write_text(edited, encoding="utf-8")
    os.utime(config, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = config.stat()
    assert (after.st_size, after.st_ino, after.st_mtime_ns) == (
        before.st_size, before.st_ino, before.st_mtime_ns,
    )
    assert after.st_ctime_ns != before.st_ctime_ns

    payload, failed = _call_tool(gateway, "recall", {"query": "calibration"}, capsys=capsys)
    assert not failed
    assert any(row["source"] == "notes" for row in payload["results"]), payload

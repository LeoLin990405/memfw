"""O_NOFOLLOW walks for caller-supplied Fleet-compat paths. Synthetic trees only."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


def _open():
    from memfw.runtime.fleet_compat import (
        _open_regular_under_root,
        set_fleet_path_open_hook,
    )

    return _open_regular_under_root, set_fleet_path_open_hook


def test_symlink_parent_is_the_same_not_found_as_a_missing_file(tmp_path: Path) -> None:
    open_under, _set_hook = _open()
    root = tmp_path / "vault"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "b.md").write_bytes(b"OUTSIDE")
    (root / "a").symlink_to(outside, target_is_directory=True)
    def _missing() -> BaseException:
        try:
            open_under(root / "no-such" / "b.md", root, max_bytes=100)
        except FileNotFoundError as exc:
            return exc
        raise AssertionError("missing file was not rejected")

    def _linked() -> BaseException:
        try:
            open_under(root / "a" / "b.md", root, max_bytes=100)
        except FileNotFoundError as exc:
            return exc
        raise AssertionError("symlink parent was not rejected")

    missing = _missing()
    linked = _linked()
    assert type(missing) is type(linked)
    assert missing.args == linked.args
    assert "OUTSIDE" not in str(linked)


def test_hook_keeps_the_directory_descriptor_from_before_the_swap(tmp_path: Path) -> None:
    """Requirement: Path reads never follow symlinks at any component
    Scenario: parent swapped after a component check
    """

    open_under, set_hook = _open()
    root = tmp_path / "vault"
    inside = root / "a"
    inside.mkdir(parents=True)
    (inside / "b.md").write_bytes(b"inside")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "b.md").write_bytes(b"OUTSIDE")

    def swap(opened: str) -> None:
        assert opened == "a"
        inside.rename(tmp_path / "a-real")
        (root / "a").symlink_to(outside, target_is_directory=True)

    set_hook(swap)
    try:
        data = open_under(root / "a" / "b.md", root, max_bytes=100)
    finally:
        set_hook(None)
    assert data == b"inside"


def test_failed_open_does_not_leak_descriptors(tmp_path: Path) -> None:
    open_under, _set_hook = _open()
    root = tmp_path / "vault"
    root.mkdir()
    before = set(os.listdir("/dev/fd"))
    with pytest.raises(FileNotFoundError):
        open_under(root / "missing.md", root, max_bytes=100)
    after = set(os.listdir("/dev/fd"))
    assert after == before

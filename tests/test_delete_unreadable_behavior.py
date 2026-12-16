"""Tests for unreadable vault handling during ``memfw delete --apply``.

Covers ``VaultUnreadableError``, ``TransactionMixin._tree_fingerprint``,
fail-closed single-line CLI reporting when content outside ``concepts/`` cannot
be read, cross-version consistency when entry metadata cannot be read, and
unchanged clean/MemfwError paths. Synthetic data only; isolated HOME/cache.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from memfw.core.errors import MemfwError
from memfw.core.repository import Repository
from memfw.index import MemoryIndex

BIN = Path(sys.executable).parent


def _require_non_root() -> None:
    if os.geteuid() == 0:
        pytest.skip("permission tests require a non-root user")


def _isolated_env(area: Path) -> dict[str, str]:
    home = area / "home"
    env = {
        key: value
        for key, value in os.environ.items()
        if "proxy" not in key.lower() and not key.startswith("MEMFW_")
    }
    env.update(
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / "config"),
            "XDG_DATA_HOME": str(home / "data"),
            "XDG_CACHE_HOME": str(home / "cache"),
            "XDG_STATE_HOME": str(home / "state"),
            "MEMFW_CACHE_DIR": str(home / "memfw-cache"),
            "TMPDIR": str(area / "tmp"),
            "NO_PROXY": "*",
            "NO_COLOR": "1",
            "TERM": "dumb",
            "COLUMNS": "200",
            "PYTHONWARNINGS": "ignore::SyntaxWarning",
            "_TYPER_FORCE_DISABLE_TERMINAL": "1",
        }
    )
    env.pop("FORCE_COLOR", None)
    for key in (
        "HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "XDG_STATE_HOME",
        "MEMFW_CACHE_DIR",
        "TMPDIR",
    ):
        Path(env[key]).mkdir(parents=True, exist_ok=True)
    return env


def _run_cli(args: list[str], area: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [str(BIN / "memfw"), *args],
        env=_isolated_env(area),
        cwd=str(area),
        capture_output=True,
        check=False,
    )


def _setup_vault(area: Path, *, with_derived: bool = False) -> Path:
    vault = area / "vault"
    repo = Repository(vault)
    repo.init()
    repo.add("Keep Note", "keepbody", memory_id="m-keep")
    repo.add("Delete Note", "delbody1", memory_id="m-del")
    if with_derived:
        MemoryIndex(repo.index_path).rebuild(repo)
    return vault


def _snapshot(vault: Path, area: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    home = area / "home"
    roots = [
        ("vault", vault),
        ("xdg_data", home / "data"),
        ("memfw_cache", home / "memfw-cache"),
    ]
    for label, base in roots:
        if not base.exists():
            continue
        for entry in sorted(base.rglob("*")):
            rel = f"{label}:{entry.relative_to(base).as_posix()}"
            if entry.is_symlink():
                snap[rel] = f"symlink:{os.readlink(entry)}"
            elif entry.is_dir():
                snap[rel] = "dir"
            elif entry.is_file():
                snap[rel] = hashlib.sha256(entry.read_bytes()).hexdigest()
    return snap


@contextmanager
def _chmod_guard(targets: list[tuple[Path, int]]) -> Iterator[None]:
    originals: list[tuple[Path, int]] = []
    try:
        for path, mode in targets:
            originals.append((path, path.stat(follow_symlinks=False).st_mode & 0o777))
            path.chmod(mode)
        yield
    finally:
        for path, mode in reversed(originals):
            try:
                path.chmod(mode)
            except OSError:
                pass


def test_vault_unreadable_error_properties(tmp_path: Path) -> None:
    from memfw.storage.transactions import VaultUnreadableError

    _require_non_root()
    vault = _setup_vault(tmp_path)
    repo = Repository(vault)
    keep = vault / "memories" / "m-keep.md"
    with _chmod_guard([(keep, 0o000)]):
        with pytest.raises(VaultUnreadableError) as exc_info:
            repo._tree_fingerprint()
    exc = exc_info.value
    assert isinstance(exc, OSError)
    assert not isinstance(exc, MemfwError)
    assert str(exc) == "vault_unreadable"
    assert exc.filename is None
    assert exc.__cause__ is None
    assert exc.__context__ is None


def test_tree_fingerprint_skips_metadata_unreadable_and_keeps_concepts(tmp_path: Path) -> None:
    _require_non_root()
    vault = _setup_vault(tmp_path)
    repo = Repository(vault)

    # Control fingerprint without unreadable metadata entries.
    baseline_fp = repo._tree_fingerprint()

    # Add dangling symlink + symlink into 0000 dir + r-- without x dir entry.
    attach = vault / "attachments"
    attach.mkdir()
    (attach / "dangling.bin").symlink_to(tmp_path / "missing" / "target.bin")

    locked_ext = tmp_path / "locked_ext"
    locked_ext.mkdir()
    (locked_ext / "secret.bin").write_bytes(b"secret")
    (attach / "ext_link.bin").symlink_to(locked_ext / "secret.bin")

    r_only = vault / "r_only"
    r_only.mkdir()
    (r_only / "item.bin").write_bytes(b"hidden")

    with _chmod_guard([(locked_ext, 0o000), (r_only, 0o444)]):
        fp = repo._tree_fingerprint()
    assert fp == baseline_fp

    # concepts/ unreadable entry is still recorded as "unreadable" rather than raising.
    concepts = vault / "concepts"
    concepts.mkdir()
    concept_file = concepts / "c-alpha.md"
    concept_file.write_text("# Alpha\n", encoding="utf-8")
    with _chmod_guard([(concept_file, 0o000)]):
        fp_concept = repo._tree_fingerprint()
    assert fp_concept != baseline_fp


@pytest.mark.parametrize("case", ["memory_0000", "attachment_0000", "symlink_to_ext_0000"])
def test_delete_apply_content_unreadable_fails_closed_one_line(tmp_path: Path, case: str) -> None:
    _require_non_root()
    vault = _setup_vault(tmp_path, with_derived=True)
    mods: list[tuple[Path, int]] = []
    forbidden_name = ""

    if case == "memory_0000":
        target = vault / "memories" / "m-keep.md"
        mods.append((target, 0o000))
        forbidden_name = "m-keep"
    elif case == "attachment_0000":
        attach = vault / "attachments"
        attach.mkdir()
        target = attach / "data.bin"
        target.write_bytes(b"payload")
        mods.append((target, 0o000))
        forbidden_name = "data.bin"
    else:
        ext = tmp_path / "ext"
        ext.mkdir()
        ext_file = ext / "secret.bin"
        ext_file.write_bytes(b"payload")
        attach = vault / "attachments"
        attach.mkdir()
        link = attach / "link.bin"
        link.symlink_to(ext_file)
        mods.append((ext_file, 0o000))
        forbidden_name = "link.bin"

    before = _snapshot(vault, tmp_path)
    with _chmod_guard(mods):
        proc = _run_cli(["delete", "m-del", "--apply", "-r", str(vault)], tmp_path)
    after = _snapshot(vault, tmp_path)

    assert proc.returncode == 2
    assert proc.stdout == b""
    assert proc.stderr == b"error: vault_unreadable\n"
    stderr_text = proc.stderr.decode("utf-8")
    assert "Traceback" not in stderr_text
    assert "/" not in stderr_text
    assert forbidden_name not in stderr_text
    assert before == after
    assert not (vault / ".pending.json").exists()

    # Restoring permissions lets the delete succeed.
    recovery = _run_cli(["delete", "m-del", "--apply", "-r", str(vault)], tmp_path)
    assert recovery.returncode == 0
    assert recovery.stdout == b"Deleted m-del; rollback is unavailable\n"
    assert recovery.stderr == b""


@pytest.mark.parametrize(
    "case",
    [
        "symlink_in_0000_dir",
        "r_no_x_dir",
        "dir_0000",
        "dangling_symlink",
        "concepts_0000",
    ],
)
def test_delete_apply_metadata_unreadable_and_guards_succeed(tmp_path: Path, case: str) -> None:
    _require_non_root()
    vault = _setup_vault(tmp_path)
    mods: list[tuple[Path, int]] = []

    if case == "symlink_in_0000_dir":
        ext = tmp_path / "locked"
        ext.mkdir()
        ext_file = ext / "target.bin"
        ext_file.write_bytes(b"secret")
        attach = vault / "attachments"
        attach.mkdir()
        (attach / "link.bin").symlink_to(ext_file)
        mods.append((ext, 0o000))
    elif case == "r_no_x_dir":
        attach = vault / "attachments"
        attach.mkdir()
        (attach / "data.bin").write_bytes(b"secret")
        mods.append((attach, 0o444))
    elif case == "dir_0000":
        attach = vault / "attachments"
        attach.mkdir()
        (attach / "data.bin").write_bytes(b"secret")
        mods.append((attach, 0o000))
    elif case == "dangling_symlink":
        attach = vault / "attachments"
        attach.mkdir()
        (attach / "dangling.bin").symlink_to(tmp_path / "missing" / "target.bin")
    elif case == "concepts_0000":
        concepts = vault / "concepts"
        concepts.mkdir()
        cf = concepts / "c-alpha.md"
        cf.write_text("# Alpha\n", encoding="utf-8")
        mods.append((cf, 0o000))

    with _chmod_guard(mods):
        proc = _run_cli(["delete", "m-del", "--apply", "-r", str(vault)], tmp_path)

    assert proc.returncode == 0
    assert proc.stdout == b"Deleted m-del; rollback is unavailable\n"
    assert proc.stderr == b""


def test_delete_apply_unreadable_file_with_nonexistent_id(tmp_path: Path) -> None:
    _require_non_root()
    vault = _setup_vault(tmp_path, with_derived=True)
    keep = vault / "memories" / "m-keep.md"
    before = _snapshot(vault, tmp_path)
    with _chmod_guard([(keep, 0o000)]):
        proc = _run_cli(["delete", "m-nonexist", "--apply", "-r", str(vault)], tmp_path)
    after = _snapshot(vault, tmp_path)

    assert proc.returncode == 2
    assert proc.stdout == b""
    assert proc.stderr == b"error: vault_unreadable\n"
    assert before == after
    assert not (vault / ".pending.json").exists()


def test_delete_clean_and_memfw_error_paths(tmp_path: Path) -> None:
    vault = _setup_vault(tmp_path)

    dry = _run_cli(["delete", "m-del", "--dry-run", "-r", str(vault)], tmp_path)
    assert dry.returncode == 0
    assert dry.stderr == b""
    assert json.loads(dry.stdout.decode("utf-8")) == {
        "memory_id": "m-del",
        "action": "hard_delete",
        "body_bytes": 8,
    }

    missing = _run_cli(["delete", "m-nonexist", "--apply", "-r", str(vault)], tmp_path)
    assert missing.returncode == 2
    assert missing.stdout == b""
    missing_err = missing.stderr.decode("utf-8")
    assert "Invalid value: Memory not found: m-nonexist" in missing_err
    assert "Traceback" not in missing_err

    apply_ok = _run_cli(["delete", "m-del", "--apply", "-r", str(vault)], tmp_path)
    assert apply_ok.returncode == 0
    assert apply_ok.stdout == b"Deleted m-del; rollback is unavailable\n"
    assert apply_ok.stderr == b""


def test_tree_fingerprint_tmp_file_not_found_skipped_but_unreadable_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memfw.storage.transactions import VaultUnreadableError

    _require_non_root()
    vault = _setup_vault(tmp_path)
    repo = Repository(vault)
    baseline = repo._tree_fingerprint()

    tmp_file = vault / "memories" / "transient.tmp"
    tmp_file.write_bytes(b"transient")
    orig_read_bytes = Path.read_bytes

    def _vanishing_read_bytes(self: Path) -> bytes:
        if self == tmp_file:
            raise FileNotFoundError(self)
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _vanishing_read_bytes)
    assert repo._tree_fingerprint() == baseline
    monkeypatch.undo()

    # An unreadable *.tmp (PermissionError) is NOT FileNotFoundError and fails closed.
    with _chmod_guard([(tmp_file, 0o000)]):
        with pytest.raises(VaultUnreadableError):
            repo._tree_fingerprint()


def test_delete_vault_yaml_0000_still_reports_config_error(tmp_path: Path) -> None:
    _require_non_root()
    vault = _setup_vault(tmp_path)
    with _chmod_guard([(vault / "vault.yaml", 0o000)]):
        proc = _run_cli(["delete", "m-del", "--apply", "-r", str(vault)], tmp_path)
    assert proc.returncode == 2
    assert proc.stdout == b""
    err = proc.stderr.decode("utf-8")
    assert "Invalid value: config_error" in err
    assert "Traceback" not in err


def test_delete_dry_run_with_other_memory_0000_succeeds(tmp_path: Path) -> None:
    _require_non_root()
    vault = _setup_vault(tmp_path)
    keep = vault / "memories" / "m-keep.md"
    with _chmod_guard([(keep, 0o000)]):
        proc = _run_cli(["delete", "m-del", "--dry-run", "-r", str(vault)], tmp_path)
    assert proc.returncode == 0
    assert proc.stderr == b""
    assert json.loads(proc.stdout.decode("utf-8"))["memory_id"] == "m-del"


def test_vault_unreadable_error_hierarchy_flags() -> None:
    from memfw.storage.transactions import VaultUnreadableError

    err = VaultUnreadableError()
    assert isinstance(err, OSError)
    assert not isinstance(err, PermissionError)
    assert not isinstance(err, MemfwError)
    assert str(err) == "vault_unreadable"
    assert err.filename is None

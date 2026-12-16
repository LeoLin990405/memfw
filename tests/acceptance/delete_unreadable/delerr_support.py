"""Shared helpers for the delete_unreadable acceptance suite.

Change: fix-delete-apply-unreadable-traceback (memfw 0.8.3-a, card agy-delerr).

The suite is black box.  It never imports memfw: every observation comes from
a real ``memfw`` (or ``memfw-adapter-bm25s``) process started as a subprocess,
plus the bytes those processes print and the files they leave on disk.

Isolation rules every helper obeys:

* each test owns a sandbox under pytest's ``tmp_path``: a HOME (with the XDG
  directories inside it), a TMPDIR, the vault and an ``outside`` directory for
  the targets of symlinks that point out of the vault;
* every ``MEMFW_*`` variable and every proxy variable is dropped from the child
  environment, ``NO_PROXY='*'``;
* the terminal shape is pinned (``COLUMNS=80``, every variable that makes
  typer/rich render for a terminal dropped -- ``GITHUB_ACTIONS`` included --
  UTF-8 stdio), so a golden recorded on one machine compares byte for byte on
  another (a CI runner included);
* all data is synthetic: the memories ``m-del`` and ``m-keep`` with invented
  titles and bodies, nothing read from a real vault.

Permission scenarios change modes with ``World.chmod``; ``World.restore``
puts every changed mode back, and the fixture teardown makes the whole sandbox
removable again even when a test failed half way.

Module name is suite-specific so that several acceptance suites collected in
one pytest process cannot collide on a shared helper name.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# binaries
# ---------------------------------------------------------------------------


def _bin_dir() -> Path:
    """Directory holding the console scripts under test.

    ``tests/acceptance/run_at_ref.sh`` exports MEMFW_BIN; a direct pytest run
    uses the interpreter's own virtualenv.  Not resolved on purpose: in a venv
    ``bin/python`` is a symlink to the base interpreter.
    """

    env_bin = os.environ.get("MEMFW_BIN")
    if env_bin:
        return Path(env_bin).parent
    return Path(sys.executable).parent


BIN_DIR = _bin_dir()
MEMFW = BIN_DIR / "memfw"
MEMFW_BM25S = BIN_DIR / "memfw-adapter-bm25s"

#: tests/acceptance/delete_unreadable/.. -> repository (or at-ref worktree) root.
REPO_ROOT = Path(__file__).resolve().parents[3]

#: bm25s console script fallback: package directory and the module whose
#: main() the console script calls.
_BM25S_SOURCE = REPO_ROOT / "packages" / "adapters" / "memfw-adapter-bm25s" / "src"
_BM25S_MODULE = "memfw_adapter_bm25s.cli"


def _interpreter() -> str:
    candidate = BIN_DIR / "python"
    return str(candidate) if candidate.is_file() else sys.executable


def command_for(binary: Path) -> tuple[list[str], dict[str, str]]:
    """argv prefix and extra environment that run one CLI under test.

    The installed console script wins.  The bm25s adapter may run from its
    source tree instead (same main(), separate process).  A missing binary is
    a hard failure, never a skip.
    """

    if binary.is_file():
        return [str(binary)], {}
    if binary.name == MEMFW_BM25S.name and _BM25S_SOURCE.is_dir():
        launcher = f"import sys; from {_BM25S_MODULE} import main; sys.exit(main())"
        inherited = os.environ.get("PYTHONPATH")
        pythonpath = str(_BM25S_SOURCE) + (os.pathsep + inherited if inherited else "")
        return [_interpreter(), "-c", launcher], {"PYTHONPATH": pythonpath}
    raise AssertionError(
        f"找不到被测可执行文件 {binary.name}（查找目录 {BIN_DIR}）。"
        "设置 MEMFW_BIN 指向被测提交的 memfw，或在装有 memfw 的 venv 里运行。"
    )


# ---------------------------------------------------------------------------
# named data
# ---------------------------------------------------------------------------

TARGET_ID = "m-del"
KEEP_ID = "m-keep"
ABSENT_ID = "m-nonexist"

TARGET_TITLE = "Synthetic delete target"
TARGET_BODY = "Alpha synthetic body about widgets."
KEEP_TITLE = "Synthetic keep control"
KEEP_BODY = "Beta synthetic body about gadgets."

#: The one stderr line the change prescribes for an unreadable vault entry.
UNREADABLE_LINE = "error: vault_unreadable"
UNREADABLE_RC = 2

#: The success line the spec quotes for ``delete m-del --apply``.
DELETED_LINE = "Deleted m-del; rollback is unavailable"

#: A synthetic concept anchor for the concepts/ scenario (spec path verbatim).
CONCEPT_REL = "concepts/c-alpha.md"
CONCEPT_TEXT = (
    "---\n"
    "oid: concept:alpha\n"
    "class: Concept\n"
    "pref_label: alpha\n"
    "alt_labels: []\n"
    "same_as: []\n"
    "status: active\n"
    "merged_into: null\n"
    "---\n"
    "Synthetic concept used only by an acceptance test.\n"
)

TIMEOUT = 300

#: Variables that would change how the CLI renders errors, dropped from every
#: child environment so it renders as when the goldens were recorded (stderr a
#: pipe, no terminal).  The list is what the installed renderers read: typer
#: 0.27.3 and 0.29.3 (``rich_utils.py``: ``GITHUB_ACTIONS`` / ``FORCE_COLOR`` /
#: ``PY_COLORS`` force terminal output, i.e. ANSI styles, and
#: ``_TYPER_FORCE_DISABLE_TERMINAL`` turns that off; ``TERMINAL_WIDTH`` is an
#: explicit width that beats ``COLUMNS``; ``core.py``: ``TYPER_USE_RICH``;
#: ``main.py``: ``TYPER_STANDARD_TRACEBACK`` / ``_TYPER_STANDARD_TRACEBACK``) and
#: rich 15.0.0 (``console.py``: ``FORCE_COLOR``, ``NO_COLOR``,
#: ``TTY_COMPATIBLE``, ``TTY_INTERACTIVE``, ``TERM``, ``COLORTERM``,
#: ``COLUMNS``, ``LINES``, ``JUPYTER_COLUMNS``, ``JUPYTER_LINES``).
#: ``CLICOLOR`` / ``CLICOLOR_FORCE`` are read by neither and dropped anyway.
#: GitHub Actions exports ``GITHUB_ACTIONS=true``: before it was listed here,
#: S11's error panel came out in colour on CI and missed its golden.
_TERMINAL_VARS = (
    "COLUMNS",
    "LINES",
    "FORCE_COLOR",
    "NO_COLOR",
    "CLICOLOR",
    "CLICOLOR_FORCE",
    "PY_COLORS",
    "TTY_COMPATIBLE",
    "TTY_INTERACTIVE",
    "TERM",
    "COLORTERM",
    "GITHUB_ACTIONS",
    "TERMINAL_WIDTH",
    "_TYPER_FORCE_DISABLE_TERMINAL",
    "TYPER_USE_RICH",
    "TYPER_STANDARD_TRACEBACK",
    "_TYPER_STANDARD_TRACEBACK",
    "JUPYTER_COLUMNS",
    "JUPYTER_LINES",
)

#: ANSI escape sequences (CSI such as colours, and OSC such as hyperlinks).
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")


def strip_ansi(text: str) -> str:
    """``text`` without ANSI escape sequences, for substring checks only.

    Byte comparisons with a golden use the raw bytes: a styled output there is
    a difference.  A substring check (``"Traceback" not in ...``, a path that
    must not leak) runs on the stripped text, because a style code inside a
    word would otherwise hide the word from the check.
    """

    return _ANSI.sub("", text)


# ---------------------------------------------------------------------------
# process plumbing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Run:
    """One finished subprocess, with its raw bytes."""

    argv: tuple[str, ...]
    rc: int
    out_bytes: bytes
    err_bytes: bytes
    timed_out: bool = False

    @property
    def out(self) -> str:
        return self.out_bytes.decode("utf-8", "replace")

    @property
    def err(self) -> str:
        return self.err_bytes.decode("utf-8", "replace")

    def describe(self) -> str:
        return (
            f"退出码 {self.rc}（超时={self.timed_out}）\n"
            f"--- stdout ---\n{self.out}\n--- stderr ---\n{self.err}"
        )


def require_non_root() -> None:
    """Permission scenarios cannot be built for root: skip them, as the spec says."""

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("以 root 运行：权限位对 root 不生效，无法构造读不到的条目（规格：root 下跳过）")


# ---------------------------------------------------------------------------
# snapshots
# ---------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def tree_snapshot(root: Path) -> dict[str, tuple[object, ...]]:
    """Every entry under ``root`` (hidden ones included): kind, mode, content.

    Regular files carry their sha256, symlinks their link text (never
    followed), directories their mode.  Raises when any directory cannot be
    listed, so a snapshot is never silently partial; call it only after the
    scenario's permissions were restored.
    """

    entries: dict[str, tuple[object, ...]] = {}
    if not root.exists():
        return entries

    def _raise(exc: OSError) -> None:
        raise exc

    for dirpath, dirnames, filenames in os.walk(root, onerror=_raise, followlinks=False):
        for name in sorted(dirnames + filenames):
            path = Path(dirpath) / name
            rel = path.relative_to(root).as_posix()
            info = path.lstat()
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISLNK(info.st_mode):
                entries[rel] = ("symlink", os.readlink(path))
            elif stat.S_ISDIR(info.st_mode):
                entries[rel] = ("dir", oct(mode))
            elif stat.S_ISREG(info.st_mode):
                entries[rel] = ("file", oct(mode), _sha256(path))
            else:
                entries[rel] = ("other", oct(mode))
    return entries


def snapshot_diff(
    before: dict[str, tuple[object, ...]], after: dict[str, tuple[object, ...]]
) -> list[str]:
    lines: list[str] = []
    for key in sorted(set(before) | set(after)):
        if before.get(key) != after.get(key):
            lines.append(f"{key}: {before.get(key)!r} -> {after.get(key)!r}")
    return lines


def make_removable(root: Path) -> None:
    """Give the owner rwx on every directory and rw on every file under root.

    Top-down, so a directory that was 0000 is opened before it is listed.
    Symlinks are never followed.  Errors are ignored: this is teardown.
    """

    stack = [root]
    while stack:
        current = stack.pop()
        try:
            info = os.lstat(current)
            os.chmod(current, stat.S_IMODE(info.st_mode) | 0o700)
        except OSError:
            continue
        try:
            children = list(os.scandir(current))
        except OSError:
            continue
        for child in children:
            try:
                if child.is_symlink():
                    continue
                if child.is_dir(follow_symlinks=False):
                    stack.append(Path(child.path))
                else:
                    mode = stat.S_IMODE(child.stat(follow_symlinks=False).st_mode)
                    os.chmod(child.path, mode | 0o600)
            except OSError:
                continue


# ---------------------------------------------------------------------------
# the world a test acts on
# ---------------------------------------------------------------------------


@dataclass
class World:
    """A sandbox HOME + vault holding m-del and m-keep and their derived stores."""

    root: Path
    _restores: list[Callable[[], None]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        self.home = self.root / "home"
        self.tmp = self.root / "tmp"
        self.vault = self.root / "vault"
        self.outside = self.root / "outside"
        for directory in (self.home, self.tmp, self.outside):
            directory.mkdir(parents=True, exist_ok=True)

    # -- environment ------------------------------------------------------

    def env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        for key, value in os.environ.items():
            if key.startswith("MEMFW_"):
                continue
            if key.upper().endswith("_PROXY"):
                continue
            if key in _TERMINAL_VARS:
                continue
            env[key] = value
        env["HOME"] = str(self.home)
        env["XDG_CONFIG_HOME"] = str(self.home / ".config")
        env["XDG_DATA_HOME"] = str(self.home / ".local" / "share")
        env["XDG_CACHE_HOME"] = str(self.home / ".cache")
        env["XDG_STATE_HOME"] = str(self.home / ".local" / "state")
        env["TMPDIR"] = str(self.tmp)
        env["NO_PROXY"] = "*"
        env["COLUMNS"] = "80"
        env["PYTHONIOENCODING"] = "utf-8"
        return env

    def _run(self, binary: Path, args: list[str]) -> Run:
        prefix, launch_env = command_for(binary)
        argv = prefix + args
        env = self.env()
        env.update(launch_env)
        try:
            done = subprocess.run(
                argv,
                env=env,
                capture_output=True,
                timeout=TIMEOUT,
                cwd=str(self.root),
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout if isinstance(exc.stdout, bytes) else b""
            err = exc.stderr if isinstance(exc.stderr, bytes) else b""
            return Run(tuple(argv), -1, out, err, timed_out=True)
        return Run(tuple(argv), done.returncode, done.stdout, done.stderr)

    def memfw(self, *args: str) -> Run:
        return self._run(MEMFW, list(args))

    def bm25s(self, *args: str) -> Run:
        return self._run(MEMFW_BM25S, list(args))

    def _ok(self, run: Run, what: str) -> Run:
        assert run.rc == 0 and not run.timed_out, f"夹具步骤失败：{what}\n{run.describe()}"
        return run

    # -- construction -----------------------------------------------------

    def build(self) -> World:
        """init + the two memories + every derived store a public command builds."""

        vault = str(self.vault)
        self._ok(self.memfw("init", vault), "init")
        for memory_id, title, body in (
            (TARGET_ID, TARGET_TITLE, TARGET_BODY),
            (KEEP_ID, KEEP_TITLE, KEEP_BODY),
        ):
            self._ok(
                self.memfw(
                    "add",
                    "-r",
                    vault,
                    "--id",
                    memory_id,
                    "--title",
                    title,
                    "--body",
                    body,
                    "--privacy",
                    "public",
                ),
                f"add {memory_id}",
            )
        related = str(self.vault / ".memfw-related.sqlite")
        self._ok(
            self.memfw("memory-related-build", "-r", vault, "--related-db", related),
            "memory-related-build",
        )
        self._ok(self.memfw("catalog", "build", "--root", vault), "catalog build")
        self._ok(self.memfw("index", "rebuild", "-r", vault), "index rebuild")
        self._ok(self.memfw("corroboration", "rebuild", "-r", vault), "corroboration rebuild")
        self._ok(self.bm25s("build", "--vault", vault), "bm25s build")
        for memory_id in (TARGET_ID, KEEP_ID):
            assert self.memory_file(memory_id).is_file(), f"夹具：{memory_id} 的文件不在预期位置"
        return self

    def memory_file(self, memory_id: str) -> Path:
        return self.vault / "memories" / f"{memory_id}.md"

    def pending_file(self) -> Path:
        return self.vault / ".pending.json"

    # -- permissions ------------------------------------------------------

    def chmod(self, path: Path, mode: int) -> None:
        """Change a mode and remember how to put it back (lstat, no follow)."""

        original = stat.S_IMODE(os.lstat(path).st_mode)
        os.chmod(path, mode)
        self._restores.append(lambda: os.chmod(path, original))

    def restore(self) -> None:
        """Undo every chmod of this world, newest first."""

        while self._restores:
            self._restores.pop()()

    # -- constructions named by the spec ----------------------------------

    def attachments(self) -> Path:
        directory = self.vault / "attachments"
        directory.mkdir(exist_ok=True)
        return directory

    def add_concept(self) -> Path:
        concept = self.vault / CONCEPT_REL
        concept.parent.mkdir(parents=True, exist_ok=True)
        concept.write_text(CONCEPT_TEXT, encoding="utf-8")
        return concept

    def link_to_outside_file(self) -> tuple[Path, Path]:
        """attachments/link.bin -> outside/target.bin (a readable file for now)."""

        target = self.outside / "target.bin"
        target.write_bytes(b"synthetic outside bytes\n")
        link = self.attachments() / "link.bin"
        link.symlink_to(target)
        return link, target

    def link_into_locked_dir(self) -> tuple[Path, Path]:
        """attachments/link.bin -> outside/locked/inner.bin (locked/ still open)."""

        locked = self.outside / "locked"
        locked.mkdir()
        (locked / "inner.bin").write_bytes(b"synthetic locked bytes\n")
        link = self.attachments() / "link.bin"
        link.symlink_to(locked / "inner.bin")
        return link, locked

    def attachment_file(self, name: str) -> Path:
        path = self.attachments() / name
        path.write_bytes(b"synthetic attachment bytes\n")
        return path

    def dangling_link(self) -> Path:
        link = self.attachments() / "dangling.bin"
        link.symlink_to(self.outside / "missing" / "nothing.bin")
        return link

    # -- snapshots --------------------------------------------------------

    def snapshot(self) -> dict[str, dict[str, tuple[object, ...]]]:
        """Vault tree (hidden files, .pending.json) + HOME tree (derived stores)."""

        return {"vault": tree_snapshot(self.vault), "home": tree_snapshot(self.home)}


# ---------------------------------------------------------------------------
# assertions
# ---------------------------------------------------------------------------

#: A path that starts with "/": at line start, or after a space/quote/bracket.
_ABS_PATH = re.compile(r"(?:^|[\s'\"(\[=:,])/[^\s/]")


def _dewrap(text: str) -> str:
    """Drop whitespace and box-drawing characters so a wrapped path is whole again."""

    return re.sub(r"[\s─-╿]", "", text)


def leak_needles(world: World) -> list[str]:
    """Absolute paths the output must never contain (real ones, built by the test)."""

    candidates = {
        str(world.vault),
        os.path.realpath(world.vault),
        str(world.root),
        os.path.realpath(world.root),
        str(world.home),
        str(world.tmp),
        str(world.outside),
        os.path.realpath(world.outside),
        str(REPO_ROOT),
        os.path.realpath(REPO_ROOT),
        str(BIN_DIR.parent),
    }
    return sorted(candidates, key=len, reverse=True)


def assert_no_leak(run: Run, world: World, names: tuple[str, ...] = ()) -> None:
    """No traceback, no absolute path, none of the test's real paths, no entry name.

    Checked on the output with ANSI escape sequences removed (strip_ansi).
    """

    both = strip_ansi(run.out + "\n" + run.err)
    assert "Traceback" not in both, f"输出含 Traceback\n{run.describe()}"
    assert not _ABS_PATH.search(strip_ansi(run.err)), f"stderr 含 / 开头的路径\n{run.describe()}"
    flat = _dewrap(both)
    for needle in leak_needles(world):
        assert _dewrap(needle) not in flat, f"输出含本测试的真实路径 {needle}\n{run.describe()}"
    for name in names:
        assert name not in both, f"输出含读不到的条目名 {name!r}\n{run.describe()}"


def assert_vault_unreadable(
    run: Run,
    world: World,
    before: dict[str, dict[str, tuple[object, ...]]],
    names: tuple[str, ...] = (),
) -> None:
    """The fail-closed shape of requirement 1, checked after permissions are restored.

    stdout empty; stderr exactly one line ``error: vault_unreadable``; exit
    code 2; no traceback or path; the vault and the derived stores unchanged;
    no ``.pending.json``; m-del still there.
    """

    assert not run.timed_out, f"命令超时\n{run.describe()}"
    assert_no_leak(run, world, names)
    assert run.out_bytes == b"", f"stdout 应为空\n{run.describe()}"
    assert run.err_bytes == (UNREADABLE_LINE + "\n").encode(), (
        f"stderr 应恰为一行 {UNREADABLE_LINE!r}\n{run.describe()}"
    )
    assert run.rc == UNREADABLE_RC, f"退出码应为 {UNREADABLE_RC}\n{run.describe()}"
    assert not world.pending_file().exists(), "失败后留下了 .pending.json"
    assert world.memory_file(TARGET_ID).is_file(), "失败的删除却删掉了 m-del"
    after = world.snapshot()
    diff = snapshot_diff(before["vault"], after["vault"])
    diff += snapshot_diff(before["home"], after["home"])
    assert not diff, "vault / 派生库快照在失败的删除前后不同：\n" + "\n".join(diff)


def assert_matches_golden(run: Run, golden: dict[str, object], label: str) -> None:
    """stdout, stderr and exit code byte-identical to a golden recorded on v0.8.2."""

    assert not run.timed_out, f"{label}：命令超时\n{run.describe()}"
    expected_out = str(golden["stdout"]).encode("utf-8")
    expected_err = str(golden["stderr"]).encode("utf-8")
    problems = []
    if run.rc != golden["rc"]:
        problems.append(f"退出码 {run.rc} != 金样 {golden['rc']}")
    if run.out_bytes != expected_out:
        problems.append(f"stdout 与金样不同：金样 {golden['stdout']!r}")
    if run.err_bytes != expected_err:
        problems.append(f"stderr 与金样不同：金样 {golden['stderr']!r}")
    assert not problems, f"{label}：" + "；".join(problems) + "\n" + run.describe()


def assert_deleted(world: World) -> None:
    """After a successful delete: m-del gone, m-keep still there, no pending file."""

    assert not world.memory_file(TARGET_ID).exists(), "删除报告成功，m-del 的文件仍在"
    assert world.memory_file(KEEP_ID).is_file(), "删除 m-del 时 m-keep 的文件不见了"
    assert not world.pending_file().exists(), "成功删除后留下了 .pending.json"


# ---------------------------------------------------------------------------
# constructions shared by the tests and the golden capture
#
# Each prepare_* builds its entries with ordinary permissions and returns a
# ``lock`` callable that applies the scenario's mode change through
# World.chmod (so World.restore can undo it).  Tests snapshot between the two
# steps; the capture script simply calls both.
# ---------------------------------------------------------------------------

Lock = Callable[[], None]


def prepare_plain(world: World) -> Lock:
    return lambda: None


def prepare_keep_0000(world: World) -> Lock:
    keep = world.memory_file(KEEP_ID)
    return lambda: world.chmod(keep, 0o000)


def prepare_link_to_0000_file(world: World) -> Lock:
    _link, target = world.link_to_outside_file()
    return lambda: world.chmod(target, 0o000)


def prepare_concept_0000(world: World) -> Lock:
    concept = world.add_concept()
    return lambda: world.chmod(concept, 0o000)


def prepare_link_into_locked_dir(world: World) -> Lock:
    _link, locked = world.link_into_locked_dir()
    return lambda: world.chmod(locked, 0o000)


def prepare_read_only_dir(world: World) -> Lock:
    world.attachment_file("inner.bin")
    directory = world.attachments()
    return lambda: world.chmod(directory, 0o444)


def prepare_dir_0000(world: World) -> Lock:
    world.attachment_file("inner.bin")
    directory = world.attachments()
    return lambda: world.chmod(directory, 0o000)


def prepare_dangling(world: World) -> Lock:
    world.dangling_link()
    return lambda: None


def prepare_data_0000(world: World) -> Lock:
    data = world.attachment_file("data.bin")
    return lambda: world.chmod(data, 0o000)


# ---------------------------------------------------------------------------
# preconditions: prove the construction really is what the scenario names
# ---------------------------------------------------------------------------


def _fails_with(action: Callable[[], object], kind: type[OSError]) -> bool:
    try:
        action()
    except kind:
        return True
    return False


def precondition_content_unreadable(path: Path) -> None:
    """stat (following links) succeeds, reading the bytes fails."""

    os.stat(path)
    assert _fails_with(lambda: path.read_bytes(), PermissionError), (
        f"前置条件不成立：{path.name} 的内容仍可读（文件系统未执行权限位？）"
    )


def precondition_metadata_unreadable(path: Path) -> None:
    """lstat succeeds (the entry is listed), stat through it fails with EACCES."""

    os.lstat(path)
    assert _fails_with(lambda: os.stat(path), PermissionError), (
        f"前置条件不成立：{path.name} 的元数据仍可读"
    )


def precondition_listed_but_unstatable(directory: Path, name: str) -> None:
    """The directory lists ``name`` (r), but no stat reaches it (no x)."""

    assert os.listdir(directory) == [name], f"前置条件不成立：目录应可列出且只含 {name}"
    entry = directory / name
    assert _fails_with(lambda: os.lstat(entry), PermissionError), (
        f"前置条件不成立：{name} 的元数据仍可读"
    )


def precondition_dir_unlistable(path: Path) -> None:
    assert _fails_with(lambda: os.listdir(path), PermissionError), (
        f"前置条件不成立：目录 {path.name} 仍可列出"
    )


def precondition_dangling(path: Path) -> None:
    os.lstat(path)
    assert _fails_with(lambda: os.stat(path), FileNotFoundError), (
        f"前置条件不成立：{path.name} 不是悬空符号链接"
    )

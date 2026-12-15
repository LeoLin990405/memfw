"""Named data and helpers for the delete_cascade_followups acceptance suite.

The suite is black box.  It never imports memfw: every observation comes from
a real ``memfw`` process started as a subprocess, from what that process
prints, from the files it writes, and from a read-only look at the typed-edge
projection (a *copy* of the SQLite file is opened, never the file itself).

Isolation rules every helper obeys:

* every process gets its own ``HOME`` inside the test temporary directory and
  the four ``XDG_*`` directories under it, so the typed-edge projection
  (``~/.local/share/memfw/edges/<key>.sqlite3``, docs/ontology.md "K3") and
  every other per-user store live under that ``HOME``;
* ``MEMFW_CACHE_DIR`` and every other ``MEMFW_*`` variable except
  ``MEMFW_BIN`` are removed from the child environment, so the cache root is
  the default one under the isolated ``HOME`` and a developer shell cannot leak
  configuration into a measurement;
* the sandbox root is the *resolved* temporary path, so no path a command sees
  traverses a symlink (memfw refuses projection paths through a symlink);
* all data is synthetic: the ids ``m-del``, ``m-keep``, ``m-ev``, ``m-new``,
  ``m-other`` and the concept ``c-alpha`` from the spec, fictional bodies.

The helpers live here rather than in conftest so that several acceptance
suites collected in one pytest process cannot collide on a module name.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# binaries
# ---------------------------------------------------------------------------


def _bin_dir() -> Path:
    """Directory holding the memfw executable under test.

    The at-ref runner exports ``MEMFW_BIN``; a direct pytest run uses the
    interpreter's own virtualenv, so the console script sits next to it.
    """

    env_bin = os.environ.get("MEMFW_BIN")
    if env_bin:
        return Path(env_bin).parent
    # Not resolved on purpose: in a virtualenv bin/python is a symlink to the
    # base interpreter, and resolving it would leave the console scripts behind.
    return Path(sys.executable).parent


BIN_DIR = _bin_dir()
MEMFW = BIN_DIR / "memfw"


def interpreter() -> str:
    """The python of the environment under test (next to the console script)."""

    candidate = BIN_DIR / "python"
    return str(candidate) if candidate.is_file() else sys.executable


def require_memfw() -> None:
    """Fail loudly, never skip, when the CLI under test is absent."""

    if not MEMFW.is_file():
        raise AssertionError(
            f"找不到 memfw（查找目录 {BIN_DIR}）。设置 MEMFW_BIN 指向被测提交的 memfw，"
            "或在装有 memfw 的 venv 里运行 pytest。"
        )


# ---------------------------------------------------------------------------
# synthetic data (memory-delete spec, 通用约定)
# ---------------------------------------------------------------------------

TARGET = "m-del"
KEEP = "m-keep"
EVIDENCE = "m-ev"
NEWER = "m-new"
OTHER = "m-other"
CONCEPT = "c-alpha"

#: Creation order.  m-del and m-keep come after the memories they point at.
MEMORY_IDS = (EVIDENCE, NEWER, OTHER, TARGET, KEEP)

#: Fictional bodies.  None of them names an id, so "the report does not carry
#: a memory body" can be checked by looking for these strings.
BODIES = {
    EVIDENCE: "Amber gauge reading noted on a quiet bench.",
    NEWER: "Cobalt ledger revision that replaces an older note.",
    OTHER: "Driftwood shelf inventory with no links at all.",
    TARGET: "Quartz lantern calibration note that will be erased.",
    KEEP: "Willow kettle note that still points at the erased one.",
}

#: Frontmatter lines added to two memories after they were created.
#: m-del: about [c-alpha], evidence [m-ev], superseded_by m-new (the spec).
#: m-keep: about [m-del] and related [m-del] (question Q1 as ruled: related
#: gives a memory-kind incoming edge, about gives a concept node named "m-del"
#: that is not an endpoint of m-del and must survive).
RELATION_LINES = {
    TARGET: f"about:\n- {CONCEPT}\nevidence:\n- {EVIDENCE}\nsuperseded_by: {NEWER}\n",
    KEEP: f"about:\n- {TARGET}\nrelated:\n- {TARGET}\n",
}

#: Fixed clock and id seed for every command that writes the vault, so a
#: golden recorded on v0.8.2 can be compared byte for byte.
FIXED_NOW = "2026-03-04T05:06:07Z"
FIXED_SEED = "cascade-followups-acceptance"

#: Timeout for a single CLI call.
TIMEOUT = 300

#: The one-line warnings G3 fixed (memory-delete / forget-residue specs).
DELETE_WARNING_PREFIX = "warning: some derived stores may still carry the deleted memory ("
RESIDUE_WARNING_PREFIX = "warning: some derived stores could not be read ("

#: Remedy for a residual typed-edge projection (question Q6 as ruled).
EDGES_REMEDY = "memfw graph rebuild"

#: The OCR candidate root of the scenario "vault 内 OCR 候选根不被标记".
OCR_NOTE_DIR = "a1b2c3d4e5f60718"
OCR_TRASH_DIR = "0f0e0d0c0b0a0908-20261201T000000Z"


@dataclass(frozen=True)
class Run:
    """One finished subprocess (rc is negative when it died of a signal)."""

    rc: int
    out: str
    err: str
    timed_out: bool = False

    def json(self) -> Any:
        """stdout parsed as JSON, with a readable failure when it is not."""

        try:
            return json.loads(self.out)
        except json.JSONDecodeError as exc:
            raise AssertionError(
                f"stdout 不是 JSON（退出码 {self.rc}）：{exc}\n--- stdout ---\n{self.out}"
                f"\n--- stderr ---\n{self.err}"
            ) from exc

    def err_lines(self) -> list[str]:
        return [line for line in self.err.splitlines() if line.strip()]


def _finish(argv: list[str], env: dict[str, str], cwd: Path, timeout: float) -> Run:
    try:
        done = subprocess.run(
            argv,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(cwd),
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        err = exc.stderr or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", "replace")
        return Run(-1, out, err, timed_out=True)
    return Run(done.returncode, done.stdout, done.stderr)


# ---------------------------------------------------------------------------
# the kill injection (memory-delete「清边前被杀，recover 补做」)
# ---------------------------------------------------------------------------

#: Runs the memfw console script in-process after installing a PEP 578 audit
#: hook.  The hook watches the standard-library ``sqlite3.connect`` audit event
#: and SIGKILLs the process the first time it opens a database under the
#: typed-edge projection directory *after* the memory file is gone, i.e. after
#: the delete committed and before the cascade touched the projection.  It
#: writes the database name it saw to a marker file first, so the test can
#: tell "killed there" from "never got there".  Nothing of memfw is imported
#: or patched: the console script runs unchanged.
KILL_LAUNCHER = """\
import os, runpy, signal, sys
_EDGES_DIR = os.environ["CF_KILL_EDGES_DIR"]
_MEMORY_FILE = os.environ["CF_KILL_MEMORY_FILE"]
_MARKER = os.environ["CF_KILL_MARKER"]
def _hook(event, args):
    if event != "sqlite3.connect" or not args:
        return
    database = args[0]
    if isinstance(database, (bytes, os.PathLike)):
        database = os.fsdecode(database)
    if _EDGES_DIR not in str(database) or os.path.lexists(_MEMORY_FILE):
        return
    with open(_MARKER, "w", encoding="utf-8") as handle:
        handle.write(str(database) + "\\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.kill(os.getpid(), signal.SIGKILL)
sys.addaudithook(_hook)
_script = sys.argv[1]
sys.argv = sys.argv[1:]
runpy.run_path(_script, run_name="__main__")
"""


# ---------------------------------------------------------------------------
# the sandbox
# ---------------------------------------------------------------------------


class Sandbox:
    """A temporary HOME plus one vault, and the public commands that act on it."""

    def __init__(self, root: Path, home: Path | None = None) -> None:
        self.root = Path(os.path.realpath(root))
        self.root.mkdir(parents=True, exist_ok=True)
        self.home = Path(os.path.realpath(home)) if home is not None else self.root / "home"
        self.vault = self.root / "vault"
        self.outside = self.root / "outside"
        self.scratch = self.root / "scratch"
        for directory in (self.home, self.outside, self.scratch):
            directory.mkdir(parents=True, exist_ok=True)

    # -- environment ------------------------------------------------------

    def env(self) -> dict[str, str]:
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("MEMFW_") or key == "MEMFW_BIN"
        }
        env["HOME"] = str(self.home)
        env["XDG_DATA_HOME"] = str(self.home / ".local" / "share")
        env["XDG_CACHE_HOME"] = str(self.home / ".cache")
        env["XDG_CONFIG_HOME"] = str(self.home / ".config")
        env["XDG_STATE_HOME"] = str(self.home / ".local" / "state")
        return env

    def memfw(self, *args: str, fixed: bool = True, timeout: float | None = None) -> Run:
        argv = [str(MEMFW)]
        if fixed:
            argv += ["--now", FIXED_NOW, "--id-seed", FIXED_SEED]
        argv += list(args)
        return _finish(argv, self.env(), self.root, TIMEOUT if timeout is None else timeout)

    # -- vault construction -----------------------------------------------

    def memory_file(self, memory_id: str) -> Path:
        return self.vault / "memories" / f"{memory_id}.md"

    def build_world(self) -> None:
        """The vault of the 通用约定, without any projection."""

        run = self.memfw("init", str(self.vault))
        assert run.rc == 0, f"memfw init 失败：{run}"
        for memory_id in MEMORY_IDS:
            run = self.memfw(
                "add",
                "-r",
                str(self.vault),
                "--id",
                memory_id,
                "--title",
                f"Synthetic {memory_id}",
                "--body",
                BODIES[memory_id],
                "--privacy",
                "public",
            )
            assert run.rc == 0, f"memfw add {memory_id} 失败：{run}"
        for memory_id, lines in RELATION_LINES.items():
            _append_frontmatter(self.memory_file(memory_id), lines)
        run = self.memfw("fsck", "-r", str(self.vault))
        assert run.rc == 0, f"memfw fsck（登记外部编辑）失败：{run}"

    def set_switch(self, literal: str | None) -> None:
        """Write ``delete: {cascade_derived: <literal>}`` (None removes the block)."""

        path = self.vault / "vault.yaml"
        kept: list[str] = []
        skipping = False
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("delete:"):
                skipping = True
                continue
            if skipping:
                if not line.strip() or line[:1] in (" ", "\t"):
                    continue
                skipping = False
            kept.append(line)
        if literal is not None:
            kept.append("delete:")
            kept.append("  cascade_derived: " + literal)
        path.write_text("\n".join(kept) + "\n", encoding="utf-8")

    # -- typed-edge projection --------------------------------------------

    def edges_dir(self) -> Path:
        return self.home / ".local" / "share" / "memfw" / "edges"

    def vault_key(self) -> str:
        """docs/ontology.md K3: first 24 hex digits of sha256(resolved vault path)."""

        resolved = os.path.realpath(str(self.vault))
        return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:24]

    def edges_path(self) -> Path:
        return self.edges_dir() / f"{self.vault_key()}.sqlite3"

    def graph_rebuild(self) -> Path:
        run = self.memfw("graph", "rebuild", "-r", str(self.vault), fixed=False)
        assert run.rc == 0, f"memfw graph rebuild 失败：{run}"
        printed = Path(run.json()["path"])
        assert os.path.realpath(printed) == os.path.realpath(self.edges_path()), (
            f"前置条件：graph rebuild 写出的投影位置应为文档所说的 edges/<key>.sqlite3："
            f"{printed} != {self.edges_path()}"
        )
        return self.edges_path()

    def edge_rows(self, db: Path | None = None) -> list[dict[str, Any]]:
        """Every row of the edges table, read from a private copy of the file."""

        return read_edge_rows(db or self.edges_path(), self.scratch)

    # -- commands under test ----------------------------------------------

    def delete(self, memory_id: str = TARGET) -> Run:
        return self.memfw("delete", memory_id, "-r", str(self.vault), "--apply")

    def recover(self) -> Run:
        return self.memfw("recover", "-r", str(self.vault))

    def residue(self, memory_id: str = TARGET) -> Run:
        return self.memfw("forget", "residue", memory_id, "-r", str(self.vault), fixed=False)

    def build_related(self, db: Path | None = None) -> Run:
        args = ["memory-related-build", "-r", str(self.vault)]
        if db is not None:
            args += ["--related-db", str(db)]
        return self.memfw(*args)

    def delete_killed_before_edges(self) -> tuple[Run, Path]:
        """Delete the target and SIGKILL the process as described at KILL_LAUNCHER."""

        marker = self.scratch / "kill-marker.txt"
        env = self.env()
        env["CF_KILL_EDGES_DIR"] = str(self.edges_dir()) + os.sep
        env["CF_KILL_MEMORY_FILE"] = str(self.memory_file(TARGET))
        env["CF_KILL_MARKER"] = str(marker)
        argv = [
            interpreter(),
            "-c",
            KILL_LAUNCHER,
            str(MEMFW),
            "--now",
            FIXED_NOW,
            "--id-seed",
            FIXED_SEED,
            "delete",
            TARGET,
            "-r",
            str(self.vault),
            "--apply",
        ]
        return _finish(argv, env, self.root, TIMEOUT), marker

    # -- output hygiene ---------------------------------------------------

    def host_paths_in(self, text: str) -> list[str]:
        markers: list[str] = []
        for base in (self.root, self.home, self.vault, self.outside):
            for spelling in (str(base), os.path.realpath(str(base))):
                if spelling not in markers:
                    markers.append(spelling)
        return [marker for marker in markers if marker in text]

    def normalize(self, text: str) -> str:
        """Replace the sandbox root (both spellings) by a placeholder."""

        for spelling in sorted({str(self.root), os.path.realpath(str(self.root))}, key=len)[::-1]:
            text = text.replace(spelling, "<ROOT>")
        return text

    def step(self, run: Run) -> dict[str, Any]:
        return {"rc": run.rc, "out": self.normalize(run.out), "err": self.normalize(run.err)}


def _append_frontmatter(path: Path, lines: str) -> None:
    """Insert ``lines`` just before the closing ``---`` of the frontmatter."""

    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"前置条件：{path.name} 应以 frontmatter 开头"
    head, separator, body = text[4:].partition("\n---\n")
    assert separator, f"前置条件：{path.name} 的 frontmatter 没有结束行"
    path.write_text("---\n" + head + "\n" + lines + "---\n" + body, encoding="utf-8")


# ---------------------------------------------------------------------------
# reading the projection (read only, through a copy)
# ---------------------------------------------------------------------------


def read_edge_rows(db: Path, scratch: Path) -> list[dict[str, Any]]:
    """All rows of ``edges`` ordered by (relation, source, target).

    The file is copied first and only the copy is opened, so reading can never
    change the projection's bytes or leave a journal next to it.
    """

    scratch.mkdir(parents=True, exist_ok=True)
    copy = scratch / f"edges-copy-{time.monotonic_ns()}.sqlite3"
    shutil.copyfile(db, copy)
    connection = sqlite3.connect(f"file:{copy}?mode=ro", uri=True)
    try:
        cursor = connection.execute("SELECT * FROM edges ORDER BY relation, source, target")
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
    finally:
        connection.close()
        copy.unlink()


def is_endpoint(row: dict[str, Any], memory_id: str) -> bool:
    """The spec's 「以 X 为端点的行」."""

    return (row["source_kind"] == "memory" and row["source"] == memory_id) or (
        row["target_kind"] == "memory" and row["target"] == memory_id
    )


def endpoint_rows(rows: list[dict[str, Any]], memory_id: str = TARGET) -> list[dict[str, Any]]:
    return [row for row in rows if is_endpoint(row, memory_id)]


def other_rows(rows: list[dict[str, Any]], memory_id: str = TARGET) -> list[dict[str, Any]]:
    return [row for row in rows if not is_endpoint(row, memory_id)]


def outgoing_rows(rows: list[dict[str, Any]], memory_id: str = TARGET) -> list[dict[str, Any]]:
    return [row for row in rows if row["source_kind"] == "memory" and row["source"] == memory_id]


def incoming_rows(rows: list[dict[str, Any]], memory_id: str = TARGET) -> list[dict[str, Any]]:
    return [row for row in rows if row["target_kind"] == "memory" and row["target"] == memory_id]


def assert_world_edges(rows: list[dict[str, Any]]) -> None:
    """Precondition after ``graph rebuild`` on the 通用约定 vault.

    m-del is the source of its about/evidence/superseded_by edges and the
    memory-kind target of m-keep's related edge; m-keep's ``about: [m-del]``
    is a concept-kind row that is not an endpoint of m-del.
    """

    relations = sorted(row["relation"] for row in outgoing_rows(rows))
    assert relations == ["about", "evidence", "superseded_by"], (
        f"前置条件：投影里 m-del 应恰有 about/evidence/superseded_by 三条起点边：{rows}"
    )
    incoming = incoming_rows(rows)
    assert [(row["relation"], row["source"]) for row in incoming] == [("related", KEEP)], (
        f"前置条件：投影里应恰有 m-keep → m-del 的 related 终点边：{rows}"
    )
    concept = [
        row
        for row in rows
        if row["source"] == KEEP and row["target"] == TARGET and row["target_kind"] == "concept"
    ]
    assert len(concept) == 1, f"前置条件：m-keep 的 about: [m-del] 应是一条 concept 终点边：{rows}"


# ---------------------------------------------------------------------------
# candidates
# ---------------------------------------------------------------------------

PENDING_TEMPLATE = (
    "---\ntitle: {title}\nstatus: pending\nrelated:\n- m-del\n---\n\n{body} It names mem:m-del.\n"
)


def write_pending(path: Path, title: str, body: str) -> Path:
    """A plain Markdown memory candidate: status pending, references m-del."""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(PENDING_TEMPLATE.format(title=title, body=body), encoding="utf-8")
    return path


def write_ocr_root(root: Path) -> Path:
    """The OCR candidate root of the scenario, under ``root`` (``_candidates/ocr``)."""

    note_dir = root / OCR_NOTE_DIR
    trash_dir = root / "_trash" / OCR_TRASH_DIR
    note_dir.mkdir(parents=True, exist_ok=True)
    trash_dir.mkdir(parents=True, exist_ok=True)
    (root / "ledger.jsonl").write_text(
        '{"event": "staged", "id": "' + OCR_NOTE_DIR + '"}\n', encoding="utf-8"
    )
    (note_dir / "note.md").write_text(
        "---\ntitle: Scanned synthetic page\nsource: ocr\n---\n\n"
        "Transcribed page text that cites mem:m-del in passing.\n",
        encoding="utf-8",
    )
    (note_dir / "candidate.json").write_text(
        json.dumps(
            {"id": OCR_NOTE_DIR, "title": "Scanned synthetic page", "refs": ["mem:m-del"]},
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    (trash_dir / "note.md").write_text(
        "---\ntitle: Trashed synthetic page\n---\n\nAn older transcription naming mem:m-del.\n",
        encoding="utf-8",
    )
    return root


def frontmatter(path: Path) -> dict[str, Any]:
    """The YAML frontmatter of a Markdown file (PyYAML is a memfw dependency)."""

    import yaml

    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{path.name} 没有 frontmatter：{text[:200]!r}"
    head = text[4:].split("\n---\n", 1)[0]
    loaded = yaml.safe_load(head)
    assert isinstance(loaded, dict), f"{path.name} 的 frontmatter 不是映射：{head!r}"
    return loaded


# ---------------------------------------------------------------------------
# hashing and permissions
# ---------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def tree_digest(root: Path) -> dict[str, str]:
    """relative path -> sha256 for every regular file; symlinks by their text.

    Symlinks are never followed; directories are listed, not hashed.
    """

    found: dict[str, str] = {}
    if not root.exists():
        return found
    for current, dirs, files in os.walk(root, followlinks=False):
        base = Path(current)
        for name in sorted(dirs + files):
            path = base / name
            relative = str(path.relative_to(root))
            if path.is_symlink():
                found[relative] = "symlink:" + os.readlink(path)
            elif path.is_file():
                found[relative] = sha256_file(path)
    return dict(sorted(found.items()))


def mode_of(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


# ---------------------------------------------------------------------------
# reports and warnings
# ---------------------------------------------------------------------------


def checks_for(report: Any, store: str) -> list[dict[str, Any]]:
    return [check for check in report["checks"] if check["store"] == store]


def one_check(report: Any, store: str) -> dict[str, Any]:
    found = checks_for(report, store)
    assert len(found) == 1, f"{store} 应当恰好一项检查，实际 {len(found)} 项：{report['checks']}"
    return found[0]


def warning_names(line: str, prefix: str) -> list[str]:
    """The comma-separated names inside the parentheses of a G3 warning line."""

    assert line.startswith(prefix), f"警告行应以 {prefix!r} 开头：{line!r}"
    inside = line[len(prefix) :].split(")", 1)[0]
    return [name.strip() for name in inside.split(",") if name.strip()]


def assert_one_delete_warning(run: Run, sandbox: Sandbox) -> list[str]:
    """The delete committed and printed exactly the one G3 warning line.

    Returns the step names inside its parentheses.
    """

    assert not run.timed_out, f"delete 没有在限时内返回：{run}"
    lines = run.err_lines()
    assert len(lines) == 1, f"stderr 应恰为一行 G3 提示，实际 {len(lines)} 行：{run.err!r}"
    assert "Traceback" not in run.err, f"stderr 不得含 Traceback：{run.err!r}"
    assert sandbox.host_paths_in(run.err) == [], f"stderr 不得含临时目录路径：{run.err!r}"
    return warning_names(lines[0], DELETE_WARNING_PREFIX)


def assert_clean_stderr(run: Run, sandbox: Sandbox) -> None:
    assert "Traceback" not in run.err, f"stderr 不得含 Traceback：{run.err!r}"
    assert sandbox.host_paths_in(run.err) == [], f"stderr 不得含临时目录路径：{run.err!r}"


def strip_store(stdout: str, store: str) -> Any:
    """Parse a residue report keeping key order, minus every check of ``store``."""

    report = json.loads(stdout, object_pairs_hook=_ordered)
    report["checks"] = [check for check in report["checks"] if check["store"] != store]
    return report


def _ordered(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    return dict(pairs)


def key_orders(value: Any) -> Any:
    """The key order of every mapping in a parsed JSON value, recursively."""

    if isinstance(value, dict):
        return [[key, key_orders(item)] for key, item in value.items()]
    if isinstance(value, list):
        return [key_orders(item) for item in value]
    return None

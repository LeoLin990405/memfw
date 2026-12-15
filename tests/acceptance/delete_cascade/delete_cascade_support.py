"""Named data and helpers shared by the delete_cascade acceptance suite.

The suite is black box.  It never imports memfw: every observation comes
from a real memfw / memfw-mcp / memfw-adapter-bm25s process started as a
subprocess, plus the public JSON those commands print and the files they
write.  Nothing here imports src/ or packages/; an adapter whose console
script is not installed runs from its source tree in a child process, with a
warning, or fails under MEMFW_DELETE_CASCADE_STRICT=1 (see command_for).

Isolation rules every helper obeys:

* every process gets its own HOME inside the test temporary directory, so
  the bm25s default data directory, the derived-store registry and the
  corroboration/usage projections all live under that HOME;
* MEMFW_CACHE_DIR is removed from the environment rather than pointed at a
  temporary path (memfw refuses a cache directory that traverses a symlink,
  and /tmp is a symlink on macOS);
* every other MEMFW_* variable except MEMFW_BIN is dropped, so a developer
  shell cannot leak configuration into a measurement;
* all data is synthetic: fictional titles and bodies, ids of the shape
  m-target0000001, no real names, hostnames or user paths.

Helpers live here rather than in conftest so that several acceptance suites
collected in one pytest process cannot collide on a module-level conftest.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass

import yaml
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# binaries
# ---------------------------------------------------------------------------


def _bin_dir() -> Path:
    """Directory holding the memfw executables under test.

    The at-ref runner exports MEMFW_BIN; a direct pytest run uses the
    interpreter own virtualenv, so the console scripts sit next to it.
    """

    env_bin = os.environ.get("MEMFW_BIN")
    if env_bin:
        return Path(env_bin).parent
    # Not resolved on purpose: in a virtualenv bin/python is a symlink to the
    # base interpreter, and resolving it would leave the console scripts behind.
    return Path(sys.executable).parent


BIN_DIR = _bin_dir()
MEMFW = BIN_DIR / "memfw"
MEMFW_MCP = BIN_DIR / "memfw-mcp"
MEMFW_BM25S = BIN_DIR / "memfw-adapter-bm25s"
#: The public tailnet ingestor: of the installed adapters it is the one that
#: stages JSON candidates from a status export the caller supplies.
MEMFW_TAILNET = BIN_DIR / "memfw-adapter-tailnet"

#: The repository this suite lives in (tests/acceptance/delete_cascade/..).
REPO_ROOT = Path(__file__).resolve().parents[3]

#: Adapter CLIs that have a source fallback, by console-script name: the
#: package directory under packages/adapters and the module whose main() the
#: console script calls (the [project.scripts] entry of that package).
#:
#: CI installs only memfw itself (pip install -e '.[dev]' plus the catalog
#: packages), not packages/adapters/*, so the adapter console scripts are not
#: in the venv there.  The adapters are still the code under test: when the
#: console script is absent, the suite runs the same main() from the adapter's
#: own source tree in a child interpreter (the venv's python, so it imports
#: the memfw under test for its ports).  This is still black box: the
#: adapter runs as a separate process and the suite only reads what it prints
#: and writes.  Their third-party dependencies (bm25s, numpy, jieba, PyYAML)
#: are in memfw's own dependencies or its dev extra.
ADAPTER_SOURCES: dict[str, tuple[str, str]] = {
    "memfw-adapter-bm25s": ("memfw-adapter-bm25s", "memfw_adapter_bm25s.cli"),
    "memfw-adapter-tailnet": ("memfw-adapter-tailnet", "memfw_adapter_tailnet.cli"),
}

#: Raised when the suite cannot find the CLI it must measure.
MISSING_BINARY = (
    "找不到 {name}（查找目录 {bin_dir}；源码回退 {source}）。"
    "设置 MEMFW_BIN 指向被测提交的 memfw 可执行文件，或在装有 memfw 的 venv 里运行 pytest。"
)


def _adapter_source(name: str) -> Path | None:
    """The src directory of an adapter that has a source fallback, if any."""

    entry = ADAPTER_SOURCES.get(name)
    if entry is None:
        return None
    return REPO_ROOT / "packages" / "adapters" / entry[0] / "src"


def _interpreter() -> str:
    """The python of the environment under test (next to the console scripts)."""

    candidate = BIN_DIR / "python"
    return str(candidate) if candidate.is_file() else sys.executable


def command_for(binary: Path) -> tuple[list[str], dict[str, str]]:
    """argv prefix and extra environment that run one CLI under test.

    The installed console script wins.  Without it, an adapter listed in
    ADAPTER_SOURCES runs from its source tree (``python -c`` calling the same
    main() the console script calls, source directory first on PYTHONPATH;
    argparse prog is fixed in main(), so usage and error text match), and
    _fallback_module says so: a warning, or a failure under STRICT_ENV=1.
    """

    if binary.is_file():
        return [str(binary)], {}
    source = _adapter_source(binary.name)
    if source is None or not source.is_dir():
        raise AssertionError(
            MISSING_BINARY.format(name=binary.name, bin_dir=BIN_DIR, source=source)
        )
    module = _fallback_module(binary.name, source)
    launcher = f"import sys; from {module} import main; sys.exit(main())"
    inherited = os.environ.get("PYTHONPATH")
    pythonpath = str(source) + (os.pathsep + inherited if inherited else "")
    return [_interpreter(), "-c", launcher], {"PYTHONPATH": pythonpath}


def require_binaries(*names: str) -> None:
    """Fail loudly, never skip, when a binary the suite measures is absent.

    An adapter counts as present when its console script is installed or (not
    under STRICT_ENV=1) its source tree is in this checkout (ADAPTER_SOURCES).
    """

    for name in names:
        command_for(BIN_DIR / name)


# ---------------------------------------------------------------------------
# filesystem capabilities
# ---------------------------------------------------------------------------

#: Set to 1 for a run that must measure every scenario as installed (for example
#: the local acceptance run on a case-insensitive macOS volume): every capability
#: skip becomes a failure, and so does an adapter console script that is missing
#: (no source fallback).  Read in this process only; the CLIs never need it.
STRICT_ENV = "MEMFW_DELETE_CASCADE_STRICT"


def strict_mode() -> bool:
    """True when MEMFW_DELETE_CASCADE_STRICT=1."""

    return os.environ.get(STRICT_ENV, "").strip() == "1"


def filesystem_is_case_insensitive(root: Path) -> bool:
    """True when two spellings of one directory name name the same directory.

    Measured in ``root`` itself (the test's own temporary directory), because
    case sensitivity is a property of the volume, not of the platform.
    """

    probe = root / "CaseProbe"
    probe.mkdir(parents=True)
    try:
        return (root / "caseprobe").is_dir() and (root / "CASEPROBE").is_dir()
    finally:
        probe.rmdir()


def require_case_insensitive_filesystem(root: Path, why: str) -> None:
    """Skip (with a reason) a scenario whose precondition is a case-insensitive volume.

    The scenarios that call this spell the vault path in a case that differs
    from the directory on disk and rely on the volume resolving it to the same
    directory.  On a case-sensitive volume (Linux CI) that spelling names no
    directory at all, so the scenario cannot be set up; the assertions are not
    weakened, the scenario is not run.  With MEMFW_DELETE_CASCADE_STRICT=1 the
    skip becomes a failure.
    """

    import pytest

    if filesystem_is_case_insensitive(root):
        return
    reason = "文件系统大小写敏感（在 " + str(root) + " 实测），" + why
    if strict_mode():
        pytest.fail(reason + f"；{STRICT_ENV}=1 要求本场景必须运行", pytrace=False)
    pytest.skip(reason)


# ---------------------------------------------------------------------------
# synthetic data
# ---------------------------------------------------------------------------

#: The memory every cascade test deletes.
TARGET_ID = "m-target0000001"
#: A second memory that must survive untouched; it is the positive control for
#: "the cascade removed the target" as opposed to "the cascade removed all".
CONTROL_ID = "m-control0000002"
#: An id no vault ever contains; used for the absent/clean baseline shapes.
ABSENT_ID = "m-absent00000003"

TARGET_TITLE = "Synthetic target note"
TARGET_BODY = "Alpha body text about widgets and their synthetic tolerances."
CONTROL_TITLE = "Synthetic control note"
CONTROL_BODY = "Beta body text about gadgets and their synthetic tolerances."

#: Titles/bodies of the two candidates the candidate-marking tests stage.
#:
#: memory_remember adds lexical related suggestions of its own, so a candidate
#: can end up referencing a memory the caller never named.  The unrelated
#: candidate therefore uses vocabulary that shares no term with the two
#: memories, and the tests assert the precondition explicitly.
REFERENCING_CANDIDATE_TITLE = "Synthetic referencing candidate"
REFERENCING_CANDIDATE_BODY = "A staged note whose related list names the target."
UNRELATED_CANDIDATE_TITLE = "Zephyr ledger"
UNRELATED_CANDIDATE_BODY = "Unrelated prose about zephyr ledgers and quorums."

#: Fixed clock and id seed, used only where a test needs run-to-run stability.
FIXED_NOW = "2026-03-04T05:06:07Z"
FIXED_SEED = "delete-cascade-acceptance"

#: Timeout for a single CLI call. Generous: bm25s loads a tokenizer on first use.
TIMEOUT = 300


@dataclass(frozen=True)
class Run:
    """One finished subprocess.

    timed_out is true when the command had to be killed because it did not
    return within the timeout it was given; rc is then -1 and the captured
    output is whatever the process had written by then.  A test that must
    tell "the command failed" apart from "the command never came back"
    asserts on timed_out, never on rc alone.
    """

    rc: int
    out: str
    err: str
    timed_out: bool = False
    elapsed: float = 0.0

    def json(self) -> Any:
        """stdout parsed as JSON, with a readable failure when it is not."""

        try:
            return json.loads(self.out)
        except json.JSONDecodeError as exc:  # pragma: no cover - diagnostic path
            raise AssertionError(
                "stdout 不是 JSON（退出码 " + str(self.rc) + "）：" + str(exc)
                + "\n--- stdout ---\n" + self.out
                + "\n--- stderr ---\n" + self.err
            ) from exc


class Sandbox:
    """A temporary HOME plus a vault, and the public commands that act on it."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.home = self.root / "home"
        self.vault = self.root / "vault"
        self.outside = self.root / "outside"
        self.home.mkdir(parents=True, exist_ok=True)
        self.outside.mkdir(parents=True, exist_ok=True)

    # -- environment ------------------------------------------------------

    def env(self) -> dict[str, str]:
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("MEMFW_") or key == "MEMFW_BIN"
        }
        env["HOME"] = str(self.home)
        return env

    # -- process plumbing -------------------------------------------------

    def _run(
        self,
        binary: Path,
        args: list[str],
        now: str | None,
        seed: str | None,
        extra_env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Run:
        argv, launch_env = command_for(binary)
        if now is not None:
            argv += ["--now", now]
        if seed is not None:
            argv += ["--id-seed", seed]
        argv += args
        env = self.env()
        env.update(launch_env)
        if extra_env:
            env.update(extra_env)
        limit = TIMEOUT if timeout is None else timeout
        started = time.monotonic()
        try:
            done = subprocess.run(
                argv,
                env=env,
                capture_output=True,
                text=True,
                timeout=limit,
                cwd=str(self.root),
            )
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout or ""
            err = exc.stderr or ""
            if isinstance(out, bytes):
                out = out.decode("utf-8", "replace")
            if isinstance(err, bytes):
                err = err.decode("utf-8", "replace")
            return Run(-1, out, err, timed_out=True, elapsed=time.monotonic() - started)
        return Run(done.returncode, done.stdout, done.stderr, elapsed=time.monotonic() - started)

    def memfw(
        self,
        *args: str,
        now: str | None = None,
        seed: str | None = None,
        extra_env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Run:
        return self._run(MEMFW, list(args), now, seed, extra_env, timeout)

    def bm25s(self, *args: str, timeout: float | None = None) -> Run:
        return self._run(MEMFW_BM25S, list(args), None, None, None, timeout)

    def tailnet(self, *args: str, timeout: float | None = None) -> Run:
        return self._run(MEMFW_TAILNET, list(args), None, None, None, timeout)

    # -- vault construction -----------------------------------------------

    def init_vault(self, **kw: Any) -> Run:
        return self.memfw("init", str(self.vault), **kw)

    def add_memory(
        self,
        memory_id: str,
        title: str,
        body: str,
        privacy: str = "public",
        **kw: Any,
    ) -> Run:
        return self.memfw(
            "add",
            "--root",
            str(self.vault),
            "--id",
            memory_id,
            "--title",
            title,
            "--body",
            body,
            "--privacy",
            privacy,
            **kw,
        )

    def add_target_and_control(self, **kw: Any) -> None:
        self.add_memory(TARGET_ID, TARGET_TITLE, TARGET_BODY, **kw)
        self.add_memory(CONTROL_ID, CONTROL_TITLE, CONTROL_BODY, **kw)

    def write_vault_yaml_extra(self, text: str) -> None:
        """Append raw YAML to vault.yaml (used for the cascade switch)."""

        with (self.vault / "vault.yaml").open("a", encoding="utf-8") as handle:
            handle.write(text)

    def set_cascade(self, enabled: bool) -> None:
        """Write delete.cascade_derived, replacing any existing block.

        Rewrites rather than appends, so a test can switch off, act, and
        switch back on without leaving two delete: keys behind.
        """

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
        value = "true" if enabled else "false"
        kept.append("delete:")
        kept.append("  cascade_derived: " + value)
        path.write_text("\n".join(kept) + "\n", encoding="utf-8")

    # -- derived stores ---------------------------------------------------

    def related_db(self) -> Path:
        return self.vault / ".memfw-related.sqlite"

    def catalog_db(self) -> Path:
        return self.vault / "catalog.sqlite3"

    def build_related(self, *extra: str, db: Path | None = None, **kw: Any) -> Run:
        target = db or self.related_db()
        return self.memfw(
            "memory-related-build",
            "-r",
            str(self.vault),
            "--related-db",
            str(target),
            *extra,
            **kw,
        )

    def build_catalog(self, db: Path | None = None, **kw: Any) -> Run:
        args = ["catalog", "build", "--root", str(self.vault)]
        if db is not None:
            args += ["--db", str(db)]
        return self.memfw(*args, **kw)

    def build_bm25s(self) -> Run:
        return self.bm25s("build", "--vault", str(self.vault))

    def build_index(self, **kw: Any) -> Run:
        """Recreate the disposable trigram FTS5 index inside the vault."""

        return self.memfw("index", "rebuild", "-r", str(self.vault), **kw)

    def index_db(self) -> Path:
        return self.vault / "index.sqlite3"

    def build_default_stores(self) -> None:
        self.build_related()
        self.build_catalog()
        self.build_bm25s()

    def corroboration_path(self) -> Path:
        """The corroboration projection file, created by its public rebuild.

        The rebuild is the only public way to get the file (and its real
        schema) into place; it reports zero mentions for a synthetic vault, so
        the tests seed rows into the file it created.
        """

        run = self.memfw("corroboration", "rebuild", "-r", str(self.vault))
        assert run.rc == 0, f"corroboration rebuild 失败：{run}"
        return Path(run.json()["path"])

    def usage_path(self, corroboration: Path) -> Path:
        """Where the usage projection of this vault lives.

        Both cache-root projections are keyed by the same vault key and sit
        side by side under the cache root, so the usage path is derived from
        the corroboration path the public rebuild printed rather than from an
        unresolved HOME.  There is no public command that builds usage, so a
        test that wants the cascade to have something to clean has to create
        the file itself.
        """

        key = corroboration.name.split(".")[0]
        return corroboration.parent.parent / "usage" / (key + ".sqlite3")

    def bm25s_root(self) -> Path:
        return self.home / ".local" / "share" / "memfw" / "adapters" / "bm25s"

    def bm25s_docs(self) -> list[Path]:
        """Every docs.json under this HOME default bm25s data directory."""

        root = self.bm25s_root()
        if not root.is_dir():
            return []
        return sorted(root.rglob("docs.json"))

    def bm25s_build_dirs(self) -> list[Path]:
        root = self.bm25s_root()
        if not root.is_dir():
            return []
        return sorted(path for path in root.glob("*/idx-*") if path.is_dir())

    def derived_registry_dir(self) -> Path:
        return self.home / ".local" / "share" / "memfw" / "derived"

    def derived_registry_files(self) -> list[Path]:
        directory = self.derived_registry_dir()
        if not directory.is_dir():
            return []
        return sorted(path for path in directory.iterdir() if path.is_file())

    def registry_file(self) -> Path:
        """The one derived-store registry file this vault wrote."""

        files = [path for path in self.derived_registry_files() if path.suffix == ".json"]
        assert len(files) == 1, f"应当恰好一个登记文件：{files}"
        return files[0]

    def build_registered_outside(self) -> tuple[Path, Path, Path, Path]:
        """Build related and catalog outside the vault, each in its own directory.

        The two directories are separate on purpose: a case can make one of them
        unreachable without touching the other, and the registry then names two
        paths whose parents differ.
        """

        related_dir = self.root / "outside-related"
        catalog_dir = self.root / "outside-catalog"
        related_dir.mkdir(parents=True, exist_ok=True)
        catalog_dir.mkdir(parents=True, exist_ok=True)
        related = related_dir / "rel.sqlite"
        catalog = catalog_dir / "cat.sqlite3"
        related_run = self.build_related(db=related)
        assert related_run.rc == 0, f"memory-related-build 失败：{related_run}"
        catalog_run = self.build_catalog(db=catalog)
        assert catalog_run.rc == 0, f"catalog build 失败：{catalog_run}"
        assert related.is_file() and catalog.is_file(), "两个登记库都应当写出文件"
        return related_dir, catalog_dir, related, catalog

    # -- delete / residue -------------------------------------------------

    def delete(self, memory_id: str, **kw: Any) -> Run:
        return self.memfw("delete", memory_id, "-r", str(self.vault), "--apply", **kw)

    def residue(self, memory_id: str, *extra: str, **kw: Any) -> Run:
        return self.memfw("forget", "residue", memory_id, "-r", str(self.vault), *extra, **kw)

    def residue_json(self, memory_id: str, *extra: str, **kw: Any) -> tuple[int, Any]:
        run = self.residue(memory_id, *extra, **kw)
        return run.rc, run.json()

    def candidates(self, *extra: str, **kw: Any) -> Run:
        return self.memfw("candidates", "--root", str(self.vault), *extra, **kw)

    # -- MCP --------------------------------------------------------------

    def mcp_remember(self, **arguments: Any) -> dict[str, Any]:
        """Stage one candidate through the real stdio MCP server.

        Returns the decoded memory_remember payload (it names the staged
        candidate path).  The server is started and stopped per call so no
        state leaks between tests.
        """

        newline = chr(10)
        proc = subprocess.Popen(
            [str(MEMFW_MCP), "--root", str(self.vault), "--app", "acceptance"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env(),
            text=True,
            cwd=str(self.root),
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {},
                            "clientInfo": {"name": "delete-cascade-acceptance", "version": "1"},
                        },
                    }
                )
                + newline
            )
            proc.stdin.flush()
            first = proc.stdout.readline()
            if not first.strip():
                stderr = proc.stderr.read() if proc.stderr else ""
                raise AssertionError("MCP 服务器没有回应 initialize：" + stderr[:2000])
            proc.stdin.write(
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
                + newline
            )
            proc.stdin.flush()
            proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "memory_remember", "arguments": arguments},
                    }
                )
                + newline
            )
            proc.stdin.flush()
            line = proc.stdout.readline()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:  # pragma: no cover - defensive
                proc.kill()
        if not line.strip():
            raise AssertionError("MCP 服务器没有回应 tools/call")
        envelope = json.loads(line)
        if "error" in envelope:
            raise AssertionError("MCP tools/call 报错：" + json.dumps(envelope["error"], ensure_ascii=False))
        blocks = envelope["result"]["content"]
        text = next(block["text"] for block in blocks if block.get("type") == "text")
        return json.loads(text)

    # -- public ingestor (JSON candidates) --------------------------------

    def stage_tailnet_candidates(
        self,
        hostname: str = "synthetic-host",
        proposal_id: str | None = None,
    ) -> list[Path]:
        """Stage host-fact JSON candidates through the public tailnet ingestor.

        The ingestor is the public way to get a JSON candidate carrying the
        product status "staged" into <vault>/_candidates/**.  The status export
        it reads is synthetic: fictional host names, the reserved 100.64.0.0/10
        range and an example.test suffix.
        """

        require_binaries(MEMFW_TAILNET.name)
        state = self.root / "tailnet-state"
        state.mkdir(parents=True, exist_ok=True)
        export = self.root / "tailscale-status.json"
        export.write_text(
            json.dumps(
                {
                    "MagicDNSSuffix": "example.test",
                    "Self": {
                        "ID": "n-self0001",
                        "HostName": hostname,
                        "DNSName": "synthetic-self.example.test.",
                        "OS": "linux",
                        "Online": True,
                        "TailscaleIPs": ["100.64.0.1"],
                        "Tags": ["tag:synthetic"],
                    },
                    "Peer": {},
                }
            ),
            encoding="utf-8",
        )
        args = [
            "scan",
            "--input",
            str(export),
            "--state",
            str(state),
            "--vault",
            str(self.vault),
            "--privacy",
            "public",
        ]
        if proposal_id is not None:
            args += ["--proposal-id", proposal_id]
        run = self.tailnet(*args)
        assert run.rc == 0, f"tailnet ingestor 暂存失败：{run}"
        return [path for path in self.candidate_files() if path.suffix == ".json"]

    def plant_json_candidate(self, mutate: Any, name: str = "cand-planted.json") -> Path:
        """Stage one real JSON candidate, then rewrite it into the fixture.

        The document keeps the shape the public ingestor produced, so it stays
        parseable as a candidate; mutate is called with the decoded document and
        may change its status or its metadata.  Rewriting it leaves
        content_sha256 stale, which is the "cannot be marked" case the spec
        names: the cascade must not rewrite it and residue must report it.
        """

        staged = self.stage_tailnet_candidates()
        assert len(staged) == 1, f"期望恰好暂存一条 JSON 候选：{staged}"
        document = json.loads(staged[0].read_text(encoding="utf-8"))
        directory = staged[0].parent
        for path in staged:
            path.unlink()
        mutate(document)
        planted = directory / name
        planted.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
        return planted

    def stage_referencing_markdown_candidate(self) -> Path:
        """Stage one Markdown candidate whose related list names the target."""

        self.mcp_remember(
            content=REFERENCING_CANDIDATE_BODY,
            title=REFERENCING_CANDIDATE_TITLE,
            related=[TARGET_ID],
            privacy="public",
        )
        files = [path for path in self.candidate_files() if path.suffix == ".md"]
        assert len(files) == 1, f"应当恰好一份 Markdown 候选：{files}"
        return files[0]

    # -- file helpers -----------------------------------------------------

    def memory_file(self, memory_id: str) -> Path:
        return self.vault / "memories" / (memory_id + ".md")

    def candidate_files(self) -> list[Path]:
        base = self.vault / "_candidates"
        if not base.is_dir():
            return []
        return sorted(path for path in base.rglob("*") if path.is_file())

    def candidate_by_title(self, title: str) -> dict[str, Any]:
        """The one entry of memfw candidates with this title."""

        payload = self.candidates().json()
        matches = [item for item in payload["candidates"] if item.get("title") == title]
        if len(matches) != 1:
            raise AssertionError(
                "期望恰好一条标题为 " + repr(title) + " 的候选，实际 " + str(len(matches)) + " 条："
                + json.dumps(payload, ensure_ascii=False)[:2000]
            )
        return matches[0]


# ---------------------------------------------------------------------------
# hashing and snapshots
# ---------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_tree(root: Path) -> str:
    """A stable digest of a directory: relative paths plus file contents."""

    digest = hashlib.sha256()
    if root.is_file():
        digest.update(b"file\0")
        digest.update(sha256_file(root).encode())
        return digest.hexdigest()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(str(path.relative_to(root)).encode())
        digest.update(b"\0")
        digest.update(sha256_file(path).encode())
        digest.update(b"\0")
    return digest.hexdigest()


def snapshot(root: Path) -> dict[str, tuple[int, int]]:
    """relative path -> (size, mtime_ns) for every file under root."""

    if not root.exists():
        return {}
    found: dict[str, tuple[int, int]] = {}
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        stat = path.stat()
        found[str(path.relative_to(root))] = (stat.st_size, stat.st_mtime_ns)
    return found


def create_usage_db(path: Path) -> None:
    """Create the usage projection with the table the residue check reads."""

    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE used (memory_id TEXT NOT NULL, app TEXT NOT NULL, "
            "session_id TEXT NOT NULL, used_at TEXT, "
            "PRIMARY KEY (memory_id, app, session_id))"
        )
        connection.commit()
    finally:
        connection.close()


def seed_rows(
    db: Path,
    table: str,
    columns: tuple[str, ...],
    rows: list[tuple[Any, ...]],
) -> None:
    """Insert synthetic rows into a derived projection."""

    connection = sqlite3.connect(db)
    try:
        placeholders = ", ".join("?" for _ in columns)
        connection.executemany(
            "INSERT INTO " + table + " (" + ", ".join(columns) + ") VALUES (" + placeholders + ")",
            rows,
        )
        connection.commit()
    finally:
        connection.close()


def split_frontmatter(data: bytes) -> tuple[bytes, bytes]:
    """Split a Markdown file into (frontmatter block, body bytes).

    The cascade rewrites the frontmatter of a candidate it marks, so only the
    body may be compared byte for byte.
    """

    if not data.startswith(b"---"):
        return b"", data
    marker = b"\n---\n"
    end = data.find(marker, 3)
    if end == -1:
        return b"", data
    return data[: end + len(marker)], data[end + len(marker) :]


def candidate_body(path: Path) -> bytes:
    """The bytes after the frontmatter of a candidate file."""

    return split_frontmatter(path.read_bytes())[1]


def candidate_frontmatter(path: Path) -> bytes:
    """The frontmatter block of a candidate file, delimiters included."""

    return split_frontmatter(path.read_bytes())[0]


def candidate_frontmatter_mapping(path: Path) -> dict[str, Any]:
    """The frontmatter of a Markdown candidate, parsed as YAML."""

    block = candidate_frontmatter(path).decode("utf-8")
    body = block[len("---\n") : -len("---\n")] if block.endswith("---\n") else block
    mapping = yaml.safe_load(body)
    assert isinstance(mapping, dict), f"候选 frontmatter 应为映射：{path}"
    return mapping


def rewrite_candidate_frontmatter(
    path: Path,
    *,
    top_status: str | None = None,
    metadata_status: str | None = None,
    target_deleted: list[str] | None = None,
) -> None:
    """Set status fields of a staged Markdown candidate, leaving the body alone.

    A candidate hash covers the body only (measured: a candidate whose
    frontmatter was edited this way is still rewritten by the cascade), so the
    edited file stays a candidate the cascade is allowed to mark.
    """

    lines = path.read_text(encoding="utf-8").split("\n")
    out: list[str] = []
    in_metadata = False
    inserted_top = False
    inserted_metadata = False
    for line in lines:
        if line == "metadata:":
            out.append(line)
            if metadata_status is not None:
                out.append('  status: "' + metadata_status + '"')
                inserted_metadata = True
            in_metadata = True
            continue
        if in_metadata and line and not line.startswith(" "):
            in_metadata = False
        if not inserted_top and not in_metadata and line.startswith('type: "candidate"'):
            out.append(line)
            if top_status is not None:
                out.append('status: "' + top_status + '"')
            if target_deleted is not None:
                out.append("target_deleted:")
                for item in target_deleted:
                    out.append('- "' + item + '"')
            inserted_top = True
            continue
        out.append(line)
    assert inserted_top, f"没有找到 frontmatter 顶层的 type 行：{path}"
    if metadata_status is not None:
        assert inserted_metadata, f"没有找到 frontmatter 的 metadata 块：{path}"
    path.write_text("\n".join(out), encoding="utf-8")


def count_rows(db: Path, sql: str, params: tuple[Any, ...] = ()) -> int:
    """Read-only row count from a derived SQLite file.

    Opening a derived store to count rows is an observation the risk matrix
    already makes; the verdict of every test still comes from
    memfw forget residue.
    """

    uri = "file:" + str(db) + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        row = connection.execute(sql, params).fetchone()
        return int(row[0]) if row else 0
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# residue report helpers
# ---------------------------------------------------------------------------


def checks_by_store(report: Any) -> dict[str, list[dict[str, Any]]]:
    """store -> list of checks; a store can be checked more than once."""

    grouped: dict[str, list[dict[str, Any]]] = {}
    for check in report["checks"]:
        grouped.setdefault(check["store"], []).append(check)
    return grouped


def stores(report: Any) -> set[str]:
    return {check["store"] for check in report["checks"]}


def residue_stores(report: Any) -> list[str]:
    return list(report["residue"])


# ---------------------------------------------------------------------------
# golden capture (closed state)
# ---------------------------------------------------------------------------

#: Fields of a memfw candidates entry that vary between two runs of the same
#: code, because the candidate is staged through the MCP server, which has no
#: clock or id injection.  They are masked in the golden capture; every other
#: field is compared byte for byte.
CANDIDATE_VOLATILE_FIELDS = (
    "path",
    "candidate_id",
    "proposal_id",
    "created_at",
    "recorded_at",
    "content_hash",
)

#: JSON keys masked in the golden capture, with the measured reason.
#:
#: elapsed_seconds is a wall-clock measurement.
#:
#: authority_head is a digest of the vault state, and the vault state includes
#: the candidate staged through the MCP server, which has no clock injection:
#: its created_at, recorded_at and proposal id come from the real clock.  Two
#: runs of the SAME commit therefore print two different values (measured), and
#: two runs without a candidate print the same value (also measured).  Masking
#: it cannot hide a regression in the closed state, because it is not stable on
#: the baseline against itself.
MASKED_JSON_KEYS = ("elapsed_seconds", "authority_head")


def _mask_paths(text: str, sandbox: Sandbox) -> str:
    """Replace the sandbox paths with placeholders.

    macOS resolves /var to /private/var; both spellings are masked so a
    command that prints a resolved path compares equal to one that prints the
    unresolved one.
    """

    for base, placeholder in (
        (str(sandbox.root), "<ROOT>"),
        (os.path.realpath(str(sandbox.root)), "<ROOT>"),
        (str(sandbox.home), "<HOME>"),
        (os.path.realpath(str(sandbox.home)), "<HOME>"),
        (str(sandbox.vault), "<VAULT>"),
        (os.path.realpath(str(sandbox.vault)), "<VAULT>"),
    ):
        text = text.replace(base, placeholder)
    return text


def _mask_json(value: Any) -> Any:
    if isinstance(value, dict):
        masked: dict[str, Any] = {}
        for key, item in value.items():
            if key in MASKED_JSON_KEYS:
                masked[key] = "<MASKED>"
            elif key in CANDIDATE_VOLATILE_FIELDS:
                masked[key] = "<VOLATILE>"
            else:
                masked[key] = _mask_json(item)
        return masked
    if isinstance(value, list):
        return [_mask_json(item) for item in value]
    return value


def normalize(text: str, sandbox: Sandbox) -> str:
    """Mask the documented volatile parts of one command output."""

    stripped = text.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            return _mask_paths(text, sandbox)
        rendered = json.dumps(_mask_json(payload), ensure_ascii=False, indent=2, sort_keys=True)
        return _mask_paths(rendered, sandbox)
    return _mask_paths(text, sandbox)


def capture_step(run: Run, sandbox: Sandbox) -> dict[str, Any]:
    """One normalized step: exit code, stdout and stderr."""

    return {
        "rc": run.rc,
        "out": normalize(run.out, sandbox),
        "err": normalize(run.err, sandbox),
    }


# ---------------------------------------------------------------------------
# malformed candidates (the untrusted _candidates/ directory)
# ---------------------------------------------------------------------------

#: A Markdown candidate whose frontmatter aliases itself.  A YAML safe_load
#: builds a cyclic list out of it, so a reader that follows references without a
#: visited set or a work limit never terminates.
CYCLIC_ALIAS_CANDIDATE = (
    "---\n"
    "title: Synthetic cyclic candidate\n"
    "status: pending\n"
    "related: &loop\n"
    "  - *loop\n"
    "---\n"
    "Synthetic body text that names no memory.\n"
)


def write_cyclic_alias_candidate(path: Path) -> Path:
    """Write the self-aliasing Markdown candidate at path."""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(CYCLIC_ALIAS_CANDIDATE, encoding="utf-8")
    return path


def write_ultra_deep_json_candidate(path: Path, depth: int = 200_000) -> Path:
    """Write a JSON candidate nested depth levels deep.

    json.loads raises RecursionError on it, so a reader that only catches
    UnicodeDecodeError and ValueError lets the exception escape to the CLI.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        handle.write('{"a":' * depth)
        handle.write("1")
        handle.write("}" * depth)
    return path


# ---------------------------------------------------------------------------
# host paths in command output
# ---------------------------------------------------------------------------


def host_path_markers(sandbox: Sandbox) -> tuple[str, ...]:
    """Every spelling of this sandbox's own paths that must never be printed."""

    markers: list[str] = []
    for base in (sandbox.root, sandbox.home, sandbox.vault, sandbox.outside):
        for spelling in (str(base), os.path.realpath(str(base))):
            if spelling not in markers:
                markers.append(spelling)
    return tuple(markers)


def host_paths_in(text: str, sandbox: Sandbox) -> list[str]:
    """The sandbox paths that appear in text; empty when the output is clean."""

    return [marker for marker in host_path_markers(sandbox) if marker in text]


# ---------------------------------------------------------------------------
# related projection: item and vector rowids
# ---------------------------------------------------------------------------


def related_item_rowid(db: Path, memory_id: str) -> int:
    """The rowid of one memory item in the related projection."""

    uri = "file:" + str(db) + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        row = connection.execute(
            "SELECT rowid FROM related_items WHERE source = 'memory' AND id = ?",
            (memory_id,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None, f"related_items 里应当有 {memory_id}"
    return int(row[0])


def related_vector_rowids(db: Path) -> set[int]:
    """Rowids present in the vec0 vector table.

    The vec0 virtual table itself needs the sqlite-vec extension to be queried,
    but its rowids shadow table is plain SQLite, so it can be read without
    loading the extension.
    """

    uri = "file:" + str(db) + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        rows = connection.execute("SELECT rowid FROM related_vectors_rowids").fetchall()
    finally:
        connection.close()
    return {int(row[0]) for row in rows}


# ---------------------------------------------------------------------------
# binaries: the adapter source fallback is never silent (0.8.2 release audit r3
# m-2).  Kept at the end of the module so that the line numbers pinned in
# tests/docs_leak_allowlist.json for this file do not move.
# ---------------------------------------------------------------------------


class AdapterSourceFallbackWarning(UserWarning):
    """An adapter CLI ran from its source tree instead of its console script."""


#: Raised under STRICT_ENV=1 when an adapter console script is not installed.
MISSING_CONSOLE_SCRIPT = (
    "{strict}=1 要求适配器入口脚本已安装：{bin_dir} 里没有 {name}。"
    "严格模式不走源码回退（{source}）；装上这个适配器包，或不设 {strict} 改走源码回退。"
)

#: Warned (when STRICT_ENV is not 1) for every adapter launch from source.
SOURCE_FALLBACK = (
    "{name} 走源码回退：{bin_dir} 里没有这个入口脚本，改用 {python} -c 运行 {module} 的 main()"
    "（{source} 排在 PYTHONPATH 最前），这次测的不是安装好的入口脚本；设 {strict}=1 时这里会失败。"
)


def _fallback_module(name: str, source: Path) -> str:
    """The module whose main() stands in for a missing adapter console script.

    Under STRICT_ENV=1 the fallback is refused: an AssertionError names the
    missing console script and the directory searched.  Otherwise every
    fallback launch raises an AdapterSourceFallbackWarning naming the adapter,
    the directory searched and the source directory used; pytest lists it in
    its warnings summary, and a capture script run by hand prints it on stderr.
    """

    import warnings

    module = ADAPTER_SOURCES[name][1]
    fields = {"name": name, "bin_dir": BIN_DIR, "source": source, "strict": STRICT_ENV}
    if strict_mode():
        raise AssertionError(MISSING_CONSOLE_SCRIPT.format(**fields))
    message = SOURCE_FALLBACK.format(python=_interpreter(), module=module, **fields)
    warnings.warn(message, AdapterSourceFallbackWarning, stacklevel=2)
    return module
